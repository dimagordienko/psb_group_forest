import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from engine import collector
from engine.scheduler import connect


class CollectorNetworkTests(unittest.TestCase):
    def test_ria_article_text(self):
        html = '<h1>Заголовок</h1><div class="article__text"><strong>МОСКВА.</strong> Текст <a href="/">новости</a>.</div><div>Реклама</div>'
        self.assertEqual(collector.ria_text(html), 'МОСКВА. Текст новости .')

    @patch("engine.collector.time.sleep")
    @patch("engine.collector.urlopen")
    def test_transient_network_errors_are_retried(self, open_url, sleep):
        response = Mock()
        response.read.return_value = b"ok"
        response.headers.get_content_charset.return_value = "utf-8"
        open_url.side_effect = [URLError("offline"), nullcontext(response)]
        self.assertEqual(collector.download("https://example.org"), (b"ok", "utf-8"))
        self.assertEqual(open_url.call_count, 2)
        sleep.assert_called_once_with(1)

    @patch("engine.collector.time.sleep")
    @patch("engine.collector.urlopen")
    def test_permanent_http_error_is_not_retried(self, open_url, sleep):
        open_url.side_effect = HTTPError("https://example.org", 404, "missing", {}, None)
        with self.assertRaises(HTTPError):
            collector.download("https://example.org")
        sleep.assert_not_called()

    @patch("engine.collector.record_collection_page")
    @patch("engine.collector.begin_collection", return_value=None)
    @patch("engine.collector.collection_lock", return_value=nullcontext(True))
    @patch("engine.collector.download")
    def test_atom_pagination_commits_each_page(self, download, lock, begin, checkpoint):
        download.side_effect = [
            (b'<feed xmlns="http://www.w3.org/2005/Atom"><link rel="next" href="/two"/></feed>', "utf8"),
            (b'<feed xmlns="http://www.w3.org/2005/Atom"/>', "utf8"),
        ]
        db = Mock()
        db.transaction.side_effect = lambda: nullcontext()
        collector.feed(db, {"name": "test", "url": "https://example.org/one"})
        self.assertEqual([c.args[0] for c in download.call_args_list],
                         ["https://example.org/one", "https://example.org/two"])
        self.assertEqual([c.args[3] for c in checkpoint.call_args_list],
                         ["https://example.org/two", None])
        self.assertEqual(db.transaction.call_count, 2)

    def test_resume_after_failure_without_duplicate_publications(self):
        first = "https://example.org/one"
        second = "https://example.org/two"
        xml = (
            b'<feed xmlns="http://www.w3.org/2005/Atom"><link rel="next" href="/two"/>'
            b'<entry><title>First</title><link href="/article-1"/><content>Article</content></entry></feed>'
        )
        end = (
            b'<feed xmlns="http://www.w3.org/2005/Atom">'
            b'<entry><title>Second</title><link href="/article-2"/></entry></feed>'
        )
        cfg = {"name": "test", "url": first}
        with TemporaryDirectory() as directory, closing(connect(Path(directory))) as db:
            schema = db.execute("SELECT current_schema() AS schema").fetchone()["schema"]
            try:
                with patch("engine.collector.download", side_effect=[(xml, "utf8"), URLError("offline")]):
                    with self.assertRaises(URLError):
                        collector.feed(db, cfg)
                failed = db.execute("SELECT next_cursor, failures FROM collection_state").fetchone()
                self.assertEqual(failed, {"next_cursor": second, "failures": 1})
                with patch("engine.collector.download", return_value=(end, "utf8")) as download:
                    collector.feed(db, cfg)
                    download.assert_called_once_with(second)
                with patch("engine.collector.download", side_effect=[(xml, "utf8"), (end, "utf8")]):
                    collector.feed(db, cfg)
                self.assertEqual(db.execute("SELECT count(*) AS n FROM news").fetchone()["n"], 2)
                stats = db.execute("SELECT successes, inserted, unchanged FROM collection_state").fetchone()
                self.assertEqual(stats, {"successes": 2, "inserted": 2, "unchanged": 2})
            finally:
                db.execute(f"DROP SCHEMA {schema} CASCADE")


if __name__ == "__main__":
    unittest.main()
