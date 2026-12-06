"""The public listener has a smaller HTTP surface than the local monitor."""

import http.client
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from engine.public_site import Handler, PublicHandler


class PublicSiteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), PublicHandler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.thread.join()
        cls.httpd.server_close()

    def request(self, path, method="GET"):
        conn = http.client.HTTPConnection(*self.httpd.server_address, timeout=5)
        try:
            conn.request(method, path)
            response = conn.getresponse()
            return response.status, response.headers, response.read()
        finally:
            conn.close()

    def test_public_pages_and_assets(self):
        for path in ("/client", "/client/prospects", "/cabinet.css", "/client-notices.js",
                     "/outcome-charts.js", "/client-analytics.js"):
            with self.subTest(path=path):
                status, headers, body = self.request(path)
                self.assertEqual(status, 200)
                self.assertGreater(len(body), 0)
                self.assertNotIn(b'href="/admin"', body)
                self.assertEqual(headers["Content-Length"], str(len(body)))
                status, headers, head_body = self.request(path, "HEAD")
                self.assertEqual((status, headers["Content-Length"], head_body), (200, str(len(body)), b""))

    def test_root_cannot_reach_admin_by_query(self):
        for path in ("/", "/?view=preview", "/?run=foo"):
            status, headers, _ = self.request(path)
            self.assertEqual((status, headers.get("Location")), (302, "/client"))

    def test_no_admin_or_write_routes(self):
        for path in ("/admin", "/api/stats", "/api/news-preview", "/runs", "/run/file",
                     "/timing/file", "/early", "/%61dmin", "/api/client/unreviewed", "/.env"):
            self.assertEqual(self.request(path)[0], 404, path)
        for path in ("/api/news-preview", "/client"):
            status, headers, _ = self.request(path, "POST")
            self.assertEqual((status, headers["Allow"]), (405, "GET, HEAD"))

    def test_api_delegates_only_reviewed_paths(self):
        with patch.object(Handler, "do_GET", lambda h: h.send_json(200, h.path)):
            for api in ("triggers", "notifications", "prospects", "decision-time", "outcomes", "signal-links"):
                path = "/api/client/" + api + "?dataset=all"
                status, _, body = self.request(path)
                self.assertEqual(status, 200)
                self.assertIn(path.encode(), body)
            self.assertEqual(self.request("/api/client/unknown")[0], 404)
