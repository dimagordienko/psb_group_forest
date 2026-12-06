"""Time a real archived EIS contract from replay intake to an open client tab.

Opt-in acceptance test. Requires a local archive, registry, Chromium and
BROWSER_TEST_ADMIN_URL with CREATEDB. Never points a writer at the live database.
"""

import argparse
import base64
import hashlib
import json
import os
import shutil
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from engine import client_history, monitor, scheduler
from engine.contracts import Settings
from tests.browser_notices import browser, poll, serve, temporary_database


def verify(args, work):
    rows = json.loads(args.archive.read_text(encoding="utf-8-sig"))
    (item,) = (r for r in rows if r.get("case_ref") == args.case_ref)
    if not item["source"].startswith("archive-"):
        raise ValueError("Ожидается архивная запись ЕИС")
    config = Settings.model_validate(scheduler.read(args.settings)).model_dump()
    if config["feeds"]:
        raise ValueError("Для повтора используйте архивные настройки без живых лент")
    now = datetime.fromisoformat(args.as_of)
    if now.tzinfo is None:
        raise ValueError("--as-of должен содержать часовой пояс")
    root = work / "runtime"
    folder = root / "eis-month-latency"
    original = client_history.connection
    with (
        patch.object(client_history, "RUNTIME", root),
        patch.object(monitor, "ROOT", root),
        patch.object(
            client_history, "connection", lambda path=root, **kw: original(path, **kw)
        ),
        closing(scheduler.connect(root / "live")),
        closing(scheduler.connect(folder)) as db,
        serve(monitor.Handler) as address,
        browser(args.browser, work / "chrome") as page,
    ):
        page.call("Page.navigate", url=address + "/client?dataset=archive#events")
        poll(
            lambda: page.js(
                "typeof feedLoaded !== 'undefined' && feedLoaded && !feedError"
            ),
            "Клиентский архив не открылся",
        )
        assert page.js("signals.length") == 0
        # A browser-local clock covers the actual DOM change and its polling delay.
        page.js("""window.p1start=performance.now(); window.p1shown=null;
            new MutationObserver((_,observer)=>{
              if(document.querySelector('#rows [data-source]')){
                window.p1shown=performance.now(); observer.disconnect()
              }
            }).observe(document.querySelector('#rows'),{childList:true,subtree:true})""")
        errors = scheduler.cycle(db, folder, args.registry, config, [item], now=now)
        assert errors == 0, f"Ошибок цикла: {errors}"
        (row,) = db.execute("""SELECT n.received_at,e.first_decision_at,e.validated_at,
                              e.available_at,e.inn,e.status,e.map_status
                          FROM events e JOIN news n ON n.id=e.news_id""").fetchall()
        assert row["status"] == "validated" and row["inn"] and row["available_at"]
        poll(lambda: page.js("window.p1shown"), "Карточка не появилась", timeout=70)
        assert row["inn"] in page.js("document.querySelector('#rows').textContent")
        signals = page.js(
            "signals.map(r=>({inn:r.inn,product:r.product,origin:r.origin,url:r.url}))"
        )
        assert signals and all(
            r["url"] == item["url"] and r["origin"] == "Архив ЕИС" for r in signals
        )
        (args.out / "card.png").write_bytes(
            base64.b64decode(page.call("Page.captureScreenshot", format="png")["data"])
        )
        snapshot = scheduler.read(
            max((folder / "monitor").glob("*.json"), key=lambda p: p.stat().st_mtime_ns)
        )
        return {
            "case_ref": args.case_ref,
            "source": item["source"],
            "published": item["published"],
            "input_sha256": hashlib.sha256(
                json.dumps(item, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest(),
            "replay_as_of": now.isoformat(),
            "errors": errors,
            "stamps": {k: str(v) for k, v in row.items()},
            "receipt_to_first_decision_s": (
                row["first_decision_at"] - row["received_at"]
            ).total_seconds(),
            "receipt_to_history_s": (
                row["available_at"] - row["received_at"]
            ).total_seconds(),
            "replay_start_to_dom_s": page.js("(window.p1shown-window.p1start)/1000"),
            "stages_s": {
                s["name"]: round(s["end"] - s["start"], 3) for s in snapshot["steps"]
            },
            "cards": signals,
            "selected_known_positive": True,
            "live_eis": False,
        }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for arg in ("archive", "settings", "registry"):
        p.add_argument("--" + arg, required=True, type=Path)
    p.add_argument("--case-ref", default="eis:contract:3490510113026000050")
    p.add_argument("--as-of", default="2026-12-05T20:00:00+00:00")
    p.add_argument(
        "--browser", default=shutil.which("chromium") or shutil.which("google-chrome")
    )
    p.add_argument("--out", type=Path, default=Path("runtime/p1-positive-latency"))
    args = p.parse_args()
    if not args.browser or not os.getenv("BROWSER_TEST_ADMIN_URL"):
        p.error("Укажите --browser и BROWSER_TEST_ADMIN_URL для тестового PostgreSQL")
    args.out.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory(
            dir=args.out.resolve(), ignore_cleanup_errors=True
        ) as work,
        temporary_database(os.environ["BROWSER_TEST_ADMIN_URL"]),
    ):
        result = verify(args, Path(work))
    report = json.dumps(result, ensure_ascii=False, indent=2)
    (args.out / "result.json").write_text(report, encoding="utf-8")
    print(report)


if __name__ == "__main__":
    main()
