import csv
import json
import re
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from .mentions import links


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


FORMS = {
    "общество с ограниченной ответственностью": "ооо",
    "публичное акционерное общество": "пао",
    "открытое акционерное общество": "оао",
    "закрытое акционерное общество": "зао",
    "акционерное общество": "ао",
    "индивидуальный предприниматель": "ип",
}


def legal(value):
    key = norm(value)
    for full, short in FORMS.items():
        if key.startswith(full + " "):
            return short + key[len(full) :]
    return key


def bare(key):
    form, _, rest = key.partition(" ")
    return rest if form in FORMS.values() else key


def names(company):
    return {
        legal(value)
        for value in [company["name"], *company.get("aliases", "").split("|")]
        if norm(value)
    }


def keys(company):
    full = names(company)
    return full | {
        bare(k)
        for k in full
        if len(bare(k).replace(" ", "")) >= 2 and not k.startswith("ип ")
    }


def evidence(event):
    key = legal(event["subject"] or "")
    if not key or bare(key) != key:
        return {}
    return {
        legal(name): quote
        for brand, name, quote in links(event.get("body", ""))
        if legal(brand) == key
    }


def directory(path):
    result = defaultdict(dict)
    if not path.exists():
        return result
    for item in json.loads(path.read_text(encoding="utf-8-sig")):
        brand = legal(item["brand"])
        inn = item["inn"]
        source = item["source_url"]
        url = urlsplit(source)
        if not brand or not valid_inn(inn) or url.scheme != "https" or not url.hostname:
            raise ValueError("Проверьте бренд, ИНН и ссылку в brands.json")
        result[brand][inn] = source
    return result


class Registry:
    def __init__(self, path, candidates=None):
        self.by_id, self.by_name = {}, defaultdict(list)
        if candidates is not None:
            inns, subjects, sectors = candidates
            subjects = {legal(k) for k in subjects}
            # Necessary substring only. Final selection always uses whole names.
            needles = {max(bare(k).split(), key=len, default="") for k in subjects}
        with open(path, encoding="utf-8-sig", newline="") as f:
            rows = csv.DictReader(f)
            if not {"inn", "name", "active", "okved", "region"} <= set(
                rows.fieldnames or []
            ):
                raise ValueError("Проверьте заголовок CSV реестра")
            for row in rows:
                if (
                    candidates is not None
                    and not sectors
                    and row["inn"].strip() not in inns
                ):
                    if not needles:
                        continue
                    raw = (
                        (row["name"] + " " + (row.get("aliases") or ""))
                        .casefold()
                        .replace("ё", "е")
                    )
                    if not any(token in raw for token in needles):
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
                if candidates is not None and (
                    inn not in inns
                    and not keys(c).intersection(subjects)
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
                for name in keys(c):
                    self.by_name[name].append(c)

    def match(self, e):
        inn, name, code = e["claimed_inn"], legal(e["subject"] or ""), e["sector"]
        if e["event_type"] == "industry":
            if not code or inn or name:
                return "error", []
            rows = [c for c in self.by_id.values() if matches_sector(c, {code})]
            return ("mapped" if rows else "not_found"), rows
        linked = evidence(e)
        known = e.get("operators", {})
        if inn:
            if not valid_inn(inn):
                return "error", []
            c = self.by_id.get(inn)
            if not c:
                return "not_found", []
            if known and inn not in known:
                return "conflict", []
            if (
                inn not in known
                and name
                and name not in keys(c)
                and not names(c).intersection(linked)
            ):
                return "conflict", []
            if linked and not set(linked) <= names(c):
                return "conflict", []
            return "mapped", [
                dict(
                    c,
                    method="inn",
                    link_quote=next(iter(linked.values()), known.get(inn, "")),
                )
            ]
        candidates = {}
        for number, url in known.items():
            if number in self.by_id:
                candidates[number] = dict(
                    self.by_id[number], method="directory", link_quote=url
                )
        for k in linked or ([] if known else [name]):
            for c in self.by_name.get(k, []):
                method = (
                    "article" if linked else "legal" if bare(name) != name else "brand"
                )
                candidates[c["inn"]] = dict(
                    c, method=method, link_quote=linked.get(k, "")
                )
        rows = list(candidates.values())
        if (
            linked
            and known
            and not any(
                names(c).intersection(linked) for c in rows if c["inn"] in known
            )
        ):
            return "conflict", rows
        if len(rows) > 1 or len(linked) > 1 or len(known) > 1:
            return "ambiguous", rows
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
    """Подбираем кандидатов по одному снимку МСП. Совпадение имени не доказывает участие в сделке."""
    events = db.execute(
        """SELECT e.*,n.case_ref,n.url,
                  CASE WHEN n.case_ref LIKE 'eis:contract:%' THEN n.body ELSE concat_ws(E'\\n',n.title,n.body) END AS body
           FROM events e
           JOIN news n ON n.id=e.news_id"""
    ).fetchall()
    if not events:
        return
    catalog = directory(Path(__file__).resolve().parents[1] / "config" / "brands.json")
    for e in events:
        e["operators"] = catalog.get(legal(e["subject"] or ""), {})
    candidates = (
        {e["claimed_inn"] for e in events if e["claimed_inn"]}
        | {n for e in events for n in e["operators"]},
        {
            k
            for e in events
            if e["subject"] and not e["claimed_inn"]
            for k in (list(evidence(e)) or [legal(e["subject"])])
        },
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
                rows[0]["inn"] if status == "mapped" and len(rows) == 1 else None,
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
