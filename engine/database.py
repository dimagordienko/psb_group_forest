import hashlib
import os
from contextlib import contextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from psycopg.rows import dict_row

from .contracts import Publication
from .models import content_fingerprint

ROOT = Path(__file__).resolve().parents[1]
LOCAL_DATABASE_URL = ROOT / "runtime" / "database.url"
EXAMPLE_DATABASE_URL = "postgresql://USER:PASSWORD@localhost:5432/DBNAME"
PAGE_COUNTERS = (
    "inserted", "updated", "retracted", "duplicate", "unchanged", "skipped", "warnings"
)


class DatabaseConfigurationError(RuntimeError):
    pass


def external_database_url():
    url = os.environ.get("DATABASE_URL", "").strip()
    return "" if url == EXAMPLE_DATABASE_URL else url


def database_url():
    if url := external_database_url():
        return url
    try:
        if url := LOCAL_DATABASE_URL.read_text(encoding="utf-8-sig").strip():
            return url
    except FileNotFoundError:
        pass
    raise DatabaseConfigurationError(
        "Задайте DATABASE_URL для PostgreSQL или разместите переносимый PostgreSQL "
        "в runtime/postgresql/pgsql."
    )


def schema_for(folder):
    return (
        "msp_" + hashlib.sha256(str(folder.resolve()).lower().encode()).hexdigest()[:20]
    )


def config(folder):
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["folder"] = folder
    return cfg


def upgrade(folder):
    command.upgrade(config(folder), "head")


@contextmanager
def collection_lock(db, source, entrypoint):
    """Reserve this source on an autocommit connection while downloading pages."""
    with db.cursor(row_factory=dict_row) as cur:
        key = cur.execute(
            """
            SELECT hashtextextended(
                jsonb_build_array(current_schema(), %s::text, %s::text)::text, 0
            ) AS key
            """,
            (source, entrypoint),
        ).fetchone()["key"]
        locked = cur.execute(
            "SELECT pg_try_advisory_lock(%s) AS locked", (key,)
        ).fetchone()["locked"]
    try:
        yield locked
    finally:
        if locked and not db.closed:
            db.execute("SELECT pg_advisory_unlock(%s)", (key,))


def begin_collection(db, source, entrypoint):
    with db.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            """
            INSERT INTO collection_state (source, entrypoint, runs, last_status)
            VALUES (%s, %s, 1, 'running')
            ON CONFLICT (source, entrypoint) DO UPDATE SET
                runs = collection_state.runs + 1,
                interruptions = collection_state.interruptions +
                    (collection_state.last_status = 'running')::integer,
                last_started_at = CURRENT_TIMESTAMP,
                last_status = 'running',
                last_error = NULL
            RETURNING next_cursor
            """,
            (source, entrypoint),
        ).fetchone()
    return row["next_cursor"]


def record_collection_page(
    db, source, entrypoint, next_cursor, counts, *, deferred=False, success_cursor=None
):
    """Commit progress in the same transaction as the page's publications."""
    complete = next_cursor is None
    increments = ", ".join(f"{key} = {key} + %({key})s" for key in PAGE_COUNTERS)
    params = {key: counts.get(key, 0) for key in PAGE_COUNTERS}
    db.execute(
        f"""
        UPDATE collection_state SET
            pages = pages + 1,
            {increments},
            next_cursor = %(cursor)s,
            successes = successes + %(success)s,
            last_success_at = CASE WHEN %(success)s = 1 THEN CURRENT_TIMESTAMP
                                   ELSE last_success_at END,
            last_status = %(status)s
        WHERE source = %(source)s AND entrypoint = %(entrypoint)s
        """,
        dict(
            params,
            source=source,
            entrypoint=entrypoint,
            cursor=success_cursor if complete else next_cursor,
            success=int(complete),
            status="succeeded" if complete else ("deferred" if deferred else "running"),
        ),
    )


def record_collection_failure(db, source, entrypoint, error):
    db.execute(
        """
        UPDATE collection_state SET failures = failures + 1, last_status = 'failed',
            last_error = %s
        WHERE source = %s AND entrypoint = %s
        """,
        (error[:500], source, entrypoint),
    )


def save_publication(db, publication, *, retracted=False, incomplete=False):
    """Сериализуем запись одной новости, чтобы повторная доставка не создала второй факт."""
    item = Publication.model_validate(publication).model_dump()
    with db.transaction(), db.cursor(row_factory=dict_row) as cur:
        # Every writer takes this lock before reading candidate rows. A page holds it
        # through commit so two feeds cannot both insert the same article.
        cur.execute(
            """
            SELECT pg_advisory_xact_lock(
                hashtextextended(current_schema() || ':collector:publications', 0)
            )
            """
        )
        prior = cur.execute(
            """
            SELECT r.*, n.url AS canonical_url
            FROM publication_origins o
            JOIN publication_revisions r ON r.id = o.revision_id
            JOIN news n ON n.id = r.news_id
            WHERE o.url = %s
            FOR UPDATE OF n
            """,
            (item["url"],),
        ).fetchone()
        if prior:
            if prior["source"] != item["source"]:
                return "duplicate"
            if incomplete and not retracted:
                return "unchanged"
            if incomplete:
                item.update({
                    key: prior[key] for key in ("title", "body", "published", "case_ref")
                })
            if prior["retracted"] == retracted and all(
                value == prior[key] for key, value in item.items()
            ):
                return "unchanged"
            if prior["retracted"] and not retracted and _seen_before_withdrawal(cur, item):
                return "unchanged"
            if prior["canonical_url"] == item["url"]:
                _update_news(cur, item, prior, retracted)
                news_id, outcome = prior["news_id"], "retracted" if retracted else "updated"
            elif retracted:
                news_id, outcome = prior["news_id"], "retracted"
            else:
                news_id, outcome = _place_news(cur, item, retracted)
                if outcome == "inserted":
                    outcome = "updated"
        else:
            news_id, outcome = _place_news(cur, item, retracted)
        _record_revision(cur, item, news_id, retracted)
        return outcome


def _seen_before_withdrawal(cur, item):
    return cur.execute(
        """
        SELECT 1 FROM publication_revisions
        WHERE url = %(url)s AND NOT retracted
            AND title = %(title)s AND body = %(body)s
        LIMIT 1
        """,
        item,
    ).fetchone() is not None


def _place_news(cur, item, retracted):
    if not retracted:
        duplicate = cur.execute(
            f"""
            SELECT id FROM news
            WHERE content_fingerprint = (
                SELECT {content_fingerprint}
                FROM (VALUES (%(title)s::text, %(body)s::text)) AS incoming(title, body)
            )
            AND source <> %(source)s
            AND (COALESCE(case_ref, '') = '' OR %(case_ref)s = '' OR case_ref = %(case_ref)s)
            AND (
                btrim(%(body)s) <> '' OR case_ref = NULLIF(%(case_ref)s, '')
                OR published IS NOT DISTINCT FROM %(published)s
            )
            ORDER BY (status = 'retracted') NULLS LAST, id LIMIT 1
            """,
            item,
        ).fetchone()
        if duplicate:
            return duplicate["id"], "duplicate"
    row = cur.execute(
        """
        INSERT INTO news (source, url, title, body, published, case_ref, status)
        VALUES (%(source)s, %(url)s, %(title)s, %(body)s, %(published)s, %(case_ref)s, %(status)s)
        RETURNING id
        """,
        dict(item, status="retracted" if retracted else "new"),
    ).fetchone()
    return row["id"], "retracted" if retracted else "inserted"


def _update_news(cur, item, prior, retracted):
    news_id = prior["news_id"]
    reset = any(item[key] != prior[key] for key in ("title", "body"))
    reset = reset or retracted != prior["retracted"]
    if reset:
        cur.execute(
            "DELETE FROM triggers WHERE event_id IN (SELECT id FROM events WHERE news_id = %s)",
            (news_id,),
        )
        cur.execute("DELETE FROM events WHERE news_id = %s", (news_id,))
    cur.execute(
        """
        UPDATE news SET title = %(title)s, body = %(body)s, published = %(published)s,
            case_ref = %(case_ref)s,
            status = CASE WHEN %(reset)s THEN %(status)s ELSE status END,
            keywords = CASE WHEN %(reset)s THEN NULL ELSE keywords END,
            parse_attempts = CASE WHEN %(reset)s THEN 0 ELSE parse_attempts END,
            parse_after = CASE WHEN %(reset)s THEN NULL ELSE parse_after END,
            parse_error = CASE WHEN %(reset)s THEN NULL ELSE parse_error END
        WHERE id = %(news_id)s
        """,
        dict(item, news_id=news_id, reset=reset, status="retracted" if retracted else "new"),
    )


def _record_revision(cur, item, news_id, retracted):
    cur.execute(
        """
        WITH revision AS (
            INSERT INTO publication_revisions
                (news_id, source, url, title, body, published, case_ref, retracted)
            VALUES (
                %(news_id)s, %(source)s, %(url)s, %(title)s, %(body)s,
                %(published)s, %(case_ref)s, %(retracted)s
            )
            RETURNING url, id
        )
        INSERT INTO publication_origins (url, revision_id)
        SELECT url, id FROM revision
        ON CONFLICT (url) DO UPDATE SET revision_id = EXCLUDED.revision_id
        """,
        dict(item, news_id=news_id, retracted=retracted),
    )
