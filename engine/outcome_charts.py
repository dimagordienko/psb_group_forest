"""Counts for the dashboard. Each publication contributes to exactly one outcome."""

import csv
import json
import logging
from collections import Counter


def news_outcomes(db, bounds):
    rows = db.execute(
        """SELECT outcome, count(*) AS n FROM (
             SELECT CASE
               WHEN n.status='retracted' THEN 'withdrawn'
               WHEN n.status='parsed' AND starts_with(n.keywords,'Отсеяно · ') THEN 'filtered'
               WHEN n.status='parse_failed' THEN 'failed'
               WHEN n.status<>'parsed' OR n.status IS NULL THEN 'pending'
               WHEN bool_or(e.status='validated' AND t.active=1 AND t.notified_at IS NOT NULL)
                 THEN 'delivered'
               WHEN bool_or(e.status IN ('pending','needs_manual_review')
                            OR (e.status='validated' AND t.active=1))
                 THEN 'pending'
               WHEN bool_or(e.status='validated') THEN 'no_product'
               ELSE 'later' END AS outcome
             FROM news n LEFT JOIN events e ON e.news_id=n.id
             LEFT JOIN triggers t ON t.event_id=e.id
             WHERE (%(start)s::timestamptz IS NULL OR n.collected::timestamptz >= %(start)s)
               AND n.collected::timestamptz < %(end)s AND n.source <> 'regional-demand'
               AND NOT starts_with(n.source,'chat:') AND NOT starts_with(n.source,'eis-')
               AND n.source <> 'archive-sprosradar-44'
             GROUP BY n.id
           ) outcomes GROUP BY outcome""",
        bounds,
    )
    return {row["outcome"]: row["n"] for row in rows}


def _read(path):
    return json.loads(path.read_bytes())


def complete_outcomes(folder, expected):
    with (folder / "stream.csv").open(encoding="utf-8-sig", newline="") as stream:
        delivered = {
            row["url"] for row in csv.DictReader(stream, delimiter=";")
            if row["active"] == "1" and row["notified_at"]
        }
    for path in sorted((folder / "monitor").glob("*.json"), reverse=True):
        run = _read(path)
        if run["stage"] != "all" or run["state"] not in ("ok", "warning"):
            continue
        docs = {doc["url"]: doc for doc in run["news"]}
        if len(docs) != expected or not delivered.issubset(docs):
            continue
        counts = Counter()
        for url, doc in docs.items():
            events = doc["events"]
            if url in delivered:
                key = "delivered"
            elif doc["status"] == "retracted":
                key = "withdrawn"
            elif doc["status"] == "parse_failed":
                key = "failed"
            elif doc["status"] != "parsed":
                key = "pending"
            elif not doc["passed"]:
                key = "filtered"
            elif any(e["is_valid"] is None or e["products"] for e in events):
                key = "pending"
            elif any(e["is_valid"] == 1 for e in events):
                key = "no_product"
            else:
                key = "later"
            counts[key] += 1
        return {"counts": dict(counts), "run": path.name}
    return None


def rbc_reviewed_outcomes(root):
    # Replays can cover the same URLs. Select one completed, reviewed run.
    candidates = []
    for path in root.glob("rbc-history-reviewed-*/sources-after.json"):
        try:
            report = next(row for row in _read(path) if row["source"] == "rbc")
            result = complete_outcomes(path.parent, report["publications"])
            if result:
                candidates.append(result)
        except (OSError, ValueError, KeyError, TypeError, StopIteration):
            continue
    return max(candidates, key=lambda item: item["run"], default=None)


def eis_outcomes(root):
    # Each replay has its own schema. Use one complete monthly snapshot so
    # overlapping weekly/monthly runs never multiply the denominator.
    candidates = []
    for path in root.glob("eis-month-*/coverage.json"):
        try:
            coverage = _read(path)
            candidates.append((coverage["end"], path.parent, coverage))
        except (OSError, ValueError, KeyError):
            continue
    for _, folder, coverage in sorted(candidates, key=lambda x: (x[0], x[1]), reverse=True):
        try:
            result = complete_outcomes(folder, coverage["imported"])
            if result:
                return {**result, "start": coverage["start"], "end": coverage["end"]}
        except (OSError, ValueError, KeyError, TypeError):
            logging.getLogger(__name__).warning("Incomplete EIS replay in %s", folder)
    return None


def channel_links(root, dataset):
    snapshots = []
    for scope, name in (("live", "early.json"), ("archive", "demand-history.json")):
        if dataset not in (scope, "all"):
            continue
        try:
            report = _read(root / name)
            groups, channels = Counter(), Counter()
            for signal in report["regional"]["signals"]:
                if not signal.get("ready"):
                    continue
                raw = signal.get("channels")
                if not isinstance(raw, list) or not raw:
                    groups["unknown"] += 1
                    continue
                keys = set(raw)
                groups["linked" if len(keys) >= 2 else "single"] += 1
                channels.update(keys)
            snapshots.append({"scope": scope, "at": report.get("at"),
                              "counts": dict(groups), "channels": dict(channels)})
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return snapshots
