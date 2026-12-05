"""Read-only local dashboard and per-cycle snapshots."""

import csv
import json
import logging
import os
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import psycopg
from psycopg.rows import dict_row

from .scoring import explain_score
from .database import database_url, schema_for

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
            validation_reason = row.get("validation_reason") or ""
            if validation_reason.startswith("{"):
                try:
                    validation_reason = json.loads(validation_reason).get("reason_text", "")
                except ValueError:
                    pass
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
                    **{key: row.get(key) for key in ("id", "okved", "basis", "weight", "priority", "title", "keywords", "case_ref", "map_status")},
                    "quote": row["quote"],
                    "source": row["source"],
                    "url": public_url(row["url"]),
                    "published": row["published"] or "",
                    "score": score,
                    "significance": significance(score),
                    "validation_reason": validation_reason,
                }
            )
        return result


def period_bounds(params):
        now = datetime.now(timezone.utc)
        quick = params.get("period", ["30d"])[0]
        raw_from = params.get("from", [""])[0]
        raw_to = params.get("to", [""])[0]
        try:
            end = datetime.fromisoformat(raw_to.replace("Z", "+00:00")) if raw_to else now
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
        except ValueError:
            end = now
        if raw_from:
            try:
                start = datetime.fromisoformat(raw_from.replace("Z", "+00:00"))
                if start.tzinfo is None:
                    start = start.replace(tzinfo=timezone.utc)
            except ValueError:
                start = end - timedelta(days=30)
        else:
            days = {"24h": 1, "7d": 7, "30d": 30}.get(quick)
            start = end - timedelta(days=days) if days else datetime(1970, 1, 1, tzinfo=timezone.utc)
        if start > end:
            start, end = end, start
        return start, end


def number(value):
        return int(value or 0)


def stats_payload(db, params):
        start, end = period_bounds(params)
        previous_end = start
        previous_start = start - (end - start)

        def count(sql, values=(), *, previous=False):
            if previous:
                values = (previous_start, previous_end)
            else:
                values = (start, end)
            row = db.execute(sql, values).fetchone()
            return number(row["n"])

        summary = [
            ("collected", "Собрано публикаций",
                 count("SELECT count(*) n FROM news WHERE collected::timestamptz>=%s AND collected::timestamptz<=%s"),
             count("SELECT count(*) n FROM news WHERE collected::timestamptz>=%s AND collected::timestamptz<=%s", previous=True)),
            ("filtered", "Прошло фильтр",
             count("SELECT count(*) n FROM news WHERE collected::timestamptz>=%s AND collected::timestamptz<=%s AND status IN ('accepted','parsed','parse_failed')"),
             count("SELECT count(*) n FROM news WHERE collected::timestamptz>=%s AND collected::timestamptz<=%s AND status IN ('accepted','parsed','parse_failed')", previous=True)),
            ("events", "Извлечено событий",
             count("SELECT count(*) n FROM events e JOIN news n ON n.id=e.news_id WHERE n.collected::timestamptz>=%s AND n.collected::timestamptz<=%s"),
             count("SELECT count(*) n FROM events e JOIN news n ON n.id=e.news_id WHERE n.collected::timestamptz>=%s AND n.collected::timestamptz<=%s", previous=True)),
            ("mapped", "Привязано к ИНН",
             count("SELECT count(*) n FROM events e JOIN news n ON n.id=e.news_id WHERE n.collected::timestamptz>=%s AND n.collected::timestamptz<=%s AND inn IS NOT NULL"),
             count("SELECT count(*) n FROM events e JOIN news n ON n.id=e.news_id WHERE n.collected::timestamptz>=%s AND n.collected::timestamptz<=%s AND inn IS NOT NULL", previous=True)),
            ("validated", "Прошло валидацию",
             count("SELECT count(*) n FROM events e JOIN news n ON n.id=e.news_id WHERE n.collected::timestamptz>=%s AND n.collected::timestamptz<=%s AND e.status='validated'"),
             count("SELECT count(*) n FROM events e JOIN news n ON n.id=e.news_id WHERE n.collected::timestamptz>=%s AND n.collected::timestamptz<=%s AND e.status='validated'", previous=True)),
            ("rejected", "Отклонено",
             count("SELECT count(*) n FROM events e JOIN news n ON n.id=e.news_id WHERE n.collected::timestamptz>=%s AND n.collected::timestamptz<=%s AND e.status='rejected'"),
             count("SELECT count(*) n FROM events e JOIN news n ON n.id=e.news_id WHERE n.collected::timestamptz>=%s AND n.collected::timestamptz<=%s AND e.status='rejected'", previous=True)),
            ("triggers", "Создано триггеров",
             count("SELECT count(*) n FROM triggers t JOIN events e ON e.id=t.event_id JOIN news n ON n.id=e.news_id WHERE t.created::timestamptz>=%s AND t.created::timestamptz<=%s AND t.kind='sale'"),
             count("SELECT count(*) n FROM triggers t JOIN events e ON e.id=t.event_id JOIN news n ON n.id=e.news_id WHERE t.created::timestamptz>=%s AND t.created::timestamptz<=%s AND t.kind='sale'", previous=True)),
            ("risk_signals", "Риск-сигналы",
             count("SELECT count(*) n FROM triggers t JOIN events e ON e.id=t.event_id JOIN news n ON n.id=e.news_id WHERE t.created::timestamptz>=%s AND t.created::timestamptz<=%s AND t.kind='risk'"),
             count("SELECT count(*) n FROM triggers t JOIN events e ON e.id=t.event_id JOIN news n ON n.id=e.news_id WHERE t.created::timestamptz>=%s AND t.created::timestamptz<=%s AND t.kind='risk'", previous=True)),
            ("notified", "Отправлено уведомлений",
             count("SELECT count(*) n FROM triggers t JOIN events e ON e.id=t.event_id JOIN news n ON n.id=e.news_id WHERE t.notified_at::timestamptz>=%s AND t.notified_at::timestamptz<=%s"),
             count("SELECT count(*) n FROM triggers t JOIN events e ON e.id=t.event_id JOIN news n ON n.id=e.news_id WHERE t.notified_at::timestamptz>=%s AND t.notified_at::timestamptz<=%s", previous=True)),
        ]
        cards = []
        prior = None
        for key, label, value, previous in summary:
            change = None if previous == 0 else round((value - previous) * 100 / previous, 1)
            ratio = None
            if prior is not None and prior:
                ratio = round(value * 100 / prior, 1)
            cards.append({"key": key, "label": label, "value": value, "ratio": ratio, "change": change})
            prior = value

        funnel_names = [
            ("publications", "Публикации", summary[0][2]),
            ("filter", "Фильтр", summary[1][2]),
            ("events", "Разбор события", summary[2][2]),
            ("mapping", "Компания и ИНН", summary[3][2]),
            ("validated", "Валидация", summary[4][2]),
            ("rules", "Правила банка", summary[6][2] + summary[7][2]),
            ("signals", "Сигнал", summary[6][2] + summary[7][2]),
            ("notifications", "Уведомление", summary[8][2]),
        ]
        funnel = []
        previous_value = None
        for index, (key, label, value) in enumerate(funnel_names):
            dropped = max(0, previous_value - value) if previous_value is not None else 0
            retention = round(value * 100 / funnel_names[0][2], 1) if funnel_names[0][2] else 0
            funnel.append({"key": key, "label": label, "value": value, "retention": retention, "dropped": dropped})
            previous_value = value

        reasons = []
        filter_rows = db.execute(
            "SELECT keywords, count(*) n FROM news WHERE collected::timestamptz>=%s AND collected::timestamptz<=%s AND status='parsed' AND keywords LIKE 'Отсеяно %%' GROUP BY keywords",
            (start, end),
        ).fetchall()
        for row in filter_rows:
            reasons.append({"stage": "Фильтр", "reason": str(row["keywords"])[10:] or "Не прошёл фильтр", "count": number(row["n"])})
        reasons += [
            {"stage": "Парсинг", "reason": "Ошибка парсинга / таймаут", "count": number(db.execute(
                "SELECT count(*) n FROM news WHERE collected::timestamptz>=%s AND collected::timestamptz<=%s AND status='parse_failed'",
                (start, end)).fetchone()["n"])},
            {"stage": "Маппинг", "reason": "ИНН не найден", "count": number(db.execute(
                "SELECT count(*) n FROM events e JOIN news n ON n.id=e.news_id WHERE n.collected::timestamptz>=%s AND n.collected::timestamptz<=%s AND e.map_status='not_found'",
                (start, end)).fetchone()["n"])},
        ]
        for row in db.execute(
            """SELECT coalesce(e.status,'не указано') reason,count(*) n
               FROM events e JOIN news n ON n.id=e.news_id
               WHERE n.collected::timestamptz>=%s AND n.collected::timestamptz<=%s AND e.status='rejected'
               GROUP BY e.status""",
            (start, end),
        ).fetchall():
            reasons.append({"stage": "Валидация", "reason": "Отклонено валидатором", "count": number(row["n"])})
        reasons.sort(key=lambda item: item["count"], reverse=True)

        sources = []
        for row in db.execute("SELECT * FROM collection_state ORDER BY source,entrypoint").fetchall():
            sources.append({
                "source": row["source"], "entrypoint": row["entrypoint"],
                "collected": number(row["inserted"]), "signals": 0,
                "errors": number(row["failures"]), "error_ratio": round(number(row["failures"]) * 100 / max(1, number(row["runs"]),), 1),
                "last_success": row["last_success_at"].isoformat() if row["last_success_at"] else None,
                "status": "ok" if row["last_status"] in ("succeeded","running") else "warning" if row["last_status"] == "deferred" else "error",
            })
        event_types = [dict(name=row["event_type"], count=number(row["n"])) for row in db.execute(
            "SELECT event_type,count(*) n FROM events e JOIN news n ON n.id=e.news_id WHERE n.collected::timestamptz>=%s AND n.collected::timestamptz<=%s GROUP BY event_type ORDER BY n DESC",
            (start, end)).fetchall()]
        trigger_types = [dict(name=row["product"], count=number(row["n"])) for row in db.execute(
            "SELECT product,count(*) n FROM triggers t JOIN events e ON e.id=t.event_id JOIN news n ON n.id=e.news_id WHERE t.created::timestamptz>=%s AND t.created::timestamptz<=%s GROUP BY product ORDER BY n DESC",
            (start, end)).fetchall()]

        top_companies = [dict(row) for row in db.execute(
            """SELECT inn,company,count(*) n FROM triggers
               WHERE created::timestamptz>=%s AND created::timestamptz<=%s
               GROUP BY inn,company ORDER BY n DESC,company LIMIT 10""",
            (start, end)).fetchall()]

        runs = []
        for row in db.execute(
            "SELECT * FROM pipeline_runs WHERE started_at>=%s AND started_at<=%s ORDER BY started_at DESC LIMIT 100",
            (start, end),
        ).fetchall():
            runs.append({key: (value.isoformat() if hasattr(value, "isoformat") else value) for key, value in dict(row).items()})

        errors = []
        for row in db.execute(
            """SELECT pe.*,pr.status AS run_status FROM pipeline_errors pe
               LEFT JOIN pipeline_runs pr ON pr.id=pe.run_id
               WHERE pe.occurred_at>=%s AND pe.occurred_at<=%s
               ORDER BY pe.occurred_at DESC LIMIT 50""",
            (start, end),
        ).fetchall():
            errors.append({key: (value.isoformat() if hasattr(value, "isoformat") else value) for key, value in dict(row).items()})

        return {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "period": {"from": start.isoformat(), "to": end.isoformat()},
            "summary": cards,
            "funnel": funnel,
            "rejections": reasons,
            "sources": sources,
            "events": {"types": event_types, "triggers": trigger_types, "top_companies": top_companies},
            "runs": runs,
            "errors": errors,
            "quality": {
                "llm_calls": 0, "llm_failures": 0, "retry_count": number(db.execute(
                    "SELECT coalesce(sum(parse_attempts),0) n FROM news").fetchone()["n"]),
                "duplicates": number(db.execute("SELECT coalesce(sum(duplicate),0) n FROM collection_state").fetchone()["n"]),
            },
            "coverage": {
                "registry_companies": number(db.execute("SELECT count(*) n FROM companies").fetchone()["n"]),
                "companies_with_signals": number(db.execute("SELECT count(DISTINCT inn) n FROM triggers").fetchone()["n"]),
                "unmapped_publications": number(db.execute(
                    "SELECT count(DISTINCT n.id) n FROM news n LEFT JOIN events e ON e.news_id=n.id WHERE n.collected::timestamptz>=%s AND n.collected::timestamptz<=%s AND e.inn IS NULL",
                    (start, end)).fetchone()["n"]),
            },
        }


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
            "parse": public_url(os.getenv("LLM_URL", "")) or "Локальные шаблоны",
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
            """SELECT e.news_id,e.event_type,e.quote,e.inn,e.map_status,e.reason,e.is_valid,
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
            if folder.startswith("eis-week-")
            else "history"
            if folder.startswith("rbc-history-")
            else "live"
        )
        group = groups[category]
        if len(group) < 100:
            group.append(path)
    return [path for group in groups.values() for path in group]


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
        if path == "/admin":
            body = Path(__file__).with_name("monitor.html").read_bytes()
            mime = "text/html"
        elif path == "/cabinet.css":
            body = Path(__file__).with_name("cabinet.css").read_bytes()
            mime = "text/css"
        elif path in ("/", "/client"):
            body = Path(__file__).with_name("client.html").read_bytes()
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
        elif path == "/api/stats":
            params = parse_qs(urlsplit(self.path).query)
            dataset = params.get("dataset", ["live"])[0]
            folder = ROOT / ("demo" if dataset == "demo" else "live")
            if not folder.exists():
                folder = ROOT / "docker" / ("demo" if dataset == "demo" else "live")
            try:
                db = psycopg.connect(database_url(), autocommit=True, row_factory=dict_row)
                with db.transaction():
                    db.execute("SET search_path TO " + schema_for(folder))
                payload = stats_payload(db, params)
                db.close()
                self.send_json(200, payload)
            except Exception:
                logging.getLogger(__name__).exception("Statistics request failed")
                self.send_json(503, {"error": "Не удалось загрузить статистику"})
            return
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
