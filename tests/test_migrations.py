import os
import tempfile
import unittest
from pathlib import Path

import psycopg
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from pydantic import ValidationError

from engine.contracts import ModelResponse, Publication, Settings
from engine.database import config, schema_for, upgrade
from engine.models import metadata


class MigrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.schema = schema_for(self.folder)
        self.db = psycopg.connect(os.environ["DATABASE_URL"], autocommit=True)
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
        command.downgrade(cfg, "-1")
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
            ("0002",),
        )

    def test_incompatible_schema_is_not_stamped(self):
        self.db.execute("CREATE TABLE unrelated(id integer)")
        with self.assertRaises(RuntimeError):
            upgrade(self.folder)
        self.assertIsNone(
            self.db.execute("SELECT to_regclass('alembic_version')").fetchone()[0]
        )

    def test_autogeneration_detects_column(self):
        upgrade(self.folder)
        copy = sa.MetaData()
        for table in metadata.sorted_tables:
            table.to_metadata(copy)
        copy.tables["news"].append_column(sa.Column("example", sa.Text))
        url = sa.engine.make_url(os.environ["DATABASE_URL"]).set(
            drivername="postgresql+psycopg"
        )
        with sa.create_engine(url, poolclass=sa.pool.NullPool).connect() as conn:
            conn.exec_driver_sql(f"SET LOCAL search_path TO {self.schema}")
            conn.dialect.default_schema_name = self.schema
            changes = compare_metadata(MigrationContext.configure(conn), copy)
        self.assertEqual([change[0] for change in changes], ["add_column"])


class Contracts(unittest.TestCase):
    def test_invalid_inputs(self):
        for model, data in [
            (Settings, {"feeds": [], "interval_seconds": 0}),
            (Publication, {"source": " ", "url": "x", "title": "x"}),
            (ModelResponse, {"events": [{"quote": 123}]}),
        ]:
            with self.subTest(model=model), self.assertRaises(ValidationError):
                model.model_validate(data)
