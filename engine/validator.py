import json
from collections import defaultdict
from datetime import timedelta

from .collector import date


def run(db, cfg, now):
    events = db.execute("""SELECT e.*,n.source,n.url,n.published,n.case_ref,n.title,n.body
                           FROM events e JOIN news n ON n.id=e.news_id""").fetchall()
    conflicts = defaultdict(set)
    disputed = set()
    for e in events:
        if e["warning"]:
            disputed.add((e["news_id"], e["event_type"]))
        if e["case_ref"] and e["url"] not in cfg["blocked_urls"]:
            conflicts[e["case_ref"]].add(
                (
                    e["event_type"],
                    e["inn"],
                    e["sector"],
                    e["amount_rub"],
                    bool(e["warning"]),
                )
            )
    seen = set()
    for e in sorted(events, key=lambda row: row["id"]):
        issues = []
        if e["map_status"] != "mapped":
            issues.append(e["map_status"])
        if e["warning"]:
            issues.append(e["warning"])
        elif (e["news_id"], e["event_type"]) in disputed:
            issues.append("disputed_article")
        if e["quote"] not in (e["title"] + "\n" + e["body"]):
            issues.append("missing_quote")
        dt = date(e["published"])
        if not dt or not timedelta(0) <= now - dt <= timedelta(
            days=cfg["max_age_days"]
        ):
            issues.append("invalid_date")
        if e["url"] in cfg["blocked_urls"]:
            issues.append("blocked")
        if (
            e["source"] not in cfg["trusted_sources"]
            and e["url"] not in cfg["confirmed_urls"]
        ):
            issues.append("unconfirmed")
        if e["case_ref"] and len(conflicts[e["case_ref"]]) > 1:
            issues.append("conflicting_reports")
        matches = json.loads(e["matches"])
        active = [c for c in matches if c["active"] == "1"]
        if matches and not active:
            issues.append("inactive")
        key = (
            e["case_ref"] or " ".join(e["quote"].casefold().split()),
            e["event_type"],
            e["inn"],
            e["sector"],
        )
        if not issues:
            if key in seen:
                issues.append("duplicate")
            else:
                seen.add(key)
        approved = [] if issues else active
        db.execute(
            """UPDATE events SET status=?,is_valid=?,reason=?,approved=? WHERE id=?""",
            (
                "validated" if approved else "rejected",
                bool(approved),
                ", ".join(issues) or f"active {len(active)}/{len(matches)}",
                json.dumps(approved, ensure_ascii=False),
                e["id"],
            ),
        )
