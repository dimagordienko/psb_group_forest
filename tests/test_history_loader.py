import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from engine import history_loader

DAY = date(2026, 12, 2)
ENTRY = {
    "fronturl": "https://perm.rbc.ru/sample",
    "title": "Новость",
    "body": "Текст",
    "publish_date": "2026-12-01T22:00:00UTC",
}


class HistoryLoaderTests(unittest.TestCase):
    def test_checks_day_and_source_and_skips_paywall(self):
        entries = [
            dict(ENTRY, fronturl="https://rbc.ru.example/sample"),
            dict(ENTRY, is_paywall=True),
            dict(ENTRY, publish_date="2026-11-20T14:00:00+03:00"),
            ENTRY,
        ]
        with patch.object(
            history_loader,
            "download",
            return_value=(json.dumps({"items": entries}).encode(), "utf8"),
        ):
            items = history_loader.search_day(DAY, ["контракт"], 3)
        self.assertEqual([item.url for item in items], [ENTRY["fronturl"]])

    def test_retry_uses_completed_days(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "publications.json"
            with (
                patch.object(
                    history_loader, "search_day", side_effect=[[], OSError, []]
                ) as search,
                self.assertLogs("engine.history_loader"),
            ):
                self.assertEqual(
                    history_loader.refresh(date(2026, 12, 1), DAY, ["q"], 1, output), 1
                )
                self.assertEqual(
                    history_loader.refresh(date(2026, 12, 1), DAY, ["q"], 1, output), 0
                )
            self.assertEqual(search.call_count, 3)
            self.assertEqual(json.loads(output.read_text(encoding="utf8")), [])
