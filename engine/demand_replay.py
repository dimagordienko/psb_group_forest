"""Replay a dated demand snapshot in an isolated schema without contacting the LLM."""

import argparse
from datetime import date, datetime, time

from . import (
    demand,
    early,
    mapper,
    output,
    regional,
    registry_update,
    scheduler,
    validator,
)
from .history_loader import write_json

ROOT = scheduler.ROOT
RUNTIME = ROOT / "runtime"


def archive_contracts(folder):
    products = {}
    incomplete = set()
    for path in sorted((folder / "cards").glob("*.json")):
        for row in scheduler.read(path):
            items = row.get("contract_products") or []
            if not items or not all(
                isinstance(p.get("okpd2"), str) and p["okpd2"].strip() for p in items
            ):
                incomplete.add(row.get("reg_num"))
            products.setdefault(row.get("reg_num"), set()).update(
                p["okpd2"] for p in items if isinstance(p.get("okpd2"), str)
            )
    return [
        {
            "notice": r["notice"],
            "contract_id": r["reg_num"],
            "amount": r.get("price"),
            "codes_complete": r["reg_num"] not in incomplete
            and bool(products.get(r["reg_num"])),
            "region": r["region"],
            "suppliers": r["suppliers"],
            "codes": sorted(products.get(r["reg_num"], [])),
            "text": r["title"] or r["notice"],
            "date": r["published_at"],
            "url": r["official"],
        }
        for r in scheduler.read(folder / "contracts.json")
    ]


def snapshot(end, folder, refresh):
    target = folder / "inputs.json"
    source = RUNTIME / "eis-month" / str(end)
    if target.exists() and not refresh:
        data = scheduler.read(target)
        # Legacy frozen snapshots omitted monetary fields. Recover them only
        # from an identical archived record and never rewrite the frozen input.
        if (
            any("contract_id" not in r for r in data["contracts"])
            and (source / "contracts.json").exists()
        ):
            archived = {r["url"]: r for r in archive_contracts(source)}
            for i, row in enumerate(data["contracts"]):
                match = archived.get(row["url"])
                if match and row == {
                    k: v
                    for k, v in match.items()
                    if k not in ("contract_id", "amount", "codes_complete")
                }:
                    data["contracts"][i] = match
        return data
    now = datetime.combine(end, time.max, demand.MSK)
    cfg = scheduler.read(ROOT / "config/settings.json")
    with scheduler.connect(RUNTIME / "live", migrate=False) as live:
        rows = [
            r
            for r in regional.inputs(live, now, [f["name"] for f in cfg["feeds"]])
            if r["source"] != "eis-gosplan"
            and regional.date(r["published"])
            and regional.date(r["published"]) <= now
        ]
    market = (
        scheduler.read(RUNTIME / "early.json")
        if (RUNTIME / "early.json").exists()
        else {}
    )
    stamp = regional.date(market.get("at"))
    prices = market.get("markets", []) if stamp and stamp <= now else []
    data = {
        "rows": rows,
        "markets": prices,
        "market_at": market.get("at") if prices else None,
        "contracts": archive_contracts(source),
        "coverage": scheduler.read(source / "coverage.json"),
        "blocked": cfg.get("blocked_urls", []),
    }
    write_json(target, data)
    return data


def run(end, refresh=False):
    folder = RUNTIME / "demand-history" / str(end)
    folder.mkdir(parents=True, exist_ok=True)
    data = snapshot(end, folder, refresh)
    now = datetime.combine(end, time.max, demand.MSK)
    path = registry_update.active_registry(
        RUNTIME / "registry", ROOT / "data/registry.csv"
    )
    result = regional.analyze(
        data["rows"],
        data["markets"],
        early.SECTORS,
        data["contracts"],
        now,
        data["blocked"],
    )
    signals = result["signals"]
    with scheduler.connect(folder) as db:
        result["candidates"] = regional.publish(
            db, signals, regional.candidates(path, signals)
        )
        with db.transaction():
            mapper.run(db, path)
            validator.run(
                db,
                {
                    "blocked_urls": data["blocked"],
                    "trusted_sources": [],
                    "confirmed_urls": [],
                    "max_age_days": 30,
                },
                now,
            )
        output.run(db, folder, now)
        cards = regional.opportunities(db, now, data["blocked"])
    result["opportunities"] = cards
    result["coverage"] = data["coverage"]
    result["market_at"] = data["market_at"]
    pointer = RUNTIME / "registry/active.json"
    result["registry"] = (
        scheduler.read(pointer).get("changed")
        if pointer.exists()
        and path.name == "registry.csv"
        and path.parent != ROOT / "data"
        else None
    ) or str(path.relative_to(ROOT))
    result["as_of"] = str(end)
    result["hypotheses"] = sum(s["ready"] for s in signals)
    result["companies"] = len({c["inn"] for c in cards})
    result["matched_groups"] = len({(c["region"], c["proof"]["sector"]) for c in cards})
    result["by_channel"] = {
        kind: sum(s["ready"] and kind in s.get("channels", []) for s in signals)
        for kind in ("eis", "news", "chat", "market")
    }
    report = {"scope": "RU", "at": now.isoformat(), "errors": [], "regional": result}
    write_json(folder / "report.json", report)
    write_json(RUNTIME / "demand-history.json", report)
    print(
        {
            k: result[k]
            for k in (
                "notices",
                "news_read",
                "chats_read",
                "hypotheses",
                "matched_groups",
                "companies",
                "candidates",
                "by_channel",
            )
        }
    )
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--end", type=date.fromisoformat, required=True)
    cli.add_argument(
        "--refresh",
        action="store_true",
        help="Replace frozen source inputs with the currently available snapshot",
    )
    args = cli.parse_args()
    run(args.end, args.refresh)
