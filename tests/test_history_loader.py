import json
import tempfile
import unittest
from datetime import date, datetime, timezone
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
    def test_calendar_year_download_and_replay(self):
        with (
            patch("sys.argv", ["history_loader", "--year", "2024", "--replay"]),
            patch.object(history_loader, "datetime") as clock,
            patch.object(history_loader, "refresh", return_value=0) as download,
            patch.object(history_loader, "replay", return_value=0) as replay,
        ):
            clock.now.return_value = datetime(2026, 12, 5, tzinfo=timezone.utc)
            self.assertEqual(history_loader.main(), 0)
        start, end = date(2024, 1, 1), date(2024, 12, 31)
        self.assertEqual(download.call_args.args[:2], (start, end))
        replay.assert_called_once_with(
            start, end, Path("runtime/rbc-history/publications.json")
        )

    def test_rolling_year_uses_moscow_today(self):
        with (
            patch("sys.argv", ["history_loader", "--days", "365"]),
            patch.object(history_loader, "datetime") as clock,
            patch.object(history_loader, "refresh", return_value=0) as download,
        ):
            clock.now.return_value = datetime(2026, 12, 5, tzinfo=history_loader.MOSCOW)
            self.assertEqual(history_loader.main(), 0)
        self.assertEqual(
            download.call_args.args[:2], (date(2025, 12, 6), date(2026, 12, 5))
        )

    def test_checks_day_and_source_and_skips_paywall(self):
        entries = [
            dict(ENTRY, fronturl="https://rbc.ru.example/sample"),
            dict(ENTRY, is_paywall=True),
            dict(ENTRY, title="<p> </p>"),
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
