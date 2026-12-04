import json
import unittest
from http.client import IncompleteRead
from unittest.mock import Mock
from urllib.error import URLError

from engine.source_adapters import FeedAdapter, RegionalAdapter, RiaAdapter, VacanciesAdapter


class SourceAdaptersTests(unittest.TestCase):
    url = "https://example.org/source"

    def test_atom_uses_alternate_link_and_explicit_tombstone(self):
        download = Mock(return_value=(b"""
            <feed xmlns="http://www.w3.org/2005/Atom"
                  xmlns:at="http://purl.org/atompub/tombstones/1.0">
              <link rel="next" href="?page=2"/>
              <entry><title>Title</title><link rel="self" href="/atom/1"/>
                <link href="/news/1"/><updated>2026-12-04T12:00:00+03:00</updated>
                <content type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml">
                  <p>First</p><p>Second</p></div></content>
              </entry>
              <at:deleted-entry ref="urn:old" when="2026-12-04T12:00:00Z">
                <link href="/news/0"/>
              </at:deleted-entry>
            </feed>""", "utf-8"))
        page = FeedAdapter({"name": "atom", "url": self.url}, download).page(self.url)
        self.assertEqual(page.next_cursor, self.url + "?page=2")
        entry, deleted = page.items
        self.assertEqual(entry.publication.url, "https://example.org/news/1")
        self.assertEqual(entry.publication.body, "First Second")
        self.assertEqual(entry.publication.published, "2026-12-04T09:00:00+00:00")
        self.assertTrue(deleted.retracted)
        self.assertEqual(deleted.publication.url, "https://example.org/news/0")

    def test_ria_records_article_failure_separately(self):
        xml = b"""<rss><channel><item><title>Title</title>
                    <link>/news</link><description>Summary</description>
                  </item></channel></rss>"""
        cfg = {"name": "ria", "url": self.url, "full_text": True}
        for error in (URLError("offline"), IncompleteRead(b"", 20)):
            with self.subTest(error=error):
                download = Mock(side_effect=[(xml, "utf-8"), error])
                page = RiaAdapter(cfg, download).page(self.url)
                self.assertEqual(page.items[0].publication.body, "Summary")
                self.assertTrue(page.items[0].incomplete)
                self.assertEqual(page.warnings, 1)

    def test_regional_feed_prefers_publisher_summary(self):
        xml = b"""<rss><channel><item><title>Title</title>
                    <link>/news</link><description>Summary</description>
                    <full-text>Long article</full-text>
                  </item></channel></rss>"""
        download = Mock(return_value=(xml, "utf-8"))
        page = RegionalAdapter({"name": "e1", "url": self.url}, download).page(self.url)
        self.assertEqual(page.items[0].publication.body, "Summary")
        download.assert_called_once_with(self.url)

    def test_rss_namespace_and_json_next_page(self):
        download = Mock(side_effect=[
            (b"""<rss xmlns="urn:feed" xmlns:news="urn:news"><channel>
                   <link rel="next" href="/other"/>
                   <item><title>Title</title><link>/news</link>
                     <news:full-text>&lt;p&gt;Full text&lt;/p&gt;</news:full-text>
                   </item>
                  </channel></rss>""", "utf-8"),
            (b'{"items":[{"url":"/different","title":"JSON","content_text":"Text"}]}', "utf-8"),
        ])
        adapter = FeedAdapter({"name": "test", "url": self.url}, download)
        page = adapter.page(self.url)
        self.assertEqual(page.items[0].publication.body, "Full text")
        self.assertEqual(adapter.page(page.next_cursor).items[0].publication.body, "Text")

    def test_vacancies_page_index_and_empty_search_watermark(self):
        vacancy = {
            "id": "job-1",
            "vac_url": "https://trudvsem.ru/vacancy/card/123/job-1",
            "job-name": "Инженер",
            "company": {"name": "ООО Север", "inn": "1234567890", "email": "staff@example.org"},
            "creation-date": "2026-12-04",
            "work_places": 3,
        }
        results = [
            {"status": "200", "meta": {"limit": 1, "total": 2}, "results": {"vacancies": [{"vacancy": vacancy}]}},
            {"status": "200", "meta": {"limit": 1, "total": 0}, "results": {}},
        ]
        download = Mock(side_effect=[(json.dumps(document).encode(), "utf-8") for document in results])
        adapter = VacanciesAdapter({"name": "vacancies", "url": self.url + "?limit=1"}, download)
        cursor = adapter.start_cursor()
        page = adapter.page(cursor)
        self.assertEqual(adapter.start_cursor(page.next_cursor), page.next_cursor)
        query = adapter.query(page.next_cursor)
        self.assertEqual(query["offset"], "1")
        self.assertEqual(query["modifiedTo"], adapter.query(cursor)["modifiedTo"])
        item = page.items[0].publication
        self.assertEqual(item.case_ref, "vacancy-job-1")
        self.assertEqual(item.published, "2026-12-04T00:00:00+00:00")
        self.assertIn("Число рабочих мест: 3", item.body)
        self.assertNotIn("staff@example.org", item.body)
        terminal = adapter.page(page.next_cursor)
        self.assertFalse(terminal.items)
        self.assertIsNone(terminal.next_cursor)
        self.assertIn("modifiedFrom", adapter.query(terminal.success_cursor))
        self.assertNotIn("modifiedTo", adapter.query(terminal.success_cursor))


if __name__ == "__main__":
    unittest.main()
