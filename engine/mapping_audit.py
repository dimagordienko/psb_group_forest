"""Read-only evaluation. The FNS disclosure supplies labels, not the matcher."""

import argparse
import csv
import hashlib
import json
import re
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

from .mapper import Registry, legal


def without_form(raw):
    # Input intervention only. Do not recover a brand, or tokens, from the reference registry.
    return re.sub(
        r"^(?:общество с ограниченной ответственностью|(?:публичное |непубличное |"
        r"открытое |закрытое )?акционерное общество|публичное акционерное общество|"
        r"ООО|ОАО|ЗАО|ПАО|АО)\s+",
        "",
        raw.strip(),
        flags=re.IGNORECASE,
    )


def classify(expected, eligible, assigned):
    if assigned:
        return "correct" if eligible and expected == assigned else "false_link"
    return "miss" if eligible else "correct_abstention"


def metrics(rows):
    counts = Counter(r["outcome"] for r in rows)
    correct = counts["correct"]
    assigned = correct + counts["false_link"]
    eligible = sum(r["in_registry"] for r in rows)
    return {
        "documents": len(rows),
        "eligible": eligible,
        "assigned": assigned,
        "correct": correct,
        "false_links": counts["false_link"],
        "misses": counts["miss"],
        "correct_abstentions": counts["correct_abstention"],
        "precision": correct / assigned if assigned else None,
        "recall_eligible": correct / eligible if eligible else None,
        "status": dict(Counter(r["status"] for r in rows)),
    }


def membership(registry, ids):
    with registry.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        column = next(reader).index("inn")
        return {row[column] for row in reader if row[column] in ids}


def evaluate_fns(xml, registry, *, offset=10, limit=40):
    raw = xml.read_bytes()
    root = ET.fromstring(raw)
    if root.get("ТипИнф") != "ОТКРДАННЫЕ6":
        raise ValueError("Ожидается официальный XML о задолженности ФНС")
    docs = root.findall("Документ")
    if len(docs) < offset + limit or offset < 0 or limit < 1:
        raise ValueError("Запрошенный диапазон не содержится в файле")
    cases = []
    for pos, doc in enumerate(docs[offset : offset + limit], offset + 1):
        org = doc.find("СведНП")
        cases.append(
            (pos, doc.attrib["ИдДок"], org.attrib["ИННЮЛ"], org.attrib["НаимОрг"])
        )
    ids = {v[2] for v in cases}
    # Independent reference membership: exact comparison of published INN to CSV column, no matcher.
    present = membership(registry, ids)
    explicit = Registry(registry, (ids, set(), set()))
    subjects = {legal(n) for _, _, _, name in cases for n in (name, without_form(name))}
    # Never seed this index with an expected INN. Keep all homonyms across regions.
    blind = Registry(registry, (set(), subjects, set()))
    rows = []
    for pos, ident, inn, name in cases:
        for mode, value, target in (
            ("explicit", name, explicit),
            ("legal_name_only", name, blind),
            ("without_form", without_form(name), blind),
        ):
            status, matches = target.match(
                {
                    "claimed_inn": inn if mode == "explicit" else "",
                    "subject": value,
                    "sector": "",
                    "event_type": "tax",
                }
            )
            assigned = (
                matches[0]["inn"] if status == "mapped" and len(matches) == 1 else None
            )
            rows.append(
                {
                    "position": pos,
                    "document_id": ident,
                    "mode": mode,
                    "subject": value,
                    "source_inn": inn,
                    "in_registry": inn in present,
                    "status": status,
                    "candidates": len(matches),
                    "assigned": assigned,
                    "outcome": classify(inn, inn in present, assigned),
                }
            )
    return {
        "xml": xml.name,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "registry_key": registry.parent.name,
        "offset": offset,
        "limit": limit,
        "metrics": {
            m: metrics([r for r in rows if r["mode"] == m])
            for m in sorted({r["mode"] for r in rows})
        },
        "rows": rows,
    }


def group(n):
    statuses = {e["map_status"] for e in n["events"]}
    return (
        "mapped"
        if "mapped" in statuses
        else "ambiguous"
        if "ambiguous" in statuses
        else "passed"
        if n["passed"]
        else "rejected"
    )


def news_sample(snapshot):
    groups = defaultdict(list)
    for n in snapshot["news"]:
        groups[group(n)].append(n)
    if len({n["url"] for rows in groups.values() for n in rows}) != len(
        snapshot["news"]
    ):
        raise ValueError("Входная выборка содержит повторные URL")
    return [
        n
        for k in sorted(groups)
        for n in sorted(
            groups[k],
            key=lambda n: (hashlib.sha256(n["url"].encode()).hexdigest(), n["url"]),
        )[: 12 if k == "rejected" else 5]
    ]


def replay_filter(sample, publications):
    """Run the actual collector + filter only, in a newly created disposable DB."""
    import psycopg

    from . import collector
    from . import filter as news_filter
    from .acceptance_news import temporary_database
    from .database import ROOT, database_url
    from .scheduler import connect, read

    urls = {r["url"] for r in sample}
    rows = [p for p in publications if p["url"] in urls]
    if {r["url"] for r in rows} != urls or len(rows) != len(urls):
        raise ValueError("Нужен ровно один архивный текст на каждый URL выборки")
    original = database_url()
    with (
        psycopg.connect(original, autocommit=True) as server,
        temporary_database(server, original),
        TemporaryDirectory() as temp,
        closing(connect(Path(temp))) as db,
    ):
        for row in rows:
            collector.save(db, row)
        with db.transaction():
            news_filter.run(db, read(ROOT / "config/rules.yaml"))
        results = db.execute(
            """SELECT o.url, n.status FROM publication_origins o
               JOIN publication_revisions r ON r.id=o.revision_id
               JOIN news n ON n.id=r.news_id"""
        ).fetchall()
    return {r["url"]: r["status"] == "accepted" for r in results}


def evaluate_news(snapshot, annotations, replay=None):
    sample = news_sample(snapshot)
    labels = {a["url"]: a for a in annotations}
    if set(labels) != {n["url"] for n in sample} or len(labels) != len(annotations):
        raise ValueError("Разметка не совпадает с зафиксированной выборкой")
    if replay is not None and set(replay) != set(labels):
        raise ValueError("Результат фильтра неполон")
    result = defaultdict(Counter)
    current = defaultdict(lambda: defaultdict(Counter))
    cases = []
    for n in sample:
        url = n["url"]
        label = labels[url]
        if label["relevance"] not in {"direct", "review", "none"}:
            raise ValueError("Неизвестный класс разметки")
        result[group(n)][label["relevance"]] += 1
        if replay is not None:
            current[group(n)]["accepted" if replay[url] else "rejected"][
                label["relevance"]
            ] += 1
        assigned = sorted(
            {
                e["inn"]
                for e in n["events"]
                if e["map_status"] == "mapped" and e.get("inn")
            }
        )
        if assigned:
            reference = (
                label.get("reference_inn") if label.get("reference_url") else None
            )
            case = {
                "url": url,
                "mapped_inns": assigned,
                "reference_inn": reference,
                "result": "unverified",
            }
            if reference and len(assigned) == 1:
                case["result"] = "correct" if assigned == [reference] else "wrong"
            cases.append(case)
    counts = Counter(c["result"] for c in cases)
    total = counts["correct"] + counts["wrong"]
    return {
        "snapshot_population": dict(Counter(group(n) for n in snapshot["news"])),
        "reviewed": len(labels),
        "baseline": dict(result),
        "current_filter_by_baseline_group": dict(current)
        if replay is not None
        else None,
        "identity": {
            "assigned_articles": len(cases),
            "verified": total,
            "correct": counts["correct"],
            "wrong": counts["wrong"],
            "unverified": counts["unverified"],
            "precision_verified": counts["correct"] / total if total else None,
            "cases": cases,
        },
    }


def evaluate_eis(snapshot, cards, registry):
    raw = snapshot.read_bytes()
    news = json.loads(raw)["news"]
    expected_urls = {n["url"] for n in news}
    if len(expected_urls) != len(news):
        raise ValueError("Повторные URL в журнале")
    suppliers = {}
    files = {}
    for path in sorted(cards.glob("*.json")):
        card_raw = path.read_bytes()
        for item in json.loads(card_raw):
            url = item.get("eis_url")
            if url not in expected_urls:
                continue
            inns = {s["inn"] for s in item["legal_entity_suppliers"] if s.get("inn")}
            if url in suppliers and inns != suppliers[url]:
                raise ValueError("Противоречивые версии поставщиков")
            suppliers[url] = inns
            files[path.name] = hashlib.sha256(card_raw).hexdigest()
    ids = {inn for inns in suppliers.values() for inn in inns}
    present = membership(registry, ids)
    rows = []
    counts = Counter()
    for n in news:
        url = n["url"]
        refs = suppliers.get(url, set())
        assigned = {
            e["inn"]
            for e in n["events"]
            if e["map_status"] == "mapped" and e.get("inn")
        }
        counts["with_reference"] += bool(refs)
        counts["assigned_documents"] += bool(assigned)
        counts["with_eligible_supplier"] += bool(refs & present)
        counts["reference_pairs"] += len(refs)
        counts["eligible_pairs"] += len(refs & present)
        counts["assigned_pairs"] += len(assigned)
        counts["correct_pairs"] += len(assigned & refs & present)
        counts["missing_eligible_pairs"] += len((refs & present) - assigned)
        counts["wrong_pairs"] += len(assigned - (refs & present)) if refs else 0
        counts["unverified_pairs"] += len(assigned) if not refs else 0
        rows.append(
            {
                "url": url,
                "source_suppliers": sorted(refs),
                "eligible": sorted(refs & present),
                "assigned": sorted(assigned),
                "statuses": sorted({e["map_status"] for e in n["events"]}),
            }
        )
    return {
        "snapshot_sha256": hashlib.sha256(raw).hexdigest(),
        "cards_sha256": files,
        "registry_key": registry.parent.name,
        "metrics": {"documents": len(news), **counts},
        "rows": rows,
    }


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="command", required=True)
    fns = sub.add_parser("fns")
    fns.add_argument("--xml", type=Path, required=True)
    fns.add_argument("--registry", type=Path, required=True)
    news = sub.add_parser("news")
    news.add_argument("--snapshot", type=Path, required=True)
    news.add_argument("--labels", type=Path, required=True)
    news.add_argument(
        "--publications",
        type=Path,
        help="Повторить фильтр на текстах в отдельной временной PostgreSQL",
    )
    eis = sub.add_parser("eis")
    eis.add_argument("--snapshot", type=Path, required=True)
    eis.add_argument("--cards", type=Path, required=True)
    eis.add_argument("--registry", type=Path, required=True)
    for cmd in (fns, news, eis):
        cmd.add_argument("--out", type=Path, required=True)
    args = cli.parse_args(argv)
    if args.command == "fns":
        report = evaluate_fns(args.xml, args.registry)
    elif args.command == "eis":
        report = evaluate_eis(args.snapshot, args.cards, args.registry)
    else:
        snapshot, labels = [
            json.loads(p.read_text(encoding="utf8"))
            for p in (args.snapshot, args.labels)
        ]
        replay = None
        if args.publications:
            replay = replay_filter(
                news_sample(snapshot),
                json.loads(args.publications.read_text(encoding="utf8")),
            )
        report = evaluate_news(snapshot, labels, replay)
        report["snapshot_sha256"] = hashlib.sha256(
            args.snapshot.read_bytes()
        ).hexdigest()
        if args.publications:
            report["publications_sha256"] = hashlib.sha256(
                args.publications.read_bytes()
            ).hexdigest()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(report.get("metrics", report), ensure_ascii=False))


if __name__ == "__main__":
    main()
