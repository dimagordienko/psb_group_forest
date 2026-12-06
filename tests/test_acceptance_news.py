import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from engine import acceptance_news
from engine.contracts import Publication
from engine.source_adapters import Collected, Page


class UnseenFeedTest(unittest.TestCase):
    def test_previously_sampled_urls_survive_disposable_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertFalse(acceptance_news.previous_sample_urls(root))
            (root / "prior").mkdir()
            (root / "prior" / "input.json").write_text(
                '[{"url":"https://example.org/1"}]', encoding="utf-8"
            )
            self.assertEqual(
                acceptance_news.previous_sample_urls(root), {"https://example.org/1"}
            )

    def test_selects_first_unique_complete_items_in_feed_order(self):
        def entry(n, **kwargs):
            return Collected(
                Publication(
                    source="feed", url=f"https://example.org/{n}", title=f"T{n}"
                ),
                **kwargs,
            )

        page = Page(
            [
                entry(0, retracted=True),
                entry(1),
                entry(1),
                entry(2, incomplete=True),
                entry(3),
                entry(4),
            ]
        )
        self.assertEqual(
            [p["title"] for p in acceptance_news.sample(page, 2)], ["T1", "T3"]
        )
        self.assertEqual(acceptance_news.sample(Page([]), 10), [])

    def test_failed_creation_never_reaches_drop(self):
        server = MagicMock()
        server.execute.side_effect = RuntimeError("no permission")
        with (
            self.assertRaises(RuntimeError),
            acceptance_news.temporary_database(server, "postgresql://db/live"),
        ):
            self.fail("unexpected database switch")
        server.execute.assert_called_once()

    def test_restore_environment_on_failed_check(self):
        server = MagicMock()
        with (
            patch.dict(os.environ, {"DATABASE_URL": "postgresql://db/live"}),
            patch.object(
                acceptance_news.psycopg,
                "connect",
                side_effect=ValueError("unavailable"),
            ),
        ):
            with (
                self.assertRaises(ValueError),
                acceptance_news.temporary_database(server, os.environ["DATABASE_URL"]),
            ):
                self.fail("wrong database")
            self.assertEqual(os.environ["DATABASE_URL"], "postgresql://db/live")
        self.assertEqual(server.execute.call_count, 2)
