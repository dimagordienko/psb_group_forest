"""Replay a predeclared RSS sample in a disposable database on the same server."""

import argparse
import hashlib
import json
import os
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit

import psycopg
from psycopg import sql

from . import collector, registry_update
from .contracts import Settings
from .database import ROOT, database_url
from .provider import configure
from .scheduler import connect, cycle, read


def sample(page, limit):
    """Keep the original order; never filter by company, keyword or outcome."""
    seen = set()
    result = []
    for msg in page.items:
        p = msg.publication
        if msg.retracted or msg.incomplete or p.url in seen:
            continue
        seen.add(p.url)
        result.append(p.model_dump())
        if len(result) == limit:
            break
    return result


def known_urls(db, urls):
    rows = db.execute(
        """SELECT table_schema,table_name FROM information_schema.tables
           WHERE starts_with(table_schema,'msp_') AND table_name IN
           ('news','publication_origins','publication_revisions')"""
    )
    known = set()
    for schema, table in rows.fetchall():
        query = sql.SQL("SELECT DISTINCT url FROM {} WHERE url=ANY(%s)").format(
            sql.Identifier(schema, table)
        )
        known.update(r[0] for r in db.execute(query, (urls,)))
    return known


def previous_sample_urls(root):
    """Disposable DBs disappear, so include saved input from earlier checks."""
    return {row["url"] for path in root.glob("*/input.json") for row in read(path)}


@contextmanager
def temporary_database(server, original_url):
    # CREATE must succeed before DROP can run. Never accept a cleanup name from CLI.
    name = "p0_news_" + uuid.uuid4().hex
    identifier = sql.Identifier(name)
    parsed = urlsplit(original_url)
    target = urlunsplit(parsed._replace(path="/" + name))
    server.execute(sql.SQL("CREATE DATABASE {}").format(identifier))
    previous = os.environ.get("DATABASE_URL")
    try:
        os.environ["DATABASE_URL"] = target
        with psycopg.connect(target) as check:
            if check.execute("SELECT current_database()").fetchone()[0] != name:
                raise ValueError("Unexpected database")
        yield
    finally:
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous
        server.execute(sql.SQL("DROP DATABASE {}").format(identifier))


def run(url, limit, destination):
    cfg = Settings.model_validate(read(ROOT / "config/settings.json")).model_dump()
    cfg["feeds"] = []
    registry = registry_update.active_registry(
        registry_update.ROOT, ROOT / "data/registry.csv"
    )
    original = database_url()
    fetched = datetime.now(timezone.utc)
    _, adapter = collector.adapter_for(
        {"name": "p0-news", "adapter": "rss", "url": url}
    )
    page = adapter.page(adapter.start_cursor())
    items = sample(page, limit)
    if not items:
        raise ValueError("Нет полных записей в полученной странице")
    previous = previous_sample_urls(destination.parent)
    destination.mkdir(parents=True, exist_ok=False)
    raw = json.dumps(items, ensure_ascii=False, indent=2).encode()
    (destination / "input.json").write_bytes(raw)
    with psycopg.connect(original, autocommit=True) as server:
        known = previous | known_urls(server, [p["url"] for p in items])
        with temporary_database(server, original), closing(connect(destination)) as db:
            failures = cycle(db, destination, registry, cfg, items)
            rows = db.execute(
                """SELECT n.id,n.url,n.title,n.published,n.status,n.keywords,
                    n.parse_error,e.subject,e.event_type,e.quote,e.inn,e.map_status,
                    e.status AS validation,e.reason,
                    ARRAY(SELECT product FROM triggers WHERE event_id=e.id AND active=1) AS products
                   FROM news n LEFT JOIN events e ON e.news_id=n.id ORDER BY n.id,e.id"""
            ).fetchall()
    report = {
        "feed": url,
        "request_started_at": fetched.isoformat(),
        "input_sha256": hashlib.sha256(raw).hexdigest(),
        "items_on_page": len(page.items),
        "requested": limit,
        "selected": len(items),
        "first_seen_urls": sum(p["url"] not in known for p in items),
        "parser": "configured_llm" if os.environ.get("LLM_URL") else "local",
        "failures": failures,
        "outcomes": [
            dict(row, previously_seen_url=row["url"] in known) for row in rows
        ],
    }
    (destination / "result.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    print(
        f"{destination}/result.json; {len(items)} publications, {report['first_seen_urls']} previously unseen URLs, {failures} errors"
    )
    return int(bool(failures))


def main():
    cli = argparse.ArgumentParser(
        description="Первая страница RSS через штатные правила в одноразовой БД"
    )
    cli.add_argument("--url", required=True, help="Адрес открытой RSS-ленты")
    cli.add_argument(
        "--limit", type=int, default=10, choices=range(1, 51), metavar="1..50"
    )
    options = cli.parse_args()
    configure()
    folder = (
        ROOT
        / "runtime"
        / "p0-news"
        / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    )
    return run(options.url, options.limit, folder)


if __name__ == "__main__":
    raise SystemExit(main())
