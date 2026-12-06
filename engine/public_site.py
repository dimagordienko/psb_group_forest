"""Read-only public entry point for the client cabinet.

Administrative routes stay on the separate monitor listener. Each new client
endpoint must be deliberately added here before it becomes public.
"""

import os
import re
from http.server import ThreadingHTTPServer
from pathlib import Path

from .monitor import Handler


PAGES = {"/client": "client.html", "/client/prospects": "prospects.html"}
RESOURCES = frozenset({
    "/cabinet.css", "/outcome-charts.js", "/client-analytics.js", "/client-notices.js",
    "/api/client/triggers", "/api/client/notifications", "/api/client/prospects",
    "/api/client/decision-time", "/api/client/outcomes", "/api/client/signal-links",
})


class _DiscardBody:
    def write(self, body):
        return len(body)


class PublicHandler(Handler):
    timeout = 15

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'; object-src 'none'; base-uri 'none'")
        super().end_headers()
        if getattr(self, "_headers_only", False):
            # Preserve Content-Length and status from the shared GET handler.
            self._response_stream = self.wfile
            self.wfile = _DiscardBody()

    def do_HEAD(self):
        self._headers_only = True
        try:
            self.do_GET()
        finally:
            self._headers_only = False
            if hasattr(self, "_response_stream"):
                self.wfile = self._response_stream

    def do_GET(self):
        path = self.path.partition("?")[0]
        if path == "/":
            # Never pass root query parameters to the monitor's admin router.
            self.send_response(302)
            self.send_header("Location", "/client")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path in PAGES:
            html = Path(__file__).with_name(PAGES[path]).read_bytes()
            body = re.sub(rb'<a href="/admin">[^<]*</a>', b"", html)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif path in RESOURCES:
            super().do_GET()
        else:
            self.send_error(404)

    def do_POST(self):
        self.send_response(405)
        self.send_header("Allow", "GET, HEAD")
        self.send_header("Content-Length", "0")
        self.end_headers()


if __name__ == "__main__":
    ThreadingHTTPServer((os.getenv("PUBLIC_BIND", "0.0.0.0"), 8080), PublicHandler).serve_forever()
