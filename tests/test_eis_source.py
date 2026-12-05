import json
import unittest
from datetime import datetime
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from engine.contracts import Feed
from engine.eis_source import MOSCOW, EisApiAdapter
from tests.test_eis_week import ROW


class EisSourceTests(unittest.TestCase):
    def test_resume_then_advance_after_last_page(self):
        request = Mock(
            side_effect=[
                (json.dumps([ROW] * 100).encode(), "utf8"),
                OSError("offline"),
                (b"[]", "utf8"),
            ]
        )
        config = Feed(
            name="eis-gosplan", adapter="eis_api", region="50", lookback_hours=168
        ).model_dump()
        with patch("engine.eis_source.os.environ.get", return_value=None):
            adapter = EisApiAdapter(config, request)
        with patch("engine.eis_source.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 5, 15, tzinfo=MOSCOW)
            first = adapter.page(adapter.start_cursor())
            self.assertEqual(len(first.items), 1)
            self.assertEqual(
                first.items[0].publication.case_ref, "test:eis:contract:123456789"
            )
            self.assertEqual(first.items[0].publication.source, "eis-gosplan-test")
            self.assertTrue(first.items[0].publication.url.endswith("#gosplan-test"))
            with self.assertRaises(OSError):
                adapter.page(first.next_cursor)
            clock.now.return_value = datetime(2026, 12, 5, 15, 5, tzinfo=MOSCOW)
            resumed = adapter.start_cursor(first.next_cursor)
            self.assertEqual(resumed, first.next_cursor)
            final = adapter.page(resumed)
            self.assertIsNone(final.next_cursor)
            query = parse_qs(urlsplit(request.call_args.args[0]).query)
            self.assertEqual(query["skip"], ["100"])
            self.assertEqual(query["region"], ["50"])
            start, end, offset = json.loads(adapter.start_cursor(final.success_cursor))
            self.assertEqual(
                (start, end, offset),
                ("2026-12-05 14:50:00+03:00", "2026-12-05 15:05:00+03:00", 0),
            )

    def test_production_keeps_canonical_identity(self):
        request = Mock(return_value=(json.dumps([ROW]).encode(), "utf8"))
        with patch.dict("os.environ", GOSPLAN_API_KEY="test"):
            adapter = EisApiAdapter({"name": "eis-gosplan", "region": "50"}, request)
        cursor = json.dumps(
            ["2026-11-29T00:00:00+03:00", "2026-12-05T15:00:00+03:00", 0]
        )
        item = adapter.page(cursor).items[0].publication
        self.assertEqual(item.source, "eis-gosplan")
        self.assertEqual(item.case_ref, "eis:contract:123456789")
        self.assertNotIn("#", item.url)
