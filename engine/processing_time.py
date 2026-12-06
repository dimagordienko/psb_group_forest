"""Timing of actual pipeline runs, independent of the dates in their input."""

import argparse
import json
from datetime import datetime, timedelta, timezone
from math import isfinite
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from .database import ROOT, database_url, schema_for


def mean_full_cycle(db, now):
    """Elapsed wall time for completed, successful full runs in the live schema."""
    return db.execute(
        """SELECT count(*) AS cycles, avg(duration_ms)::float8 / 1000 AS cycle_seconds
           FROM pipeline_runs WHERE stage='all' AND status='ok' AND duration_ms >= 0
             AND ended_at > %s AND ended_at <= %s""",
        (now - timedelta(days=30), now),
    ).fetchone()


def mean_first_decision(db, now):
    """Arithmetic mean per publication received in the past 30 days."""
    return db.execute(
        """WITH decisions AS (
            SELECT n.id, n.received_at,
                   CASE WHEN count(e.id) = 0 THEN n.finished_at
                        ELSE min(e.first_decision_at) FILTER
                            (WHERE e.first_decision_at >= n.received_at) END AS decided
            FROM news n LEFT JOIN events e ON e.news_id = n.id
            WHERE n.received_at >= %s AND n.received_at <= %s AND n.status <> 'retracted'
            GROUP BY n.id
        )
        SELECT count(*) AS tracked,
               count(*) FILTER (WHERE decided BETWEEN received_at AND %s) AS measured,
               avg(extract(epoch FROM decided-received_at)) FILTER
                   (WHERE decided BETWEEN received_at AND %s)::float8 AS mean_seconds
        FROM decisions""",
        (now - timedelta(days=30), now, now, now),
    ).fetchone()


def measurements(db, start, end, now, ids=None, *, exclude_source=None):
    if not db.execute("""SELECT 1 FROM information_schema.columns
        WHERE table_schema=current_schema() AND table_name='news' AND column_name='received_at'""").fetchone():
        return []
    rows = db.execute(
        """
        SELECT n.id AS news_id,n.source,n.title,e.id AS event_id,
               coalesce(e.status,n.status) AS status,n.received_at AS received,
               CASE WHEN e.id IS NOT NULL THEN 'event'
                    WHEN n.status='parse_failed' THEN 'failure'
                    WHEN starts_with(n.keywords,'Отсеяно · ') THEN 'filter'
                    WHEN n.finished_at IS NOT NULL THEN 'empty' ELSE 'pending' END AS outcome,
               extract(epoch FROM (CASE WHEN e.id IS NULL THEN n.finished_at
                                      ELSE e.first_decision_at END - n.received_at))::float8 AS decision,
               extract(epoch FROM (e.available_at-e.validated_at))::float8 AS delivery,
               extract(epoch FROM (e.available_at-n.received_at))::float8 AS received_to_cabinet,
               (e.review_started_at IS NOT NULL) AS reviewing,
               extract(epoch FROM CASE WHEN e.review_started_at IS NULL THEN e.review_wait
                   ELSE coalesce(e.review_wait,interval '0') + (%(now)s-e.review_started_at)
                   END)::float8 AS review
        FROM news n LEFT JOIN events e ON e.news_id=n.id
        WHERE n.received_at IS NOT NULL AND n.status<>'retracted'
          AND (%(exclude_source)s::text IS NULL OR n.source <> %(exclude_source)s)
          AND (%(start)s::timestamptz IS NULL OR n.received_at >= %(start)s)
          AND (%(end)s::timestamptz IS NULL OR n.received_at < %(end)s)
          AND (%(ids)s::int[] IS NULL OR n.id=ANY(%(ids)s))
        ORDER BY n.received_at DESC,n.id,e.id
    """,
        {"start": start, "end": end, "now": now, "ids": ids,"exclude_source":exclude_source},
    ).fetchall()
    for row in rows:
        row["received"] = row["received"].isoformat()
        for key in ("decision", "delivery", "review", "received_to_cabinet"):
            if row[key] is not None and row[key] < 0:
                row[key] = None
    return rows


def distribution(values):
    ordered = sorted(x for x in values if x is not None and x >= 0)
    if not ordered:
        return {"count": 0, "median": None, "p95": None}

    def percentile(p):
        index = (len(ordered) - 1) * p
        lo = int(index)
        return ordered[lo] + (ordered[min(lo + 1, len(ordered) - 1)] - ordered[lo]) * (
            index - lo
        )

    return {"count": len(ordered), "median": percentile(0.5), "p95": percentile(0.95)}


def timing_stats(db, start, end, now, *, exclude_source=None):
    rows = measurements(db, start, end, now, exclude_source=exclude_source)
    groups = {}
    for row in rows:
        groups.setdefault(row["outcome"], []).append(row["decision"])
        if row["delivery"] is not None:
            groups.setdefault("delivery", []).append(row["delivery"])
        if row["received_to_cabinet"] is not None:
            groups.setdefault("received_to_cabinet", []).append(row["received_to_cabinet"])
        if row["review"] is not None:
            groups.setdefault("waiting" if row["reviewing"] else "review", []).append(
                row["review"]
            )
    return {
        "groups": {k: distribution(v) for k, v in groups.items() if k != "pending"},
        "records": rows[:100],
    }


def elapsed(start, end):
    if start is None or end is None or not isfinite(end - start) or end < start:
        return None
    return round(end - start, 6)


def breakdown(snapshot):
    total = elapsed(snapshot.get("start"), snapshot.get("end"))
    stages = []
    for step in snapshot.get("steps", []):
        seconds = elapsed(step.get("start"), step.get("end"))
        stages.append(
            {
                "stage": step["name"],
                "status": step["state"],
                "seconds": seconds,
                "percent": round(seconds * 100 / total, 2)
                if total and seconds is not None
                else None,
            }
        )
    measured = [s for s in stages if s["seconds"] is not None]
    outside = None
    if total is not None and len(measured) == len(stages):
        outside = elapsed(sum(s["seconds"] for s in measured), total)
    return {
        "status": snapshot["state"],
        "seconds": total,
        "stages": stages,
        "outside_stages_seconds": outside,
        "longest_stage": max(measured, key=lambda s: s["seconds"])["stage"]
        if measured
        else None,
    }


def decision_window(item, steps, received):
    """Bound the first decision for a new item in one complete pass."""
    if item["status"] == "parse_failed":
        stage = "parse"
    elif item["status"] != "parsed":
        return None
    elif item["events"]:
        stage = "validate"
        if any(not e.get("reason") for e in item["events"]):
            return None
    elif (item.get("keywords") or "").startswith("Отсеяно · "):
        stage = "filter"
    elif item.get("passed"):
        stage = "parse"
    else:
        return None
    step = steps.get(stage, {})
    if step.get("state") not in ("ok", "warning"):
        return None
    low = elapsed(received, step.get("start"))
    high = elapsed(received, step.get("end"))
    if low is None or high is None or low > high:
        return None
    return {"stage": stage, "min_seconds": low, "max_seconds": high}


def cabinet_windows(db, steps, news_ids):
    """Bound the history commit between its transaction start and output completion."""
    from .monitor import client_row

    notify = steps.get("notify", {})
    validate = steps.get("validate", {})
    history = schema_for(ROOT / "runtime/live") + ".client_history"
    if (
        notify.get("state") != "ok"
        or not validate.get("end")
        or not db.execute("SELECT to_regclass(%s) AS name", (history,)).fetchone()[
            "name"
        ]
    ):
        return {}
    keys = {}
    for row in db.execute(
        """SELECT s.*,e.news_id FROM stream s JOIN events e ON e.id=s.event_id
           WHERE e.news_id=ANY(%s)""",
        (news_ids,),
    ):
        keys[client_row(row)["event_key"]] = row["news_id"]
    if not keys:
        return {}
    windows = {}
    for row in db.execute(
        f"""SELECT event_key, min(recorded_at) AS first_write FROM {history}
            WHERE category='event' AND event_key=ANY(%s) GROUP BY event_key""",
        (list(keys),),
    ):
        stamp = row["first_write"].timestamp()
        if notify["start"] <= stamp <= notify["end"] and stamp >= validate["end"]:
            ident = keys[row["event_key"]]
            lower = elapsed(validate["end"], stamp)
            if ident not in windows or lower < windows[ident]["min_seconds"]:
                windows[ident] = {
                    "min_seconds": lower,
                    "max_seconds": elapsed(validate["start"], notify["end"]),
                }
    return windows


def records(db, snapshot):
    """Only infer intervals for rows received during this snapshot's collection."""
    steps = {s["name"]: s for s in snapshot["steps"]}
    collect = steps.get("collect", {})
    arrivals = {
        r["id"]: r["collected"]
        for r in db.execute(
            "SELECT id,collected FROM news WHERE id=ANY(%s)",
            ([n["id"] for n in snapshot["news"]],),
        )
    }
    cabinet = cabinet_windows(db, steps, list(arrivals))
    exact = {}
    for row in measurements(
        db,
        None,
        datetime.fromtimestamp(snapshot["end"], timezone.utc)
        if snapshot.get("end")
        else None,
        datetime.now(timezone.utc),
        list(arrivals),
    ):
        exact.setdefault(row["news_id"], []).append(row)
    result = []
    for item in snapshot["news"]:
        stamp = arrivals.get(item["id"])
        window = None
        if (
            stamp
            and snapshot["state"] in ("ok", "warning")
            and snapshot["stage"] == "all"
        ):
            try:
                received = datetime.fromisoformat(stamp)
            except ValueError:
                received = None
            if (
                received
                and received.tzinfo
                and collect.get("end") is not None
                and (collect["start"] <= received.timestamp() <= collect["end"])
            ):
                window = decision_window(item, steps, received.timestamp())
        result.append(
            {
                "news_id": item["id"],
                "source": item["source"],
                "measurements": exact.get(item["id"], []),
                "received": stamp,
                "decision_window": window,
                "decision_to_cabinet": cabinet.get(item["id"]) if window else None,
            }
        )
    return result


def main():
    parser = argparse.ArgumentParser(description="Время обработки по журналам запусков")
    parser.add_argument(
        "snapshots", type=Path, nargs="+", help="Файл JSON из папки monitor"
    )
    parser.add_argument(
        "--records",
        action="store_true",
        help="Добавить интервалы до решения для новых записей из PostgreSQL",
    )
    args = parser.parse_args()
    reports = []
    for path in args.snapshots:
        snapshot = json.loads(path.read_text(encoding="utf-8-sig"))
        report = {"run": path.name, **breakdown(snapshot)}
        if args.records:
            with psycopg.connect(database_url(), row_factory=dict_row) as db:
                db.execute("SET TRANSACTION READ ONLY")
                db.execute(
                    f"SET LOCAL search_path TO {schema_for(path.resolve().parents[1])}"
                )
                report["records"] = records(db, snapshot)
        reports.append(report)
    print(json.dumps(reports, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
