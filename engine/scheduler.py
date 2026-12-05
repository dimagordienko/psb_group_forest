import argparse
import json
import logging
import os
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from threading import Thread

import psycopg
from psycopg.rows import dict_row

from . import (
    collector,
    demo,
    filter,
    mapper,
    output,
    parser,
    registry_update,
    rules,
    validator,
)
from .contracts import Settings
from .database import DatabaseConfigurationError, database_url, schema_for, upgrade
from .local_postgres import prepare_local_database
from .monitor import Trace

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[1]
STAGES = ("collect", "filter", "parse", "map", "validate", "rules", "notify")


def refresh_registry():
    try:
        registry_update.refresh(registry_update.ROOT)
    except Exception:
        logger.exception("FNS registry update failed; keeping the active snapshot")


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def connect(folder, migrate=True):
    folder.mkdir(parents=True, exist_ok=True)
    schema = schema_for(folder)
    if migrate:
        upgrade(folder)
    db = psycopg.connect(database_url(), autocommit=True, row_factory=dict_row)
    with db.transaction():
        db.execute(f"SET search_path TO {schema}")

    logger.info("PostgreSQL schema %s", schema)
    return db


def cycle(db, folder, registry, cfg, items=(), stage="all", now=None):
    now = now or datetime.now(timezone.utc)
    policy = read(ROOT / "config/rules.yaml")
    trace = Trace(db, folder, cfg, registry, stage)
    run_row = db.execute(
        """INSERT INTO pipeline_runs(stage,status,rules_version,model)
           VALUES(%s,'running',%s,%s) RETURNING id""",
        (stage, "rules.yaml", os.getenv("LLM_MODEL") or "local"),
    ).fetchone()
    run_id = run_row["id"]
    start_ms = time.time()
    errors = 0
    if stage in ("all", "collect"):
        with trace.step("collect"):
            with db.transaction():
                for item in items:
                    collector.save(db, item)
            for feed in cfg["feeds"]:
                try:
                    stats = collector.feed(db, feed)
                    if stats:
                        trace.data["feeds"].append(stats)
                except Exception:
                    if db.closed:
                        raise
                    logger.exception("Ошибка ленты %s", feed.get("name"))
                    trace.data["issues"].append(f"Ошибка источника {feed.get('name')}")
                    errors += 1
                    db.execute(
                        """INSERT INTO pipeline_errors(run_id,stage,source,error)
                           VALUES(%s,'collect',%s,%s)""",
                        (run_id, feed.get("name") or feed.get("url") or "source",
                         "Ошибка сбора источника"),
                    )
    if stage in ("all", "filter"):
        with trace.step("filter"), db.transaction():
            filter.run(db, policy)
    if stage in ("all", "parse"):
        with trace.step("parse"):
            failed = parser.run(db, policy, progress=trace.progress)
            errors += failed
            if failed:
                trace.data["issues"].append(
                    f"Ошибок разбора: {failed}. Причины и сроки повтора указаны в карточках."
                )
    jobs = {
        "map": lambda: mapper.run(db, registry),
        "validate": lambda: validator.run(db, cfg, now),
        "rules": lambda: rules.run(db, policy),
    }
    with db.transaction():
        for name, job in jobs.items():
            if stage in ("all", name):
                with trace.step(name):
                    job()
    if stage in ("all", "notify"):
        with trace.step("notify"):
            trace.sent = output.run(db, folder, now)
    trace.data.update(state="warning" if errors else "ok", end=time.time())
    trace.save()
    for table, field in [
        ("news", "status"),
        ("events", "status"),
        ("triggers", "active"),
    ]:
        counts = dict(
            r.values()
            for r in db.execute(
                f"SELECT {field},count(*) FROM {table} GROUP BY {field}"
            )
        )
        logger.info("%s %s", table, counts)
    counts_row = db.execute(
        """SELECT
             (SELECT count(*) FROM news) AS collected,
             (SELECT count(*) FROM news WHERE status IN ('accepted','parsed','parse_failed')) AS filtered,
             (SELECT count(*) FROM events) AS events,
             (SELECT count(*) FROM events WHERE inn IS NOT NULL) AS mapped,
             (SELECT count(*) FROM events WHERE status='validated') AS validated,
             (SELECT count(*) FROM triggers WHERE active=1) AS triggers,
             (SELECT count(*) FROM triggers WHERE active=1 AND kind='risk') AS risk_signals,
             (SELECT count(*) FROM triggers WHERE notified_at IS NOT NULL) AS notified"""
    ).fetchone()
    stage_stats = {
        step["name"]: round(max(0, step.get("end", time.time()) - step["start"]) * 1000)
        for step in trace.data["steps"]
    }
    db.execute(
        """UPDATE pipeline_runs SET status=%s,ended_at=CURRENT_TIMESTAMP,
           duration_ms=%s,processed=%s,errors=%s,collected=%s,filtered=%s,
           events=%s,mapped=%s,validated=%s,triggers=%s,risk_signals=%s,
           notified=%s,stage_stats=%s WHERE id=%s""",
        (
            "partial" if errors else "ok",
            int((time.time() - start_ms) * 1000),
            counts_row["collected"],
            errors,
            counts_row["collected"],
            counts_row["filtered"],
            counts_row["events"],
            counts_row["mapped"],
            counts_row["validated"],
            counts_row["triggers"],
            counts_row["risk_signals"],
            counts_row["notified"],
            json.dumps(stage_stats, ensure_ascii=False),
            run_id,
        ),
    )
    return errors


def main():
    cli = argparse.ArgumentParser(description="Мониторинг событий МСП")
    cli.add_argument("command", choices=["demo", "once", "watch"])
    cli.add_argument("--stage", choices=("all",) + STAGES, default="all")
    cli.add_argument("--input", type=Path, help="JSON-массив новостей")
    cli.add_argument("--registry", type=Path)
    cli.add_argument("--settings", type=Path, default=ROOT / "config/settings.json")
    cli.add_argument("--out", type=Path)
    cli.add_argument("--interval", type=int, help="Интервал в секундах")
    args = cli.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    sample = args.command == "demo"
    folder = args.out or ROOT / "runtime" / ("demo" if sample else "live")
    registry = args.registry or ROOT / "data" / (
        "demo.csv" if sample else "registry.csv"
    )
    interval = 300
    updater = None
    next_registry_check = float("-inf")
    try:
        prepare_local_database()
        upgrade(folder)
    except DatabaseConfigurationError as exc:
        cli.exit(1, f"{exc}\n")
    while True:
        start = time.monotonic()
        try:
            cfg = Settings.model_validate(read(args.settings)).model_dump()
            selected_registry = registry
            if not sample and args.registry is None:
                selected_registry = registry_update.active_registry(
                    registry_update.ROOT, registry
                )
                if (
                    args.command == "watch"
                    and args.stage in ("all", "map")
                    and cfg["registry_auto_update"]
                    and start >= next_registry_check
                    and (updater is None or not updater.is_alive())
                ):
                    updater = Thread(
                        target=refresh_registry, name="registry-update", daemon=True
                    )
                    updater.start()
                    next_registry_check = start + cfg["registry_check_seconds"]
            interval = (
                args.interval if args.interval is not None else cfg["interval_seconds"]
            )
            if interval < 1:
                raise ValueError("Интервал должен быть положительным")
            if args.command == "watch":
                cfg["_watch_interval"] = interval
            now = datetime.now(timezone.utc)
            items = read(args.input) if args.input else []
            if sample:
                cfg.update(feeds=[], trusted_sources=["demo"])
                items = list(demo.items(now)) + items
            elif not cfg["feeds"] and not items and args.stage in ("all", "collect"):
                logger.warning(
                    "Нет источников. Укажите feeds или --input. Для примера запустите demo"
                )
            with closing(connect(folder, migrate=False)) as db:
                errors = cycle(
                    db, folder, selected_registry, cfg, items, args.stage, now
                )
            if args.command != "watch":
                return int(bool(errors))
        except Exception:
            logger.exception("Цикл завершился ошибкой")
            if args.command != "watch":
                return 1
            interval = 60
        try:
            time.sleep(max(0, interval - (time.monotonic() - start)))
        except KeyboardInterrupt:
            return 0
