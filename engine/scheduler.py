import argparse
import json
import logging
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from . import collector, demo, filter, mapper, output, parser, rules, validator

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[1]
STAGES = ("collect", "filter", "parse", "map", "validate", "rules", "notify")


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def connect(folder):
    folder.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(folder / "events.sqlite", timeout=15)
    db.row_factory = sqlite3.Row
    db.executescript((ROOT / "engine/schema.sql").read_text(encoding="utf-8"))
    return db


def cycle(db, folder, registry, cfg, items=(), stage="all", now=None):
    now = now or datetime.now(timezone.utc)
    policy = read(ROOT / "config/rules.yaml")
    errors = 0
    if stage in ("all", "collect"):
        with db:
            for item in items:
                collector.save(db, item)
        for feed in cfg["feeds"]:
            try:
                with db:
                    collector.feed(db, feed)
            except Exception:
                logger.exception("Ошибка ленты %s", feed.get("name"))
                errors += 1
    jobs = {
        "filter": lambda: filter.run(db, policy),
        "parse": lambda: parser.run(db, policy),
        "map": lambda: mapper.run(db, registry),
        "validate": lambda: validator.run(db, cfg, now),
        "rules": lambda: rules.run(db, policy),
    }
    with db:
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
            db.execute(f"SELECT {field},count(*) FROM {table} GROUP BY {field}")
        )
        logger.info("%s %s", table, counts)
    return errors


def main():
    cli = argparse.ArgumentParser(description="Мониторинг событий МСП")
    cli.add_argument("command", choices=["demo", "once", "watch"])
    cli.add_argument("--stage", choices=("all",) + STAGES, default="all")
    cli.add_argument("--input", type=Path, help="JSON-массив новостей")
    cli.add_argument(
        "--replay",
        type=Path,
        help="Повторить разбор новостей из другой SQLite в новой папке",
    )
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
    if args.replay and (
        args.command != "once"
        or not args.out
        or args.input
        or (folder / "events.sqlite").exists()
    ):
        cli.error("--replay требует once и --out без существующей базы, без --input")
    interval = 600
    while True:
        start = time.monotonic()
        try:
            cfg = read(args.settings)
            interval = (
                args.interval if args.interval is not None else cfg["interval_seconds"]
            )
            if interval < 1:
                raise ValueError("Интервал должен быть положительным")
            now = datetime.now(timezone.utc)
            items = read(args.input) if args.input else []
            if args.replay:
                cfg["feeds"] = []
                with closing(
                    sqlite3.connect(
                        args.replay.resolve().as_uri() + "?mode=ro", uri=True
                    )
                ) as src:
                    src.row_factory = sqlite3.Row
                    items = [
                        dict(row)
                        for row in src.execute(
                            "SELECT source,url,title,body,published,case_ref FROM news ORDER BY id"
                        )
                    ]
            elif sample:
                cfg.update(feeds=[], trusted_sources=["demo"])
                items = list(demo.items(now)) + items
            elif not cfg["feeds"] and not items and args.stage in ("all", "collect"):
                logger.warning(
                    "Нет источников. Укажите feeds или --input. Для примера запустите demo"
                )
            with closing(connect(folder)) as db:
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
