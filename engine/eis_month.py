"""Reconstruct a bounded 44-FZ sample from public SprosRadar contract records."""

import argparse
import hashlib
import json
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .eis_week import MOSCOW, ROOT, publications, replay, write_json
from .mapper import valid_inn

API = "https://sprosradar.ru/api/tenders?"
LABEL = "archive-sprosradar-44"
CARD = "https://zakupki.gov.ru/epz/contract/contractCard/common-info.html?reestrNumber="


def request(params):
    for attempt in range(4):
        time.sleep(1)
        try:
            with urlopen(
                Request(
                    API + urlencode(params), headers={"User-Agent": "SME-monitor/1.0"}
                ),
                timeout=25,
            ) as response:
                data = json.load(response, parse_float=str)
            if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                raise TypeError("Missing SprosRadar results")
            return data
        except HTTPError as exc:
            if exc.code not in (429, 502, 503, 504) or attempt == 3:
                raise
            delay = max(10 * 2**attempt, int(exc.headers.get("Retry-After", "0") or 0))
            print("HTTP", exc.code, "wait", delay, flush=True)
            time.sleep(delay)
        except (OSError, ValueError):
            if attempt == 3:
                raise
            time.sleep(3**attempt)


def index(region, start, pages):
    params = {
        "law": "44",
        "region": region,
        "state": "awarded",
        "published_from": str(start - timedelta(days=30)),
        "limit": 100,
        "sort": "published",
        "fields": "compact",
    }
    entries = []
    for _ in range(pages):
        data = request(params)
        for r in data["results"]:
            number = r.get("purchase_number", "")
            stamp = r.get("source_published_at") or r.get("published_at")
            if number.isascii() and number.isdecimal() and stamp:
                entries.append([stamp[:10], region, number])
        if not data.get("next_cursor") or (
            entries and entries[-1][0] < str(start - timedelta(days=21))
        ):
            break
        params["cursor"] = data["next_cursor"]
    return entries


def sample(entries):
    # Interleave notice dates and regions so interrupted runs still cover the window.
    groups = defaultdict(list)
    for day, region, number in entries:
        groups[day, region].append(number)
    ordered = sorted(groups, key=lambda k: hashlib.sha256(str(k).encode()).digest())
    for key in ordered:
        groups[key].sort(key=lambda n: hashlib.sha256(n.encode()).digest())
    while ordered:
        for key in ordered:
            yield groups[key].pop()
        ordered = [k for k in ordered if groups[k]]


def details(number):
    rows = request({"query": number, "state": "all"})["results"]
    return [
        dict(
            c,
            notice=number,
            region=r.get("region"),
            title=r.get("title"),
            reference=r.get("sprosradar_url"),
        )
        for r in rows
        if r.get("purchase_number") == number
        for c in (r.get("contract_results") or [])
    ]


def contract(c, start, end):
    number = c.get("reg_num", "")
    suppliers = c.get("legal_entity_suppliers") or []
    if not (
        isinstance(number, str)
        and number.isascii()
        and number.isdecimal()
        and c.get("eis_url") == CARD + number
        and c.get("currency") == "RUB"
        and c.get("current_contract_stage") in ("E", "EC")
        and (c.get("supplier_counts") or {}).get("total") == 1
        and len(suppliers) == 1
    ):
        return None
    inn = str(suppliers[0].get("inn", ""))
    try:
        signed = date.fromisoformat(c["sign_date"])
        price = Decimal(str(c["price"]))
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None
    if not (
        start <= signed <= end and valid_inn(inn) and price.is_finite() and price > 0
    ):
        return None
    return {
        "reg_num": number,
        "suppliers": [inn],
        "currency_code": "RUB",
        "price": format(price, "f"),
        "stage": c["current_contract_stage"],
        "published_at": signed.isoformat() + "T00:00:00+03:00",
        "signed": str(signed),
        "reference": c.get("reference"),
        "notice": c.get("notice"),
        "title": c.get("title"),
        "region": c.get("region"),
        "official": c["eis_url"],
    }


def materialize(folder, start, end):
    selected = {}
    conflicts = set()
    raw = 0
    files = list((folder / "cards").glob("*.json"))
    for path in sorted(files):
        for c in json.loads(path.read_text(encoding="utf8")):
            raw += 1
            item = contract(c, start, end)
            if item:
                key = item["reg_num"]
                if key in selected and any(
                    item[k] != selected[key][k]
                    for k in ("suppliers", "price", "signed")
                ):
                    conflicts.add(key)
                selected[key] = item
    rows = [selected[k] for k in sorted(selected.keys() - conflicts)]
    items, _ = publications(rows, start, end, LABEL)
    for item in items:
        record = selected[item["case_ref"].split(":")[-1]]
        item["title"] += " · " + (record["title"] or "Предмет не указан")[:220]
    write_json(folder / "contracts.json", rows)
    write_json(folder / "publications.json", items)
    summary = {
        "start": str(start),
        "end": str(end),
        "date_field": "sign_date",
        "source": "СпросРадар по данным ЕИС, выборка 44-ФЗ",
        "notices": len(files),
        "raw_contracts": raw,
        "conflicts": len(conflicts),
        "imported": len(items),
        "suppliers": len({r["suppliers"][0] for r in rows}),
        "regions": dict(
            sorted(Counter(str(r.get("region") or "unknown") for r in rows).items())
        ),
        "days": dict(sorted(Counter(r["signed"] for r in rows).items())),
    }
    write_json(folder / "coverage.json", summary)
    print(
        "notices",
        len(files),
        "contracts",
        len(items),
        "days",
        len(summary["days"]),
        flush=True,
    )
    return items


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "--end", type=date.fromisoformat, default=datetime.now(MOSCOW).date()
    )
    cli.add_argument("--limit", type=int, default=350)
    cli.add_argument("--regions", default="04,49,53,57,76,12")
    cli.add_argument("--pages", type=int, default=6)
    cli.add_argument("--offline", action="store_true")
    cli.add_argument("--replay", action="store_true")
    args = cli.parse_args()
    if min(args.limit, args.pages) < 1 or args.end > datetime.now(MOSCOW).date():
        cli.error("Укажите положительные лимиты и дату не позднее сегодняшней")
    start, end = args.end - timedelta(days=29), args.end
    folder = ROOT / "runtime" / "eis-month" / str(end)
    cache = folder / "cards"
    cache.mkdir(parents=True, exist_ok=True)
    try:
        if not args.offline:
            entries = []
            for region in args.regions.split(","):
                if not (len(region) == 2 and region.isdecimal()):
                    cli.error("Expected two-digit region")
                path = folder / f"index-{region}-{args.pages}.json"
                if not path.exists():
                    batch = index(region, start, args.pages)
                    if not batch:
                        raise ValueError("Empty index for " + region)
                    write_json(path, batch)
                entries.extend(json.loads(path.read_text(encoding="utf8")))
                print(region, len(entries), flush=True)
            for i, number in enumerate(sample(entries)):
                if i >= args.limit:
                    break
                path = cache / (number + ".json")
                if not path.exists():
                    write_json(path, details(number))
                if (i + 1) % 20 == 0:
                    materialize(folder, start, end)
    finally:
        items = materialize(folder, start, end)
    if not items:
        return 1
    if args.replay:
        coverage = json.loads((folder / "coverage.json").read_text(encoding="utf8"))
        return replay(
            folder / "publications.json", start, end, LABEL, True, coverage=coverage
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
