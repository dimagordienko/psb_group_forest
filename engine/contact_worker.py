"""Independent local worker for public EGRUL email enrichment of existing triggers."""
import argparse
import json
import logging
import re
import time
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from .company_contacts import FILE, FNS, fresh, load, registry_email, valid_inn


class Pause(Exception):
    pass


def request(path, data=None, pdf=False):
    with urlopen(FNS + path, data=data, timeout=25) as response:
        if not response.geturl().startswith(FNS):
            raise ValueError("Unexpected source")
        limit = 12_000_000 if pdf else 500_000
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("Response too large")
        if pdf:
            if not raw.startswith(b"%PDF-"):
                raise ValueError("Expected PDF")
            return raw
        result = json.loads(raw)
        if result.get("captchaRequired"):
            raise Pause()
        return result


def token(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{8,4096}", value):
        raise ValueError("Invalid response token")
    return value


def extract_text(raw):
    import pymupdf

    with pymupdf.open(stream=raw, filetype="pdf") as doc:
        return "\n".join(doc[i].get_text() for i in range(min(3, len(doc))))


def lookup(inn):
    search = request("", urlencode({"query": inn}).encode())
    for _ in range(4):
        time.sleep(1)
        result = request("search-result/" + token(search["t"]))
        if "rows" in result:
            break
    matches = [r for r in result["rows"] if r.get("i") == inn and r.get("k") == "ul"]
    if len(matches) != 1:
        raise ValueError("No unique legal entity")
    if matches[0].get("e"):
        return None
    key = token(request("vyp-request/" + token(matches[0]["t"]))["t"])
    for delay in (2, 3, 5, 8):
        time.sleep(delay)
        if request("vyp-status/" + key).get("status") == "ready":
            return registry_email(extract_text(request("vyp-download/" + key, pdf=True)), inn)
    raise TimeoutError("Extract not ready")


def save(root, cache):
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / (FILE + ".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf8")
    tmp.replace(root / FILE)


def refresh(root, rows, limit=None):
    cache = load(root)
    done = errors = 0
    for inn in dict.fromkeys(row.get("inn") for row in rows):
        if limit is not None and done >= limit:
            break
        if not inn or len(inn) != 10 or not valid_inn(inn):
            continue
        if cache.get(inn, {}).get("format") == 3 and fresh(cache.get(inn), datetime.now(timezone.utc)):
            continue
        try:
            email = lookup(inn)
            item = dict(status="found" if email else "missing", email=email)
            errors = 0
        except Pause:
            logging.warning("Registry requires manual verification. Pausing requests.")
            return False
        except Exception as exc:
            if isinstance(exc, HTTPError) and exc.code in (403, 429):
                logging.warning("Registry limited requests. Pausing.")
                return False
            logging.warning("Lookup failed: %s", type(exc).__name__)
            item = dict(status="error")
            errors += 1
        cache = load(root)
        cache[inn] = dict(item, checked=datetime.now(timezone.utc).isoformat(), format=3)
        save(root, cache)
        done += 1
        logging.info("Checked %s companies, latest result %s", done, item["status"])
        if errors >= 3:
            return False
        time.sleep(2)
    return True


def reconcile(now):
    from . import client_history as history, regional

    settings = json.loads((history.ROOT / "config/settings.json").read_text(encoding="utf8"))
    with history.connection(history.RUNTIME, write=True) as db:
        db.execute("SELECT pg_advisory_xact_lock(hashtext(current_schema()), 527)")
        cards = regional.opportunities(db, now, settings.get("blocked_urls", []))
        history.publish(db, history.RUNTIME / "live", cards)
        logging.info("Reconciled live cards: %s", len(cards))


def reconcile_loop():
    while True:
        try:
            reconcile(datetime.now(timezone.utc))
        except Exception:
            logging.exception("Live reconciliation failed")
        time.sleep(1800)


def batch(limit):
    from . import client_history as history, contact_store

    with history.connection(history.RUNTIME) as db:
        queue = contact_store.due(db, datetime.now(timezone.utc), limit)
    errors = 0
    for inn in queue:
        try:
            email = lookup(inn)
            status = "found" if email else "missing"
            errors = 0
        except Pause:
            logging.warning("Registry requires manual verification")
            return 3600
        except Exception as exc:
            if isinstance(exc, HTTPError) and exc.code in (403, 429):
                logging.warning("Registry rate limit or access restriction")
                return 3600
            logging.warning("Registry lookup failed: %s", type(exc).__name__)
            email, status = None, "error"
            errors += 1
        with history.connection(history.RUNTIME, write=True) as db:
            contact_store.record(db, inn, status, email, datetime.now(timezone.utc))
        logging.info("Registry result: %s", status)
        if errors >= 3:
            return 1800
        time.sleep(2)
    return 2 if queue else 300


def main():
    import pymupdf
    from threading import Thread
    from . import client_history as history, contact_store

    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--limit", type=int, default=20)
    cli.add_argument("--watch", action="store_true")
    args = cli.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    with history.connection(history.RUNTIME, write=True) as db:
        contact_store.import_verified(db, history.RUNTIME, datetime.now(timezone.utc))
    if not args.watch:
        reconcile(datetime.now(timezone.utc))
        batch(args.limit)
        return
    Thread(target=reconcile_loop, daemon=True).start()
    while True:
        try:
            delay = batch(args.limit)
        except Exception:
            logging.exception("Contact cycle failed")
            delay = 300
        time.sleep(delay)


if __name__ == "__main__":
    main()
