import csv
import json
import re
from collections import defaultdict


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


class Registry:
    def __init__(self, path):
        self.by_id, self.by_name = {}, defaultdict(list)
        with open(path, encoding="utf-8-sig", newline="") as f:
            rows = csv.DictReader(f)
            if not {"inn", "name", "active", "okved", "region"} <= set(
                rows.fieldnames or []
            ):
                raise ValueError("Проверьте заголовок CSV реестра")
            for row in rows:
                c = {
                    k: row[k].strip()
                    for k in ("inn", "name", "active", "okved", "region")
                }
                inn = c["inn"]
                if (
                    not valid_inn(inn)
                    or inn in self.by_id
                    or not norm(c["name"])
                    or c["active"] not in ("0", "1")
                ):
                    raise ValueError(f"Ошибка реестра, строка {rows.line_num}")
                self.by_id[inn] = c
                self.by_name[norm(c["name"])].append(c)

    def match(self, e):
        inn, name, code = e["claimed_inn"], norm(e["subject"]), e["sector"]
        if e["event_type"] == "industry":
            if not code or inn or name:
                return "error", []
            rows = [
                c
                for c in self.by_id.values()
                if c["okved"] == code or c["okved"].startswith(code + ".")
            ]
        elif inn:
            if not valid_inn(inn):
                return "error", []
            c = self.by_id.get(inn)
            if c and name and norm(c["name"]) != name:
                return "conflict", []
            rows = [c] if c else []
        else:
            rows = self.by_name.get(name, [])
            if len(rows) > 1:
                return "ambiguous", []
        return ("mapped" if rows else "not_found"), rows


def run(db, path):
    registry = Registry(path)
    for e in db.execute("SELECT * FROM events").fetchall():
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
