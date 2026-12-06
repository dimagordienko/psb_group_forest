"""Operator queue and read-only validator preview for one publication at a time."""

import argparse
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree as ET

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from . import validator
from .contracts import Settings
from .database import ROOT, database_url, schema_for
from .document_evidence import EvidenceIndex, load_archive, verify_receipts


def queue(db):
    """One row per publication whose last validation stopped at the trust check."""
    return db.execute("""
        SELECT n.id, n.url, n.source, n.title, n.published, count(*) AS unconfirmed_events
        FROM events e JOIN news n ON n.id=e.news_id
        WHERE n.status='parsed' AND e.status='rejected'
          AND e.reason::jsonb->>'reason_code'='unconfirmed'
        GROUP BY n.id ORDER BY n.id
    """).fetchall()


def source_report(db, sources=()):
    return db.execute(
        """
        WITH facts AS (
            SELECT e.news_id,
                   bool_or(e.map_status='mapped') AS mapped,
                   bool_or(e.status='validated' AND e.is_valid=1) AS validated,
                   bool_or(e.status='needs_manual_review') AS manual_review,
                   bool_or(e.reason::jsonb->>'reason_code'='unconfirmed') AS unconfirmed,
                   bool_or(e.status='validated' AND e.is_valid=1 AND EXISTS (
                       SELECT 1 FROM triggers t WHERE t.event_id=e.id AND t.active=1
                   )) AS triggered
            FROM events e GROUP BY e.news_id
        )
        SELECT n.source, count(*) AS publications,
               count(*) FILTER (WHERE f.news_id IS NOT NULL OR (
                   coalesce(n.keywords,'')<>'' AND n.keywords NOT LIKE 'Отсеяно%%'
               )) AS passed_filter,
               count(*) FILTER (WHERE f.news_id IS NOT NULL) AS with_facts,
               count(*) FILTER (WHERE f.mapped) AS mapped,
               count(*) FILTER (WHERE f.unconfirmed) AS unconfirmed,
               count(*) FILTER (WHERE f.manual_review) AS manual_review,
               count(*) FILTER (WHERE f.validated) AS validated,
               count(*) FILTER (WHERE f.triggered) AS with_active_triggers,
               round(100.0 * count(*) FILTER (WHERE f.validated) / count(*), 4)::float8
                   AS validated_pct
        FROM news n LEFT JOIN facts f ON f.news_id=n.id
        WHERE n.status IS DISTINCT FROM 'retracted'
          AND (cardinality(%s::text[])=0 OR n.source=ANY(%s::text[]))
        GROUP BY n.source ORDER BY n.source
    """,
        (list(sources), list(sources)),
    ).fetchall()


def candidate_rows(db, news_ids):
    # Fetch a superset of every affected validator group, including groups without INN.
    # An unconfirmed cancellation or competing primary may affect other publications.
    return db.execute(
        """
        SELECT e.*, n.source,n.url,n.title,n.body,n.published,n.case_ref,n.status AS news_status
        FROM events e JOIN news n ON n.id=e.news_id
        WHERE (e.event_type, coalesce(e.inn,'')) IN (
            SELECT event_type, coalesce(inn,'') FROM events WHERE news_id=ANY(%s)
        ) ORDER BY e.id
    """,
        (news_ids,),
    ).fetchall()


def summary(db, cfg, now):
    publications = queue(db)
    queued_ids = {row["id"] for row in publications}
    groups = defaultdict(list)
    rows = candidate_rows(db, list(queued_ids)) if queued_ids else []
    verify_receipts(rows, cfg, now)
    for event in rows:
        groups[validator._fact_key(event)].append(event)
    counts = Counter()
    for group in groups.values():
        by_url = defaultdict(list)
        for event in group:
            if (
                event["news_id"] in queued_ids
                and event["status"] == "rejected"
                and json.loads(event["reason"])["reason_code"] == "unconfirmed"
            ):
                by_url[event["url"]].append(event["id"])
        for url, ids in by_url.items():
            decisions = validator.evaluate(group, with_reviewed_url(cfg, url), now)
            for ident in ids:
                counts[json.loads(decisions[ident]["reason"])["reason_code"]] += 1
    return {
        "publications": len(publications),
        "unconfirmed_events": sum(counts.values()),
        "if_each_url_confirmed_separately": dict(sorted(counts.items())),
    }


def document_links(docs, case_ref):
    ref = (case_ref or "").strip()

    def same_reference(doc):
        return bool(ref and ref == (doc["case_ref"] or "").strip())

    links = {}
    for doc in sorted(
        docs,
        key=lambda d: (not same_reference(d), not validator._is_primary(d), d["id"]),
    ):
        if doc["url"] not in links:
            fields = ("url", "source", "quote", "case_ref", "published", "amount_rub")
            links[doc["url"]] = {
                **{k: doc[k] for k in fields},
                "same_reference": same_reference(doc),
            }
            if len(links) == 5:
                break
    return list(links.values())


def preview(db, url, cfg, now, index=None):
    publication = db.execute(
        "SELECT id,source,url,title,body,published,case_ref,status FROM news WHERE url=%s",
        (url,),
    ).fetchone()
    if not publication or publication["status"] != "parsed":
        raise ValueError("По ссылке нет действующей разобранной публикации.")
    rows = candidate_rows(db, [publication["id"]])
    verify_receipts(rows, cfg, now)
    targets = [e for e in rows if e["news_id"] == publication["id"]]
    if not targets:
        raise ValueError("В публикации нет извлечённых событий.")
    keys = {validator._fact_key(e) for e in targets}
    group = [e for e in rows if validator._fact_key(e) in keys]
    reviewed = with_reviewed_url(cfg, url)
    before = validator.evaluate(group, cfg, now)
    after = validator.evaluate(group, reviewed, now)
    candidates = defaultdict(list)
    for row in rows:
        if (
            row["news_status"] == "parsed"
            and row["map_status"] == "mapped"
            and row["inn"]
            and row["url"] != url
            and row["url"] not in cfg["blocked_urls"]
            and (
                row["source"] in cfg["trusted_sources"]
                or row["url"] in cfg["confirmed_urls"]
                or validator._is_primary(row)
            )
        ):
            candidates[(row["inn"], row["event_type"])].append(row)

    def outcome(decision):
        return {
            "status": decision["status"],
            "reason_code": json.loads(decision["reason"])["reason_code"],
        }

    events, related = [], []
    for event in group:
        ident = event["id"]
        row = {
            "id": ident,
            "source": event["source"],
            "url": event["url"],
            "event_type": event["event_type"],
            "subject": event["subject"],
            "object": event["object"],
            "claimed_inn": event["claimed_inn"],
            "inn": event["inn"],
            "quote": event["quote"],
            "amount_rub": event["amount_rub"],
            "case_ref": event["case_ref"],
            "map_status": event["map_status"],
            "matches": json.loads(event["matches"]),
            "warning": event["warning"],
            "current": outcome(before[ident]),
            "if_url_confirmed": outcome(after[ident]),
        }
        if event["news_id"] == publication["id"]:
            docs = (
                candidates[(event["inn"], event["event_type"])]
                if event["map_status"] == "mapped"
                else []
            )

            row["document_candidates"] = document_links(docs, event["case_ref"])
            if index is not None:
                row["document_check"] = index.assess(
                    event, now, cfg["blocked_urls"], cfg["max_age_days"]
                )
            events.append(row)
        else:
            related.append(row)
    # Collector may have folded a second URL into the same news row. Only show current
    # live revisions. An origin is a lead to inspect, never an independent vote.
    origins = db.execute(
        """
        SELECT r.source,r.url,r.published FROM publication_origins o
        JOIN publication_revisions r ON r.id=o.revision_id
        WHERE r.news_id=%s AND NOT r.retracted AND r.url<>%s ORDER BY r.url
    """,
        (publication["id"], url),
    ).fetchall()
    return {
        "publication": publication,
        "events": events,
        "related_events": related,
        "other_origins": origins,
    }


def with_reviewed_url(cfg, url):
    urls = list(cfg.get("confirmed_urls", []))
    if url not in urls:
        urls.append(url)
    return dict(cfg, confirmed_urls=urls)


def save_reviewed_settings(path, cfg, url):
    if url in cfg.get("blocked_urls", []):
        raise ValueError("URL находится в списке блокировки.")
    updated = with_reviewed_url(cfg, url)
    with path.open("x", encoding="utf-8") as file:
        file.write(json.dumps(updated, ensure_ascii=False, indent=2) + "\n")


def evidence_report(db, index, cfg, now, sources=()):
    rows = db.execute(
        """SELECT e.*,n.title,n.body,n.source,n.url,n.published,n.case_ref,n.status AS news_status
           FROM events e JOIN news n ON e.news_id=n.id
           WHERE n.status='parsed' AND (cardinality(%s::text[])=0 OR n.source=ANY(%s::text[]))
           ORDER BY e.id""",
        (list(sources), list(sources)),
    )
    results = []
    counts = Counter()
    for event in rows:
        check = index.assess(event, now, cfg["blocked_urls"], cfg["max_age_days"])
        counts[check["result"]] += 1
        results.append(
            dict(
                event_id=event["id"],
                url=event["url"],
                source=event["source"],
                event_type=event["event_type"],
                inn=event["inn"],
                **check,
            )
        )
    return {
        "as_of": now.isoformat(),
        "events": len(results),
        "counts": dict(counts),
        "decisions": results,
    }


def save_fact_settings(path, cfg, report, paths, corpus=()):
    receipts = []
    for event in report["events"]:
        check = event["document_check"]
        if check["result"] != "primary_fields_match":
            continue
        for doc in check["documents"]:
            if doc["result"] == "primary_fields_match":
                receipts.append(
                    {
                        "revision_sha256": check["revision_sha256"],
                        "document_sha256": doc["sha256"],
                        "document_url": doc["url"],
                        "archive": str(paths[doc["sha256"]].resolve()),
                        "corpus": sorted(
                            {str(p.resolve()) for p in (corpus or paths.values())}
                        ),
                    }
                )
    if not receipts:
        raise ValueError(
            "Нет проверенного первичного документа для текущей версии факта."
        )
    base = list(cfg.get("confirmed_facts", []))
    for r in receipts:
        if r not in base:
            base.append(r)
    with path.open("x", encoding="utf-8") as file:
        json.dump(dict(cfg, confirmed_facts=base), file, ensure_ascii=False, indent=2)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Сверка неподтверждённых публикаций")
    parser.add_argument(
        "--out",
        type=Path,
        default=ROOT / "runtime/live",
        help="Та же папка, что у проверяемого рабочего потока",
    )
    parser.add_argument("--settings", type=Path, default=ROOT / "config/settings.json")
    parser.add_argument(
        "--as-of",
        type=datetime.fromisoformat,
        metavar="ISO_DATETIME",
        help="Момент проверки с часовым поясом для воспроизводимого расчёта",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--url", help="Показать публикацию и результат проверки её URL")
    mode.add_argument(
        "--evidence",
        action="store_true",
        help="Сверить факты схемы с указанными на диске архивами",
    )
    parser.add_argument(
        "--documents",
        type=Path,
        action="append",
        default=[],
        help="Папка архивной выгрузки ФНС debtam или месячных карточек закупок",
    )
    parser.add_argument(
        "--save-fact-settings",
        type=Path,
        metavar="NEW_FILE",
        help="Сохранить настройки с основанием только для совпавшей версии факта",
    )
    mode.add_argument(
        "--summary", action="store_true", help="Посчитать причины по всей очереди"
    )
    mode.add_argument(
        "--sources", action="store_true", help="Показать воронку по источникам"
    )
    parser.add_argument(
        "--source",
        action="append",
        default=[],
        help="Считать только этот источник при --sources или --evidence. Можно повторять.",
    )
    parser.add_argument(
        "--save-reviewed-settings",
        type=Path,
        metavar="NEW_FILE",
        help="После ручной сверки записать настройки с этим URL в новый файл",
    )
    args = parser.parse_args(argv)
    if args.as_of and args.as_of.tzinfo is None:
        parser.error("--as-of требует дату и время с часовым поясом.")
    if args.save_reviewed_settings and not args.url:
        parser.error("Для сохранения решения укажите один проверенный --url.")
    if args.source and not (args.sources or args.evidence):
        parser.error("--source используется с --sources или --evidence.")
    if (
        args.evidence
        and not args.documents
        or args.documents
        and not (args.url or args.evidence)
    ):
        parser.error("--documents требуется для --evidence, также допустим при --url.")
    if args.save_fact_settings and (
        not args.documents or not args.url or args.save_reviewed_settings
    ):
        parser.error(
            "--save-fact-settings требует --url и --documents без --save-reviewed-settings."
        )
    try:
        index = None
        paths = {}
        if args.documents:
            docs = []
            for path in args.documents:
                for doc in load_archive(path):
                    paths[doc.sha256] = path
                    docs.append(doc)
            index = EvidenceIndex(docs)
        if args.url or args.summary or args.evidence:
            cfg = json.loads(args.settings.read_text(encoding="utf-8-sig"))
            effective = Settings.model_validate(cfg).model_dump()
        with psycopg.connect(database_url(), row_factory=dict_row) as db:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            db.execute(
                sql.SQL("SET LOCAL search_path TO {}").format(
                    sql.Identifier(schema_for(args.out))
                )
            )
            now = args.as_of or datetime.now(timezone.utc)
            if args.url:
                report = preview(db, args.url, effective, now, index)
            elif args.evidence:
                report = evidence_report(db, index, effective, now, args.source)
            elif args.summary:
                report = summary(db, effective, now)
            elif args.sources:
                report = source_report(db, args.source)
            else:
                report = queue(db)
        if args.save_reviewed_settings:
            save_reviewed_settings(args.save_reviewed_settings, cfg, args.url)
        if args.save_fact_settings:
            save_fact_settings(
                args.save_fact_settings, cfg, report, paths, args.documents
            )
    except (
        ValueError,
        OSError,
        KeyError,
        AttributeError,
        ArithmeticError,
        ET.ParseError,
    ) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
