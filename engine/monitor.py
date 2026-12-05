"""Read-only local dashboard and per-cycle snapshots."""

import csv
import json
import logging
import os
import time
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from .scoring import explain_score

ROOT = Path(__file__).resolve().parents[1] / "runtime"


def public_url(url):
    try:
        parsed = urlsplit(url)
        if parsed.scheme in ("http", "https") and parsed.hostname:
            address = f"{parsed.scheme}://{parsed.hostname}{parsed.path}"
            if (
                address
                == "https://zakupki.gov.ru/epz/contract/contractCard/common-info.html"
            ):
                number = parse_qs(parsed.query).get("reestrNumber", [""])[0]
                if number.isascii() and number.isdecimal():
                    return f"{address}?{urlencode({'reestrNumber': number})}"
            return address
    except ValueError:
        pass
    return ""


def stream_path(dataset):
    candidates = [
        ROOT / dataset / "stream.csv",
        ROOT / "docker" / dataset / "stream.csv",
    ]
    available = [path for path in candidates if path.is_file()]
    if not available:
        raise FileNotFoundError("Нет экспортированного потока")
    return max(available, key=lambda path: path.stat().st_mtime_ns)


def significance(score):
    if score is None:
        return "unknown"
    if score >= 75:
        return "high"
    if score >= 50:
        return "medium"
    return "low"


def client_triggers(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, delimiter=";")
        required = {
            "inn",
            "company",
            "region",
            "event_type",
            "kind",
            "product",
            "rationale",
            "quote",
            "source",
            "url",
            "published",
        }
        missing = required.difference(reader.fieldnames or ())
        if missing:
            raise ValueError(
                "В экспорте потока отсутствуют поля: " + ", ".join(sorted(missing))
            )
        result = []
        for row in reader:
            score_details = explain_score(
                {
                    "status": "validated",
                    "event_type": row["event_type"],
                    "quote": row["quote"],
                }
            )
            score = score_details["score"] if score_details else None
            result.append(
                {
                    "inn": row["inn"],
                    "company": row["company"],
                    "region": row["region"] or "",
                    "event_type": row["event_type"],
                    "kind": row["kind"],
                    "product": row["product"],
                    "rationale": row["rationale"] or "",
                    "quote": row["quote"],
                    "source": row["source"],
                    "url": public_url(row["url"]),
                    "published": row["published"] or "",
                    "score": score,
                    "significance": significance(score),
                }
            )
        return result


class Trace:
    def __init__(self, db, folder, cfg, registry, stage):
        self.db = db
        self.path = folder / "monitor" / f"{time.time_ns()}-{uuid.uuid4().hex}.json"
        self.data = {
            "start": time.time(),
            "interval": cfg.get("_watch_interval"),
            "stage": stage,
            "steps": [],
            "feeds": [],
            "news": [],
            "issues": [],
            "state": "running",
        }
        self.targets = {
            "collect": ", ".join(
                public_url(f["url"]) if f.get("url") else f.get("directory", f["name"])
                for f in cfg["feeds"]
            )
            or "JSON / demo",
            "filter": "news → config/rules.yaml",
            "parse": (public_url(os.getenv("LLM_URL", "")) or "Локальные шаблоны")
            + " · структурированные контракты ЕИС без LLM",
            "map": str(registry),
            "validate": "Реестр, дата, доверие и противоречия",
            "rules": "config/rules.yaml → triggers",
            "notify": "CSV, JSONL и консоль",
        }
        self.last = db.execute("SELECT coalesce(max(id),0) AS n FROM news").fetchone()[
            "n"
        ]
        self.retry = {
            r["id"] for r in db.execute("SELECT id FROM news WHERE status='accepted'")
        }
        self.queued = [
            r["id"]
            for r in db.execute(
                "SELECT id FROM news WHERE status IN ('new','accepted')"
            )
        ]
        self.save()

    def progress(self, index, total, title):
        self.data["steps"][-1]["result"] = f"{index} / {total} · {title}"
        self.save()

    def save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self.data, ensure_ascii=False, default=str), encoding="utf8"
            )
            tmp.replace(self.path)
        except OSError:
            logging.getLogger(__name__).exception("Monitor snapshot unavailable")

    @contextmanager
    def step(self, name):
        step = {
            "name": name,
            "target": self.targets[name],
            "start": time.time(),
            "state": "running",
        }
        self.data["steps"].append(step)
        before = len(self.data["issues"])
        self.save()
        try:
            yield
            self.observe(name, step)
            step["state"] = "warning" if len(self.data["issues"]) > before else "ok"
        except Exception as exc:
            step["state"] = "error"
            self.data["state"] = "error"
            self.data["issues"].append(type(exc).__name__)
            raise
        finally:
            step["end"] = time.time()
            self.save()

    def observe(self, name, step):
        db = self.db
        if name == "collect":
            # Revised publications keep their old IDs when returned to the queue.
            revised = {
                r["id"]
                for r in db.execute(
                    "SELECT id FROM news WHERE status='new' AND id<=%s", (self.last,)
                )
            }
            self.queued.extend(revised.difference(self.queued))
            self.retry.difference_update(revised)
        rows = db.execute(
            """SELECT id,title,url,source,published,status,keywords,parse_after,parse_error FROM news
            WHERE id>%s OR id=ANY(%s) ORDER BY id""",
            (self.last, self.queued),
        ).fetchall()
        news = {}
        for row in rows:
            keywords = row["keywords"] or ""
            passed = bool(keywords) and not keywords.startswith("Отсеяно · ")
            news[row["id"]] = dict(
                row, url=public_url(row["url"]), passed=passed, events=[]
            )
        for event in db.execute(
            """SELECT e.news_id,e.event_type,e.quote,e.object,e.subject,e.warning,e.inn,e.map_status,e.reason,e.is_valid,
            ARRAY(SELECT t.product || ' · ' || t.inn FROM triggers t WHERE t.event_id=e.id AND t.active=1) AS products
            FROM events e WHERE e.news_id=ANY(%s) ORDER BY e.id""",
            (list(news),),
        ):
            if (event["reason"] or "").startswith("{"):
                event["reason"] = json.loads(event["reason"])["reason_text"]
            news[event["news_id"]]["events"].append(event)
        self.data["news"] = list(news.values())
        if name == "collect":
            step["result"] = f"Новых публикаций: {sum(i > self.last for i in news)}"
            for feed in self.data["feeds"]:
                step["result"] += (
                    f" · {feed['source']}: получено {feed['received']},"
                    f" уже в базе {feed['duplicates']}"
                )
        elif name == "filter":
            batch = [r for r in rows if r["id"] not in self.retry]
            step["result"] = (
                f"Прошли: {sum(news[r['id']]['passed'] for r in batch)} · Отсеяны: {sum(not news[r['id']]['passed'] for r in batch)}"
            )
        elif name == "parse":
            waiting = sum(r["status"] == "accepted" for r in rows)
            stopped = sum(r["status"] == "parse_failed" for r in rows)
            step["result"] = (
                f"Событий в подборке: {sum(len(r['events']) for r in news.values())}"
                f" · В очереди: {waiting} · Разбор остановлен: {stopped}"
            )
        elif name in ("map", "validate"):
            field = "map_status" if name == "map" else "status"
            counts = db.execute(
                f"SELECT {field} AS label,count(*) AS n FROM events GROUP BY {field}"
            ).fetchall()
            step["result"] = "Вся база · " + (
                ", ".join(f"{r['label']}: {r['n']}" for r in counts) or "0 событий"
            )
        elif name == "rules":
            step["result"] = (
                f"Активных сигналов в базе: {db.execute('SELECT count(*) AS n FROM stream').fetchone()['n']}"
            )
        else:
            step["result"] = f"Новых уведомлений: {self.sent}"


def snapshots():
    ordered = sorted(ROOT.glob("*/monitor/*.json"), key=lambda p: p.name, reverse=True)
    groups = {"live": [], "history": [], "eis": []}
    for path in ordered:
        folder = path.parents[1].name
        category = (
            "eis"
            if folder.startswith(("eis-week-", "eis-month-"))
            else "history"
            if folder.startswith("rbc-history-")
            else "live"
        )
        group = groups[category]
        if len(group) < 100:
            group.append(path)
    return [path for group in groups.values() for path in group]


def demand_snapshot(root):
    """Include completed mapping between two five-minute collection snapshots."""
    snapshot = root / "early.json"
    if not snapshot.exists():
        return b"{}"
    raw = snapshot.read_bytes()
    export = root / "live" / "opportunities.json"
    if not export.exists() or export.stat().st_mtime_ns <= snapshot.stat().st_mtime_ns:
        return raw
    data = json.loads(raw)
    regional = data.get("regional")
    if not regional:
        return raw
    current = {
        (s["region"], s["sector"]): s for s in regional["signals"] if s["ready"]
    }
    cards = []
    for card in json.loads(export.read_bytes()):
        proof = card.get("proof", {})
        key = (card.get("region"), proof.get("sector"))
        if card["status"] == "confirmed" or current.get(key) == proof:
            cards.append(card)
    regional["opportunities"] = cards
    data["export_revision"] = export.stat().st_mtime_ns
    return json.dumps(data, ensure_ascii=False).encode()


class Handler(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        if code != 200:
            super().log_request(code, size)

    def send_json(self, status, value):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        mime = "application/json"
        if path == "/admin" or (path == "/" and any(k in parse_qs(urlsplit(self.path).query) for k in ("view","run"))):
            body = Path(__file__).with_name("monitor.html").read_bytes()
            mime = "text/html"
        elif path == "/cabinet.css":
            body = Path(__file__).with_name("cabinet.css").read_bytes()
            mime = "text/css"
        elif path in ("/", "/client"):
            body = Path(__file__).with_name("client.html").read_bytes()
            mime = "text/html"
        elif path == "/client/prospects":
            body = Path(__file__).with_name("prospects.html").read_bytes()
            mime = "text/html"
        elif path == "/api/client/triggers":
            dataset = parse_qs(urlsplit(self.path).query).get("dataset", ["live"])[0]
            if dataset not in ("demo", "live"):
                self.send_json(400, {"error": "Неизвестный набор данных"})
                return
            try:
                self.send_json(200, client_triggers(stream_path(dataset)))
            except FileNotFoundError:
                self.send_json(503, {"error": "Пока нет данных активных триггеров"})
            except ValueError:
                logging.getLogger(__name__).exception(
                    "Client stream export has an incompatible format"
                )
                self.send_json(503, {"error": "Не удалось прочитать данные триггеров"})
            return
        elif path == "/early":
            body = Path(__file__).with_name("early.html").read_bytes()
            mime = "text/html"
        elif path == "/early.json":
            body = demand_snapshot(ROOT)
        elif path == "/demand-history.json":
            report = ROOT / "demand-history.json"
            body = report.read_bytes() if report.exists() else b"{}"
        elif path == "/runs":
            body = json.dumps(
                [{"id": p.name, "folder": p.parents[1].name} for p in snapshots()]
            ).encode()
        else:
            file = next((p for p in snapshots() if path == "/run/" + p.name), None)
            if not file:
                self.send_error(404)
                return
            body = file.read_bytes()
            coverage = file.parents[1] / "coverage.json"
            if file.parents[1].name.startswith("eis-month-") and coverage.exists():
                body = json.dumps({
                    **json.loads(body),
                    "coverage": json.loads(coverage.read_text(encoding="utf8")),
                },ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    ThreadingHTTPServer(
        (os.getenv("MONITOR_BIND", "127.0.0.1"), 8080), Handler
    ).serve_forever()
