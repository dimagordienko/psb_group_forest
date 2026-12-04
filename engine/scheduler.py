import argparse
import json
import logging
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from . import collector, demo, filter, mapper, output, parser, rules, validator
from .contracts import Settings
from .database import DatabaseConfigurationError, database_url, schema_for, upgrade
from .local_postgres import prepare_local_database

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[1]
STAGES = ("collect", "filter", "parse", "map", "validate", "rules", "notify")


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def connect(folder, migrate=True):
    folder.mkdir(parents=True, exist_ok=True)
    schema = schema_for(folder)
    if migrate:
        upgrade(folder)
    db = psycopg.connect(
        database_url(), autocommit=True, row_factory=dict_row
    )
    with db.transaction():
        db.execute(f"SET search_path TO {schema}")

    logger.info("PostgreSQL schema %s", schema)
    return db


def cycle(db, folder, registry, cfg, items=(), stage="all", now=None):
    now = now or datetime.now(timezone.utc)
    policy = read(ROOT / "config/rules.yaml")
    errors = 0
    if stage in ("all", "collect"):
        with db.transaction():
            for item in items:
                collector.save(db, item)
        for feed in cfg["feeds"]:
            try:
                collector.feed(db, feed)
            except Exception:
                if db.closed:
                    raise
                logger.exception("Ошибка источника %s", feed.get("name"))
                errors += 1
    if stage in ("all", "filter"):
        with db.transaction():
            filter.run(db, policy)
    if stage in ("all", "parse"):
        errors += parser.run(db, policy)
    jobs = {
        "map": lambda: mapper.run(db, registry),
        "validate": lambda: validator.run(db, cfg, now),
        "rules": lambda: rules.run(db, policy),
    }
    with db.transaction():
        for name, job in jobs.items():
            if stage in ("all", name):
                job()
    if stage in ("all", "notify"):
        output.run(db, folder)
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
    interval = 600
    try:
        prepare_local_database()
        upgrade(folder)
    except DatabaseConfigurationError as exc:
        cli.exit(1, f"{exc}\n")
    while True:
        start = time.monotonic()
        try:
            cfg = Settings.model_validate(read(args.settings)).model_dump()
            interval = (
                args.interval if args.interval is not None else cfg["interval_seconds"]
            )
            if interval < 1:
                raise ValueError("Интервал должен быть положительным")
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
                errors = cycle(db, folder, registry, cfg, items, args.stage, now)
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
