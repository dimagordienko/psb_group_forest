import csv
import json
import re
from collections import defaultdict
from functools import lru_cache
from pathlib import Path


def norm(name):
    return " ".join(re.findall(r"\w+", name.casefold().replace("ё", "е")))


def valid_inn(s):
    def check(weights):
        return sum(int(c) * w for c, w in zip(s, weights)) % 11 % 10

    if not re.fullmatch(r"[0-9]{10}(?:[0-9]{2})?", s) or not int(s):
        return False
    base = [2, 4, 10, 3, 5, 9, 4, 6, 8]
    if len(s) == 10:
        return check(base) == int(s[-1])
    return check([7] + base) == int(s[-2]) and check([3, 7] + base) == int(s[-1])


def names(company):
    return {
        norm(value)
        for value in [company["name"], *company.get("aliases", "").split("|")]
        if norm(value)
    }


class Registry:
    def __init__(self, path, candidates=None):
        self.by_id, self.by_name = {}, defaultdict(list)
        with open(path, encoding="utf-8-sig", newline="") as f:
            rows = csv.DictReader(f)
            if not {"inn", "name", "active", "okved", "region"} <= set(
                rows.fieldnames or []
            ):
                raise ValueError("Проверьте заголовок CSV реестра")
            for row in rows:
                if candidates is not None:
                    inns, subjects, sectors = candidates
                    if not subjects and not sectors and row["inn"].strip() not in inns:
                        continue
                c = {
                    k: row[k].strip()
                    for k in ("inn", "name", "active", "okved", "region")
                }
                c.update(
                    {
                        k: (row.get(k) or "").strip()
                        for k in ("aliases", "ogrn", "extra_okved")
                    }
                )
                inn = c["inn"]
                if candidates is not None:
                    inns, subjects, sectors = candidates
                    if (
                        inn not in inns
                        and not names(c).intersection(subjects)
                        and not matches_sector(c, sectors)
                    ):
                        continue
                if (
                    not valid_inn(inn)
                    or inn in self.by_id
                    or not norm(c["name"])
                    or c["active"] not in ("0", "1")
                ):
                    raise ValueError(f"Ошибка реестра, строка {rows.line_num}")
                self.by_id[inn] = c
                for name in names(c):
                    self.by_name[name].append(c)

    def match(self, e):
        inn, name, code = e["claimed_inn"], norm(e["subject"]), e["sector"]
        if e["event_type"] == "industry":
            if not code or inn or name:
                return "error", []
            rows = [c for c in self.by_id.values() if matches_sector(c, {code})]
        elif inn:
            if not valid_inn(inn):
                return "error", []
            c = self.by_id.get(inn)
            if c and name and name not in names(c):
                return "conflict", []
            rows = [c] if c else []
        else:
            rows = self.by_name.get(name, [])
            if len(rows) > 1:
                return "ambiguous", []
        return ("mapped" if rows else "not_found"), rows


def matches_sector(company, sectors):
    return any(
        code == sector or code.startswith(sector + ".")
        for code in [company["okved"], *company["extra_okved"].split("|")]
        for sector in sectors
    )


@lru_cache(maxsize=1)
def selected_registry(path, signature, candidates):
    """Reuse the filtered rows until the file or the lookup keys change."""
    return Registry(path, candidates)


def run(db, path):
    events = db.execute(
        """SELECT e.*,n.case_ref,n.url,
                  CASE WHEN n.case_ref LIKE 'eis:contract:%' THEN n.body ELSE '' END AS body
           FROM events e
           JOIN news n ON n.id=e.news_id"""
    ).fetchall()
    if not events:
        return
    candidates = (
        {e["claimed_inn"] for e in events if e["claimed_inn"]},
        {norm(e["subject"]) for e in events if e["subject"] and not e["claimed_inn"]},
        {e["sector"] for e in events if e["event_type"] == "industry" and e["sector"]},
    )
    path = Path(path).resolve()
    stat = path.stat()
    registry = selected_registry(
        path,
        (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns),
        tuple(frozenset(group) for group in candidates),
    )
    for e in events:
        # The Gosplan index supplies an INN but no legal name. Its generated
        # role label can be copied literally by the model. Keep the raw fact.
        if supplier_placeholder(e):
            e = dict(e, subject="")
        status, rows = registry.match(e)
        db.execute(
            """UPDATE events SET map_status=%s,inn=%s,matches=%s,status='pending',
                      is_valid=NULL,approved='[]',reason=NULL WHERE id=%s""",
            (
                status,
                rows[0]["inn"] if len(rows) == 1 else None,
                json.dumps(rows, ensure_ascii=False),
                e["id"],
            ),
        )


def supplier_placeholder(event):
    number = (event["case_ref"] or "").removeprefix("eis:contract:")
    inn = event["claimed_inn"] or ""
    return (
        event["event_type"] == "contract"
        and event["case_ref"] == "eis:contract:" + number
        and number.isascii()
        and number.isdecimal()
        and event["url"]
        == "https://zakupki.gov.ru/epz/contract/contractCard/common-info.html?reestrNumber="
        + number
        and norm(event["subject"] or "") == "поставщик"
        and valid_inn(inn)
        and event["body"].startswith(f"Поставщик (ИНН {inn}) заключил контракт")
        and event["quote"] in event["body"]
    )
