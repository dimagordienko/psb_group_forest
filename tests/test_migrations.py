import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import psycopg
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from pydantic import ValidationError

from engine.contracts import ModelResponse, Publication, Settings
from engine.database import (
    DatabaseConfigurationError,
    begin_collection,
    collection_lock,
    config,
    database_url,
    record_collection_failure,
    record_collection_page,
    save_publication,
    schema_for,
    upgrade,
)
from engine.models import metadata


class MigrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.schema = schema_for(self.folder)
        self.db = psycopg.connect(database_url(), autocommit=True)
        self.addCleanup(self.db.close)
        self.db.execute(f"CREATE SCHEMA {self.schema}")
        self.addCleanup(self.db.execute, f"DROP SCHEMA {self.schema} CASCADE")
        self.db.execute(f"SET search_path TO {self.schema}")

    def test_legacy_upgrade_and_rollback(self):
        self.db.execute(Path(__file__).with_name("legacy_schema.sql").read_text())
        self.db.execute(
            "INSERT INTO news(source,url,title,body,status) VALUES ('a','u','t','b','parsed')"
        )
        upgrade(self.folder)
        cfg = config(self.folder)
        command.check(cfg)
        command.downgrade(cfg, "0001")
        self.assertEqual(
            self.db.execute("SELECT version_num FROM alembic_version").fetchone(),
            ("0001",),
        )
        upgrade(self.folder)
        upgrade(self.folder)
        self.assertEqual(
            self.db.execute("SELECT status FROM news").fetchall(), [("parsed",)]
        )
        self.assertEqual(
            self.db.execute("SELECT version_num FROM alembic_version").fetchone(),
            ("0007",),
        )
        self.assertEqual(
            self.db.execute("SELECT url,title FROM publication_revisions").fetchall(),
            [("u", "t")],
        )

    def test_incompatible_schema_is_not_stamped(self):
        self.db.execute("CREATE TABLE unrelated(id integer)")
        with self.assertRaises(RuntimeError):
            upgrade(self.folder)
        self.assertIsNone(
            self.db.execute("SELECT to_regclass('alembic_version')").fetchone()[0]
        )

    def test_pipeline_runs_upgrade_preserves_client_history(self):
        cfg = config(self.folder)
        command.upgrade(cfg, "0005")
        self.db.execute(
            """INSERT INTO client_history(category,event_key,item_key,origin,active,notify,payload)
               VALUES ('event','event-key','item-key','archive',false,false,'{}')"""
        )
        upgrade(self.folder)
        self.assertEqual(self.db.execute("SELECT item_key FROM client_history").fetchall(), [("item-key",)])
        self.assertEqual(self.db.execute("SELECT count(*) FROM pipeline_runs").fetchone(), (0,))
        self.assertEqual(self.db.execute("SELECT count(*) FROM pipeline_errors").fetchone(), (0,))

    def test_autogeneration_detects_column(self):
        upgrade(self.folder)
        copy = sa.MetaData()
        for table in metadata.sorted_tables:
            table.to_metadata(copy)
        copy.tables["news"].append_column(sa.Column("example", sa.Text))
        url = sa.engine.make_url(database_url()).set(
            drivername="postgresql+psycopg"
        )
        with sa.create_engine(url, poolclass=sa.pool.NullPool).connect() as conn:
            conn.exec_driver_sql(f"SET LOCAL search_path TO {self.schema}")
            conn.dialect.default_schema_name = self.schema
            changes = compare_metadata(MigrationContext.configure(conn), copy)
        self.assertEqual([change[0] for change in changes], ["add_column"])

    def test_collector_preserves_aliases_and_removes_retracted_signals(self):
        upgrade(self.folder)
        original = {
            "source": "primary", "url": "https://example.org/1", "title": "Contract",
            "body": "Awarded 10", "case_ref": "contract-1",
        }
        syndicated = dict(
            original, source="secondary", url="https://example.com/2", body="awarded  10",
        )
        self.assertEqual(save_publication(self.db, original), "inserted")
        self.assertEqual(save_publication(self.db, syndicated), "duplicate")
        self.assertEqual(save_publication(self.db, syndicated), "unchanged")
        self.assertEqual(self.db.execute("SELECT count(*) FROM news").fetchone(), (1,))
        self.assertEqual(
            save_publication(self.db, dict(original, body="Snippet"), incomplete=True),
            "unchanged",
        )
        self.db.execute(
            "INSERT INTO events(news_id,event_type,quote) SELECT id,'contract',body FROM news"
        )
        self.db.execute(
            """
            INSERT INTO triggers(event_id,inn,company,event_type,kind,product)
            SELECT id,'1','Company',event_type,'sale','credit' FROM events
            """
        )
        self.assertEqual(save_publication(self.db, original, retracted=True), "retracted")
        self.assertEqual(save_publication(self.db, original, retracted=True), "unchanged")
        self.assertEqual(save_publication(self.db, original), "unchanged")
        self.assertEqual(save_publication(self.db, syndicated), "unchanged")
        self.assertEqual(
            self.db.execute("SELECT status,body FROM news").fetchall(),
            [("retracted", "Awarded 10")],
        )
        self.assertFalse(self.db.execute("SELECT id FROM events").fetchall())
        self.assertFalse(self.db.execute("SELECT id FROM triggers").fetchall())
        self.assertEqual(
            self.db.execute(
                "SELECT source,retracted FROM publication_revisions ORDER BY id"
            ).fetchall(),
            [("primary", False), ("secondary", False), ("primary", True)],
        )
        correction = dict(original, body="Awarded 12")
        self.assertEqual(save_publication(self.db, correction), "updated")
        self.assertEqual(
            self.db.execute("SELECT status,body FROM news").fetchall(),
            [("new", "Awarded 12")],
        )

    def test_collector_resumes_only_committed_pages(self):
        upgrade(self.folder)
        key = ("feed", "entrypoint")
        item = {"source": "feed", "url": "url", "title": "title"}
        with collection_lock(self.db, *key) as acquired:
            self.assertTrue(acquired)
            self.assertIsNone(begin_collection(self.db, *key))
            with self.db.transaction():
                record_collection_page(self.db, *key, "next", {})

        with collection_lock(self.db, *key) as acquired:
            self.assertTrue(acquired)
            self.assertEqual(begin_collection(self.db, *key), "next")
            with self.assertRaisesRegex(RuntimeError, "interrupted"), self.db.transaction():
                outcome = save_publication(self.db, item)
                record_collection_page(self.db, *key, None, {outcome: 1})
                raise RuntimeError("interrupted")
            self.assertFalse(self.db.execute("SELECT id FROM news").fetchall())
            record_collection_failure(self.db, *key, "temporary failure")

        with collection_lock(self.db, *key):
            self.assertEqual(begin_collection(self.db, *key), "next")
            with self.db.transaction():
                outcome = save_publication(self.db, item)
                record_collection_page(
                    self.db, *key, None, {outcome: 1, "warnings": 1}, success_cursor="watermark"
                )
        self.assertEqual(
            self.db.execute(
                """
                SELECT next_cursor,last_status,runs,successes,failures,
                       interruptions,pages,inserted,warnings
                FROM collection_state
                """
            ).fetchall(),
            [("watermark", "succeeded", 3, 1, 1, 1, 2, 1, 1)],
        )


class Contracts(unittest.TestCase):
    def test_database_configuration_uses_environment_then_local_file(self):
        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory) / "database.url"
            with patch("engine.database.LOCAL_DATABASE_URL", local):
                with patch.dict("os.environ", {"DATABASE_URL": ""}):
                    with self.assertRaises(DatabaseConfigurationError):
                        database_url()
                    local.write_text("postgresql://localhost/local_test\n", encoding="utf-8")
                    self.assertEqual(database_url(), "postgresql://localhost/local_test")
                example = "postgresql://USER:PASSWORD@localhost:5432/DBNAME"
                with patch.dict("os.environ", {"DATABASE_URL": example}):
                    self.assertEqual(database_url(), "postgresql://localhost/local_test")
                external = "postgresql://USER:dev_password@localhost:5432/external_test"
                with patch.dict("os.environ", {"DATABASE_URL": external}):
                    self.assertEqual(database_url(), external)

    def test_invalid_inputs(self):
        for model, data in [
            (Settings, {"feeds": [], "interval_seconds": 0}),
            (Publication, {"source": " ", "url": "x", "title": "x"}),
            (ModelResponse, {"events": [{"quote": 123}]}),
        ]:
            with self.subTest(model=model), self.assertRaises(ValidationError):
                model.model_validate(data)
