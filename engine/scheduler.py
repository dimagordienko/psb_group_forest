import argparse
import json
import logging
import time
from contextlib import closing, contextmanager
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
    pipeline_stats,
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


@contextmanager
def report_run_failure(db, trace):
    try:
        yield
    except Exception as exc:
        steps = trace.data["steps"]
        stage = steps[-1]["name"] if steps else trace.data["stage"]
        trace.data.update(state="error", end=time.time())
        trace.save()
        if not db.closed:
            try:
                with db.transaction():
                    pipeline_stats.record_error(db, trace.run_id, stage, type(exc).__name__)
                    pipeline_stats.finish_run(
                        db, trace.run_id, steps, trace.error_count + 1, status="error"
                    )
            except psycopg.Error:
                logger.exception("Не удалось записать ошибку запуска")
        raise


def cycle(db, folder, registry, cfg, items=(), stage="all", now=None, *, handoff=None):
    """В watch передаём разбор рабочему потоку, чтобы долгая модель не задержала следующий сбор."""
    now = now or datetime.now(timezone.utc)
    policy = read(ROOT / "config/rules.yaml")
    trace = Trace(db, folder, cfg, registry, stage)
    trace.run_id = pipeline_stats.start_run(db, stage)
    trace.error_count = 0
    errors = 0
    with report_run_failure(db, trace):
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
                        trace.error_count = errors
                        pipeline_stats.record_error(
                            db, trace.run_id, "collect", "Ошибка сбора источника",
                            source=feed.get("name"),
                        )
        if handoff is not None:
            handoff(trace, policy, errors)
            return errors
        return finish(db, folder, registry, cfg, stage, now, trace, policy, errors)


def finish(db, folder, registry, cfg, stage, now, trace, policy, errors):
    if stage in ("all", "filter"):
        with trace.step("filter"), db.transaction():
            filter.run(db, policy)
    if stage in ("all", "parse"):
        with trace.step("parse"):
            failed = parser.run(
                db,
                policy,
                progress=trace.progress,
                limit=12 if cfg.get("_watch_interval") else None,
            )
            errors += failed
            if failed:
                trace.error_count = errors
                trace.data["issues"].append(
                    f"Ошибок разбора: {failed}. Причины и сроки повтора указаны в карточках."
                )
                pipeline_stats.record_error(
                    db, trace.run_id, "parse", f"Ошибок разбора: {failed}"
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
    pipeline_stats.finish_run(db, trace.run_id, trace.data["steps"], errors)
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
    return errors


def start_processing(folder, registry, cfg, trace, policy, errors):
    def work():
        try:
            with closing(connect(folder, migrate=False)) as db:
                trace.db = db
                with report_run_failure(db, trace):
                    finish(
                        db,
                        folder,
                        registry,
                        cfg,
                        "all",
                        datetime.now(timezone.utc),
                        trace,
                        policy,
                        errors,
                    )
        except Exception as exc:
            logger.exception("Ошибка фоновой обработки")
            trace.data.update(state="error", end=time.time())
            trace.data["issues"].append(type(exc).__name__)
            trace.save()

    worker = Thread(target=work, name="process-queue")
    worker.start()
    return worker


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
    worker = None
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
                if args.command == "watch" and args.stage == "all":
                    if worker is not None and worker.is_alive():
                        logger.info(
                            "Обработка продолжается. Собираем следующую порцию в БД."
                        )
                        errors = cycle(
                            db, folder, selected_registry, cfg, items, "collect", now
                        )
                    else:

                        def handoff(
                            trace,
                            policy,
                            failures,
                            registry=selected_registry,
                            settings=cfg,
                        ):
                            nonlocal worker
                            worker = start_processing(
                                folder, registry, settings, trace, policy, failures
                            )

                        errors = cycle(
                            db,
                            folder,
                            selected_registry,
                            cfg,
                            items,
                            "all",
                            now,
                            handoff=handoff,
                        )
                else:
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
