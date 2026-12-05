import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine import client_history as history
from engine import scheduler
from engine.database import schema_for


class DurableHistory(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = scheduler.connect(self.root / "live")
        self.addCleanup(self.db.close)
        self.addCleanup(
            self.db.execute,
            "DROP SCHEMA " + schema_for(self.root / "live") + " CASCADE",
        )
        self.row = {
            "origin": history.LIVE,
            "event_key": "key",
            "kind": "sale",
            "product": "A",
            "company": "Север",
            "inn": "123",
            "source": "news",
            "quote": "Заказ",
        }

    def test_publish_to_shared_schema_and_read_from_another_connection(self):
        # Shadow only this session's stream, leaving the actual view intact.
        self.db.execute("""CREATE TEMP VIEW stream AS SELECT 1 AS id,'123' AS inn,
            'Север' AS company,'77' AS region,'contract' AS event_type,
            'sale' AS kind,'Гарантия' AS product,'Проверить' AS rationale,
            'Заказ' AS quote,'news' AS source,'2026-12-05' AS published,
            'https://example.org/1' AS url""")
        with patch.object(history, "RUNTIME", self.root):
            history.publish(self.db, self.root / "live", [])
            history.publish(self.db, self.root / "live", [])
        with history.connection(self.root) as reader:
            (row,) = history.feed(reader, "live")
            (notice,) = history.notices(reader, 0)["items"]
            self.assertEqual(row["event_key"], notice["event_key"])
            self.assertEqual(notice["company"], "Север")
            self.assertEqual(
                reader.execute("SHOW transaction_read_only").fetchone()[
                    "transaction_read_only"
                ],
                "on",
            )

    def test_one_alert_per_new_event_and_retention(self):
        save = lambda rows: history.save(self.db, rows, refresh=True, alerts=True)
        save([self.row, dict(self.row, product="B")])
        initial = history.notices(self.db, None)
        self.assertEqual(initial["items"], [])
        self.assertEqual(len(history.notices(self.db, 0)["items"]), 1)
        save([])
        self.assertEqual(history.feed(self.db, "live"), [])
        self.assertEqual(len(history.feed(self.db, "archive")), 2)
        save([self.row, dict(self.row, product="C")])
        self.assertEqual(history.notices(self.db, initial["cursor"])["items"], [])
        save([dict(self.row, event_key="new")])
        self.assertEqual(
            [
                r["event_key"]
                for r in history.notices(self.db, initial["cursor"])["items"]
            ],
            ["new"],
        )
        self.assertEqual(len(history.feed(self.db, "all")), 4)

    def test_import_survives_missing_files_and_stays_silent(self):
        row = dict(
            self.row,
            event_type="contract",
            region="77",
            rationale="",
            published="2026-12-05",
            url="https://example.org/item",
        )
        log = self.root / "live/notifications.jsonl"
        log.write_text(json.dumps(row) + "\n", encoding="utf8")
        report = self.root / "demand-history.json"
        card = {
            "inn": "123",
            "region": "77",
            "status": "hypothesis",
            "proof": {"sector": "ИТ"},
        }
        report.write_text(
            json.dumps({"regional": {"as_of": "2026-12-05", "opportunities": [card]}}),
            encoding="utf8",
        )
        history.backfill(self.root)
        history.backfill(self.root)
        log.unlink()
        report.unlink()
        self.assertEqual(len(history.feed(self.db, "all")), 1)
        self.assertEqual(
            len(history.candidates(self.db)["regional"]["opportunities"]), 1
        )
        self.assertEqual(history.notices(self.db, 0)["items"], [])
        self.assertEqual(
            self.db.execute("SELECT count(*) AS n FROM client_history").fetchone()["n"],
            2,
        )
