"""Pipeline run telemetry and read-only statistics for the client dashboard."""

import json
import os
from collections import Counter
from datetime import datetime, timedelta, timezone

from .outcome_charts import news_outcomes
from .processing_time import timing_stats
from .regional import KIND as HYPOTHESIS_KIND
from .regional import SOURCE as HYPOTHESIS_SOURCE

PERIODS = {"24h": 1, "7d": 7, "30d": 30}
SUMMARY = (
    ("collected", "Собрано публикаций"),
    ("filtered", "Прошло фильтр"),
    ("events", "Извлечено событий"),
    ("mapped", "Привязано к ИНН"),
    ("validated", "Прошло валидацию"),
    ("rejected", "Отклонено"),
    ("triggers", "Предложения"),
    ("risk_signals", "Риск-сигналы"),
    ("notified", "Строк записано в журнал уведомлений"),
)
FUNNEL = (
    ("collected", "Публикации"),
    ("filtered", "Фильтр"),
    ("events", "Разбор событий"),
    ("mapped", "Сопоставление"),
    ("validated", "Валидация"),
    ("signals", "Сигналы"),
    ("notified", "Строк в журнале уведомлений"),
)


def period_bounds(params, *, now=None):
    now = now or datetime.now(timezone.utc)
    period = params.get("period", ["30d"])[0]
    if period not in (*PERIODS, "all"):
        raise ValueError("Неизвестный период")

    def parse(name):
        raw = params.get(name, [None])[0]
        if raw is None:
            return None
        try:
            value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"Некорректная дата в параметре {name}") from exc
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value

    end = parse("to") or now
    start = parse("from")
    if start is None and period in PERIODS:
        start = end - timedelta(days=PERIODS[period])
    if start is not None and start >= end:
        raise ValueError("Начало периода должно предшествовать концу")
    return start, end


def start_run(db, stage):
    model = os.getenv("LLM_MODEL") or (
        "Yandex Cloud" if os.getenv("YANDEX_CLOUD_MODEL") else "local"
    )
    return db.execute(
        """INSERT INTO pipeline_runs(stage, rules_version, model)
           VALUES (%s, 'rules.yaml', %s) RETURNING id""",
        (stage, model),
    ).fetchone()["id"]


def record_error(db, run_id, stage, message, *, source=None):
    db.execute(
        "INSERT INTO pipeline_errors(run_id,stage,source,error) VALUES (%s,%s,%s,%s)",
        (run_id, stage, source, message),
    )


def finish_run(db, run_id, steps, errors, *, status=None):
    times = {
        step["name"]: round(max(0, step["end"] - step["start"]) * 1000)
        for step in steps
        if "end" in step
    }
    db.execute(
        """UPDATE pipeline_runs
           SET status=%s, ended_at=CURRENT_TIMESTAMP,
               duration_ms=greatest(0, extract(epoch FROM CURRENT_TIMESTAMP-started_at)*1000),
               processed=(SELECT count(*) FROM news),
               errors=%s, collected=(SELECT count(*) FROM news),
               filtered=(SELECT count(*) FROM news
                         WHERE status IN ('accepted','parsed','parse_failed')
                         AND coalesce(keywords,'') NOT LIKE 'Отсеяно · %%'),
               events=(SELECT count(*) FROM events),
               mapped=(SELECT count(*) FROM events WHERE nullif(inn,'') IS NOT NULL),
               validated=(SELECT count(*) FROM events WHERE status='validated'),
               triggers=(SELECT count(*) FROM triggers WHERE active=1),
               risk_signals=(SELECT count(*) FROM triggers WHERE active=1 AND kind='risk'),
               notified=(SELECT count(*) FROM triggers WHERE notified_at IS NOT NULL),
               stage_stats=%s WHERE id=%s""",
        (status or ("partial" if errors else "ok"), errors, json.dumps(times), run_id),
    )


def stats_payload(db, params, *, now=None):
    now = now or datetime.now(timezone.utc)
    start, end = period_bounds(params, now=now)
    bounds = {"start": start, "end": end}
    scope = params.get("scope", ["all"])[0]
    if scope not in {"all", "direct"}:
        raise ValueError("Ожидается scope=direct или scope=all")
    # Existing API consumers can still request the original combined cohort.
    # The admin panel explicitly requests direct publications.
    direct = scope == "direct"
    demand = db.execute(
        """SELECT count(DISTINCT n.id) AS records,
                  count(e.id) AS events,
                  count(e.id) FILTER (WHERE n.status='parsed' AND e.status='hypothesis') AS eligible_events,
                  count(DISTINCT e.inn) FILTER (WHERE n.status='parsed' AND e.status='hypothesis') AS eligible_companies
           FROM news n LEFT JOIN events e ON e.news_id=n.id AND e.event_type=%(kind)s
           WHERE n.source=%(source)s
             AND (%(start)s::timestamptz IS NULL OR n.collected::timestamptz >= %(start)s)
             AND n.collected::timestamptz < %(end)s""",
        dict(bounds, kind=HYPOTHESIS_KIND, source=HYPOTHESIS_SOURCE),
    ).fetchone()
    cohort = """WITH selected_news AS (
        SELECT id,status,keywords,parse_attempts FROM news
        WHERE (%(start)s::timestamptz IS NULL OR collected::timestamptz >= %(start)s)
          AND collected::timestamptz < %(end)s
          AND (NOT %(direct)s OR source<>%(synthetic)s)
    ), selected_events AS (
        SELECT e.id,e.news_id,e.inn,e.event_type,e.map_status,e.status,e.reason
        FROM events e JOIN selected_news n ON n.id=e.news_id
    ), selected_triggers AS (
        SELECT t.kind,t.product,t.inn,t.company,t.notified_at,t.active
        FROM triggers t JOIN selected_events e ON e.id=t.event_id
    ) """

    def metrics(values):
        return db.execute(
            cohort
            + """SELECT
                (SELECT count(*) FROM selected_news) AS collected,
                (SELECT count(*) FROM selected_news WHERE status IN ('accepted','parsed','parse_failed')
                    AND coalesce(keywords,'') NOT LIKE 'Отсеяно · %%') AS filtered,
                (SELECT count(*) FROM selected_events) AS events,
                (SELECT count(*) FROM selected_events WHERE nullif(inn,'') IS NOT NULL) AS mapped,
                (SELECT count(*) FROM selected_events WHERE status='validated') AS validated,
                (SELECT count(*) FROM selected_events WHERE status='rejected') AS rejected,
                (SELECT count(*) FROM selected_triggers WHERE kind='sale' AND active=1) AS triggers,
                (SELECT count(*) FROM selected_triggers WHERE kind='risk' AND active=1) AS risk_signals,
                (SELECT count(*) FROM selected_triggers WHERE notified_at IS NOT NULL) AS notified""",
            dict(values, direct=direct, synthetic=HYPOTHESIS_SOURCE),
        ).fetchone()

    counts = metrics(bounds)
    previous = metrics({"start": start - (end - start), "end": start}) if start else {}
    bounds.update(direct=direct, synthetic=HYPOTHESIS_SOURCE)
    summary = []
    for key, label in SUMMARY:
        before = previous.get(key)
        summary.append(
            {
                "key": key,
                "label": label,
                "value": counts[key],
                "change": round((counts[key] - before) * 100 / before, 1)
                if before
                else None,
            }
        )

    counts["signals"] = counts["triggers"] + counts["risk_signals"]
    # Publication, event, and signal counts have different units.
    funnel = [
        {"key": key, "label": label, "value": counts[key]} for key, label in FUNNEL
    ]
    reasons = Counter()
    for row in db.execute(
        cohort
        + """SELECT status, keywords, count(*) AS n FROM selected_news
                    WHERE keywords LIKE 'Отсеяно · %%' OR status='parse_failed'
                    GROUP BY status,keywords""",
        bounds,
    ):
        if row["status"] == "parse_failed":
            reasons["Парсинг", "Разбор остановлен"] += row["n"]
        else:
            reasons["Фильтр", row["keywords"].removeprefix("Отсеяно · ")] += row["n"]
    for row in db.execute(
        cohort
        + """SELECT status,map_status,reason,count(*) AS n FROM selected_events
                    WHERE status IN ('rejected','needs_manual_review') OR map_status='not_found'
                    GROUP BY status,map_status,reason""",
        bounds,
    ):
        if row["map_status"] == "not_found":
            reasons["Маппинг", "ИНН не найден"] += row["n"]
        if row["status"] in ("rejected", "needs_manual_review"):
            message = (
                "Требуется ручная проверка"
                if row["status"] == "needs_manual_review"
                else "Отклонено валидатором"
            )
            reason = row["reason"] or ""
            if reason.startswith("{"):
                try:
                    message = json.loads(reason).get("reason_text") or message
                except ValueError:
                    pass
            reasons["Валидация", message] += row["n"]

    sources = []
    for row in db.execute(
        """SELECT source,runs,inserted,failures,last_success_at,last_status
           FROM collection_state ORDER BY source,entrypoint"""
    ):
        sources.append(
            {
                "source": row["source"],
                "collected": row["inserted"],
                "errors": row["failures"],
                "error_ratio": round(row["failures"] * 100 / row["runs"], 1)
                if row["runs"]
                else None,
                "last_success": row["last_success_at"],
                "status": {
                    "succeeded": "ok",
                    "running": "running",
                    "deferred": "warning",
                }.get(row["last_status"], "error"),
            }
        )

    event_types = db.execute(
        cohort
        + """SELECT event_type AS name,count(*) AS count FROM selected_events
                    GROUP BY event_type ORDER BY count DESC,name""",
        bounds,
    ).fetchall()
    trigger_types = db.execute(
        cohort
        + """SELECT product AS name,count(*) AS count FROM selected_triggers WHERE active=1
                    GROUP BY product ORDER BY count DESC,name""",
        bounds,
    ).fetchall()
    companies = db.execute(
        cohort
        + """SELECT inn,max(company) AS company,count(*) AS n FROM selected_triggers WHERE active=1
                    GROUP BY inn ORDER BY n DESC,inn LIMIT 10""",
        bounds,
    ).fetchall()
    runs = db.execute(
        """SELECT * FROM pipeline_runs
           WHERE (%(start)s::timestamptz IS NULL OR started_at >= %(start)s)
             AND started_at < %(end)s ORDER BY started_at DESC LIMIT 100""",
        bounds,
    ).fetchall()
    errors = db.execute(
        """SELECT * FROM pipeline_errors
           WHERE (%(start)s::timestamptz IS NULL OR occurred_at >= %(start)s)
             AND occurred_at < %(end)s ORDER BY occurred_at DESC LIMIT 50""",
        bounds,
    ).fetchall()
    pending = db.execute(
        cohort
        + """SELECT coalesce(sum(parse_attempts),0) AS retry_count,
                    (SELECT count(*) FROM selected_news n
                     WHERE NOT EXISTS (SELECT 1 FROM selected_events e
                        WHERE e.news_id=n.id AND nullif(e.inn,'') IS NOT NULL)) AS unmapped,
                    (SELECT count(DISTINCT inn) FROM selected_triggers WHERE active=1) AS companies,
                    (SELECT count(DISTINCT news_id) FROM selected_events
                       WHERE map_status IN ('not_found','ambiguous','conflict','error')) AS unresolved
                    FROM selected_news""",
        bounds,
    ).fetchone()
    duplicates = db.execute(
        "SELECT coalesce(sum(duplicate),0) AS n FROM collection_state"
    ).fetchone()["n"]
    for row in sources + runs + errors:
        for key, value in row.items():
            if isinstance(value, datetime):
                row[key] = value.isoformat()

    return {
        "updated_at": now.isoformat(),
        "timing": timing_stats(db, start, end, now, exclude_source=HYPOTHESIS_SOURCE if direct else None),
        "scope": scope,
        "demand_hypotheses": demand,
        "period": {"from": start.isoformat() if start else None, "to": end.isoformat()},
        "summary": summary,
        "news_outcomes": news_outcomes(db, bounds),
        "funnel": funnel,
        "rejections": [
            {"stage": stage, "reason": reason, "count": n}
            for (stage, reason), n in reasons.most_common()
        ],
        "sources": sources,
        "events": {
            "types": event_types,
            "triggers": trigger_types,
            "top_companies": companies,
        },
        "runs": runs,
        "errors": errors,
        "quality": {
            "llm_calls": None,
            "llm_failures": None,
            "retry_count": pending["retry_count"],
            "duplicates": int(duplicates),
        },
        "coverage": {
            "registry_companies": None,
            "companies_with_signals": pending["companies"],
            "unmapped_publications": pending["unmapped"],
            "publications_with_unresolved_mapping": pending["unresolved"],
        },
    }
