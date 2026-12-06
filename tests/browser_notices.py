"""Opt-in acceptance test. Start with python -m tests.browser_notices --help.

Uses a temporary PostgreSQL database, Chrome profile and HTTP server. The local
Atom feed and registry contain synthetic companies.
Requires websocket-client in the test environment only.
"""

import argparse
import base64
import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from urllib.request import urlopen
from xml.etree import ElementTree as ET

import psycopg
from psycopg import sql
from sqlalchemy.engine import make_url

from engine import client_history, monitor, scheduler


@contextmanager
def temporary_database(url):
    name = "psb_browser_" + uuid.uuid4().hex
    with psycopg.connect(url, autocommit=True) as admin:
        dbname = sql.Identifier(name)
        admin.execute(sql.SQL("CREATE DATABASE {}").format(dbname))
        try:
            isolated = (
                make_url(url).set(database=name).render_as_string(hide_password=False)
            )
            with patch.dict(os.environ, DATABASE_URL=isolated, LLM_URL=""):
                yield
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(dbname))


@contextmanager
def serve(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            yield "http://127.0.0.1:" + str(server.server_port)
        finally:
            server.shutdown()
            worker.join()


def poll(read, message, timeout=22):
    stop = time.monotonic() + timeout
    while time.monotonic() < stop:
        value = read()
        if value:
            return value
        time.sleep(0.1)
    raise AssertionError(message)


class Page:
    def __init__(self, socket):
        self.socket = socket
        self.sequence = 0

    def call(self, method, **params):
        self.sequence += 1
        self.socket.send(
            json.dumps({"id": self.sequence, "method": method, "params": params})
        )
        while True:
            data = json.loads(self.socket.recv())
            if data.get("id") == self.sequence:
                if "error" in data:
                    raise RuntimeError(data["error"])
                return data.get("result", {})

    def js(self, expression):
        response = self.call(
            "Runtime.evaluate", expression=expression, returnByValue=True
        )
        if "exceptionDetails" in response:
            raise RuntimeError(response["exceptionDetails"])
        return response["result"].get("value")


@contextmanager
def browser(executable, profile):
    import websocket

    process = subprocess.Popen(
        [
            executable,
            "--headless=new",
            "--remote-debugging-port=0",
            "--remote-debugging-address=127.0.0.1",
            "--no-first-run",
            "--disable-background-networking",
            "--window-size=1440,1000",
            f"--user-data-dir={profile}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        portfile = profile / "DevToolsActivePort"
        poll(
            lambda: portfile.exists() and portfile.stat().st_size,
            "Chrome не запустился",
        )
        endpoint = "http://127.0.0.1:" + portfile.read_text().splitlines()[0]
        with urlopen(endpoint + "/json/list", timeout=5) as response:
            tab = next(tab for tab in json.load(response) if tab["type"] == "page")
        with closing(
            websocket.create_connection(
                tab["webSocketDebuggerUrl"], timeout=8, suppress_origin=True
            )
        ) as ws:
            page = Page(ws)
            try:
                yield page
            finally:
                ws.send(json.dumps({"id": 0, "method": "Browser.close"}))
    finally:
        try:
            process.wait(6)
        except subprocess.TimeoutExpired:
            process.terminate()
            process.wait(6)


def scenario(page, db, root, client, artifacts, now):
    events = []

    withdrawn = set()

    class Atom(BaseHTTPRequestHandler):
        def do_GET(self):
            feed = ET.Element("feed", xmlns="http://www.w3.org/2005/Atom")
            for i, title in enumerate(events):
                url = f"https://example.invalid/{i}"
                if i in withdrawn:
                    ET.SubElement(
                        feed,
                        "{http://purl.org/atompub/tombstones/1.0}deleted-entry",
                        ref=url,
                        when="2026-12-05T13:00:00Z",
                    )
                    continue
                item = ET.SubElement(feed, "entry")
                ET.SubElement(item, "link", href=url)
                ET.SubElement(item, "title").text = title
                ET.SubElement(item, "content").text = title
                ET.SubElement(item, "published").text = "2026-12-05T12:00:00Z"
            self.send_response(200)
            self.send_header("Content-Type", "application/atom+xml")
            self.end_headers()
            self.wfile.write(ET.tostring(feed, encoding="utf-8"))

    def wait(js):
        return poll(lambda: page.js(js), js)

    def audit_dom():
        return page.js("""(() => {
          window.toastCount=0;
          new MutationObserver(list=>{for(const r of list)for(const n of r.addedNodes)
            if(n.nodeName==='ARTICLE')window.toastCount++})
            .observe(document.querySelector('.notice-tray'),{childList:true});
          return true;
        })()""")

    key = "localStorage.getItem('psb.notifications.cursor')"
    toggle = "document.querySelector('#notify-enabled')"
    box = "document.querySelector('.notice-tray article')"
    with serve(Atom) as feed:
        cfg = scheduler.read(scheduler.ROOT / "config/settings.json")
        cfg.update(
            feeds=[{"name": "local-rss", "adapter": "rss", "url": feed + "/feed"}],
            trusted_sources=["local-rss"],
        )

        def cycle():
            return scheduler.cycle(
                db, root / "live", scheduler.ROOT / "data/demo.csv", cfg, now=now
            )

        page.call("Page.navigate", url=client + "/client#events")
        wait(key + "==='0'")
        audit_dom()
        events.append("ООО «Север» выиграло тендер на строительство за 120 млн рублей, требуется банковская гарантия исполнения контракта.")
        started = time.monotonic()
        assert cycle() == 0
        wait(f"{box} && {box}.getBoundingClientRect().height>0")
        elapsed = round(time.monotonic() - started, 2)
        first = page.js(box + ".innerText")
        assert "7700000016" in first and page.js("window.toastCount") == 1
        (artifacts / "notification.png").write_bytes(
            base64.b64decode(page.call("Page.captureScreenshot", format="png")["data"])
        )
        href = client + "/client?inn=7700000016#events"
        assert page.js(box + ".querySelector('a').href") == href
        page.js(box + ".querySelector('a').click()")
        wait("document.querySelector('#rows')?.textContent.includes('7700000016')")
        assert page.js("document.querySelector('#search').value") == "7700000016"
        page.js("document.querySelector('#rows button[data-source]').click()")
        wait(
            "document.querySelector('#signal-dialog[open]')?.innerText.includes('Банковская гарантия')"
        )
        (artifacts / "event.png").write_bytes(
            base64.b64decode(page.call("Page.captureScreenshot", format="png")["data"])
        )
        page.js("document.querySelector('#signal-dialog').close()")
        audit_dom()
        assert cycle() == 0
        time.sleep(11)  # a full real polling interval with the duplicate present
        assert page.js("window.toastCount") == 0
        assert len(client_history.notices(db, 0)["items"]) == 1
        page.js(toggle + ".click()")
        page.call("Page.reload")
        wait(f"{toggle} && !{toggle}.checked && document.readyState==='complete'")
        audit_dom()
        events.append("ООО «Липа» открыло новый магазин.")
        assert cycle() == 0
        time.sleep(11)
        assert page.js("window.toastCount") == 0
        notices = client_history.notices(db, 0)["items"]
        assert len(notices) == 2
        page.js(toggle + ".click()")
        wait(key + "==='" + str(notices[-1]["id"]) + "'")
        assert page.js("window.toastCount") == 0
        events.append("Суд взыскал с ООО «Север» 500 тыс. рублей.")
        assert cycle() == 0
        wait("window.toastCount===1")
        assert "взыскал" in page.js(box + ".innerText")
        # A publisher can withdraw an item even if the historical decision remains useful.
        withdrawn.add(0)
        assert cycle() == 0
        url = "https://example.invalid/0"
        assert (
            db.execute("select status from news where url=%s", (url,)).fetchone()[
                "status"
            ]
            == "retracted"
        )

        def client_feed(dataset):
            with urlopen(
                client + "/api/client/triggers?dataset=" + dataset, timeout=5
            ) as response:
                return [r for r in json.load(response) if r["url"] == url]

        assert not client_feed("live")
        past = client_feed("all")
        assert len(past) == 2 and all(r["origin"] == client_history.PAST for r in past)
        # A browser that last polled before the first event must not receive the
        # withdrawn tender as new. Its cursor can still advance past the old id.
        with urlopen(
            client + "/api/client/notifications?after=0", timeout=5
        ) as response:
            delayed = json.load(response)
        assert len(delayed["items"]) == 2 and all(
            "выиграло" not in r["quote"] for r in delayed["items"]
        )
        assert delayed["cursor"] == client_history.notices(db, None)["cursor"]
        result = {
            "input": "synthetic loopback Atom",
            "publication_count": len(events),
            "browser": page.call("Browser.getVersion")["product"],
            "first_visible_seconds": elapsed,
            "first_popup": first,
            "opened_event_inn": "7700000016",
            "duplicate_popups": 0,
            "disabled_popups": 0,
            "backlog_popups": 0,
            "after_reenable_popups": 1,
            "server_events": len(client_history.notices(db, 0)["items"]),
            "withdrawn_live_products": 0,
            "withdrawn_historical_products": len(past),
            "withdrawn_late_popups_available": 0,
        }
        assert result["server_events"] == 3
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--browser", default=shutil.which("chromium") or shutil.which("google-chrome")
    )
    parser.add_argument("--out", type=Path, default=Path("runtime/browser-acceptance"))
    args = parser.parse_args()
    if not args.browser or not os.getenv("BROWSER_TEST_ADMIN_URL"):
        parser.error(
            "Provide --browser and BROWSER_TEST_ADMIN_URL for a test PostgreSQL server with CREATEDB"
        )
    args.out.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory() as work,
        temporary_database(os.environ["BROWSER_TEST_ADMIN_URL"]),
    ):
        root = Path(work) / "runtime"
        with (
            patch.object(client_history, "RUNTIME", root),
            patch.object(monitor, "ROOT", root),
            closing(scheduler.connect(root / "live")) as db,
            serve(monitor.Handler) as client,
            browser(args.browser, Path(work) / "chrome") as page,
        ):
            result = scenario(
                page,
                db,
                root,
                client,
                args.out,
                datetime(2026, 12, 5, 13, tzinfo=timezone.utc),
            )
    (args.out / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
