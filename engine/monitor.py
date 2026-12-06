"""Local dashboard, isolated publication preview and per-cycle snapshots."""

import csv
import hashlib
import json
import logging
import os
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import perf_counter
from urllib.parse import parse_qs, urlencode, urlsplit

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from . import client_history as history_store
from . import contact_store, news_preview, registry_update
from .database import DatabaseConfigurationError, database_url, schema_for
from .pipeline_stats import stats_payload
from .processing_time import mean_first_decision, mean_full_cycle, records
from .outcome_charts import channel_links, eis_outcomes, news_outcomes, rbc_reviewed_outcomes
from .rules import current_policy, historical_product
from .scoring import explain_score, tax_materiality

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


def stream_path(dataset, root=None):
    root = root or ROOT
    candidates = [
        root / dataset / "stream.csv",
        root / "docker" / dataset / "stream.csv",
    ]
    available = [path for path in candidates if path.is_file()]
    if not available:
        raise FileNotFoundError("Нет экспортированного потока")
    return max(available, key=lambda path: path.stat().st_mtime_ns)


def significance(score):
    if score is None:
        return "unknown"
    if score >= 140:
        return "very_high"
    if score >= 100:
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
            result.append(client_row(row))
        return result


def client_rating(row):
    score_details = explain_score(
        {"status": "validated", "event_type": row["event_type"], "quote": row["quote"]}
    )
    score = score_details["score"] if score_details else None
    basis = ""
    if score_details:
        basis = f"База {score_details['base_weight']} × {score_details['amount_adjustment']:g} = {score:g}. "
        if row["event_type"] in ("contract", "tender"):
            basis += score_details["evidence"]["amount_basis"] + " "
        basis += "Средняя от 50, высокая от 100, очень высокая от 140 баллов."
    result = {"score": score, "significance": significance(score), "rating_basis": basis}
    if row["event_type"] == "tax":
        result["tax_materiality"] = tax_materiality(row)
        result["rating_basis"] += " Балл отражает тип события. Относительная долговая нагрузка неизвестна."
    return result


def client_row(row):
    url = public_url(row["url"])
    # A contract has one official number even when replay dates and wording differ.
    contract = url.startswith(
        "https://zakupki.gov.ru/epz/contract/contractCard/common-info.html?reestrNumber="
    )
    identity = (
        [row["inn"], row["event_type"], url]
        if contract
        else [row["inn"], row["event_type"], row["url"], row["published"], row["quote"]]
    )
    return {
        **{
            k: row[k] or ""
            for k in (
                "inn",
                "company",
                "region",
                "event_type",
                "kind",
                "product",
                "rationale",
                "quote",
                "source",
                "published",
            )
        },
        "url": url,
        "okved": row.get("okved") or "",
        **client_rating(row),
        "event_key": hashlib.sha256(json.dumps(identity).encode()).hexdigest(),
    }


def client_history(root, dataset):
    if dataset == "demo":
        return [
            dict(r, origin="Демо") for r in client_triggers(stream_path("demo", root))
        ]
    result = {}

    def include(row, label):
        name = row["source"].casefold()
        if name.startswith(("demo", "chat:демо")) or name.endswith("-test"):
            return
        key = (row["event_key"], row["kind"], row["product"])
        result.setdefault(key, dict(row, origin=label))

    if dataset in ("all", "live"):
        try:
            current = stream_path("live", root)
        except FileNotFoundError:
            current = None
        if current:
            for row in client_triggers(current):
                include(row, "Рабочий поток")
    if dataset in ("all", "archive"):
        for base in (root, root / "docker"):
            log = base / "live/notifications.jsonl"
            if log.exists():
                with log.open(encoding="utf8") as lines:
                    for line in lines:
                        try:
                            include(
                                client_row(json.loads(line)),
                                "История уведомлений · актуальность требует проверки",
                            )
                        except (ValueError, KeyError, TypeError):
                            logging.getLogger(__name__).warning(
                                "Skipped incomplete notification in %s", log
                            )
            for path in sorted(base.glob("*/stream.csv"), reverse=True):
                folder = path.parent.name
                if folder.startswith(("eis-month-", "eis-week-")):
                    label = "Архив ЕИС"
                elif folder.startswith("fns-debt-"):
                    label = "Архив ФНС"
                elif folder.startswith("rbc-history-"):
                    label = "Архив РБК"
                elif folder == "tender-public-replay":
                    label = "Архив тендеров"
                else:
                    continue
                for row in client_triggers(path):
                    include(row, label)
    return list(result.values())


def prospect_history(root):
    live = json.loads(demand_snapshot(root))
    snapshots = []
    if live.get("regional"):
        snapshots.append(("Рабочий поток", live))
    paths = sorted((root / "demand-history").glob("*/report.json"), reverse=True)
    if (root / "demand-history.json").exists():
        paths.append(root / "demand-history.json")
    for path in paths:
        data = json.loads(path.read_bytes())
        snapshots.append(("Архив · " + data["regional"]["as_of"], data))
    unique = {}
    for label, data in snapshots:
        for card in data["regional"]["opportunities"]:
            if card["status"] != "hypothesis":
                continue
            proof = card["proof"]
            key = (
                card["inn"],
                card["region"],
                proof["sector"],
                tuple(sorted(proof.get("channels", []))),
                tuple(sorted(q["url"] for q in proof.get("evidence", []))),
            )
            unique.setdefault(key, dict(card, origin=label))
    return {
        "regional": {"opportunities": list(unique.values())},
        "at": live.get("at"),
        "has_live": bool(live.get("regional")),
        "archives": sorted(
            {label for label, _ in snapshots if label.startswith("Архив")}
        ),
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
            """SELECT e.news_id,e.event_type,e.quote,e.object,e.subject,e.warning,e.inn,e.map_status,e.matches,e.reason,e.is_valid,
            ARRAY(SELECT t.product || ' · ' || t.inn FROM triggers t WHERE t.event_id=e.id AND t.active=1) AS products
            FROM events e WHERE e.news_id=ANY(%s) ORDER BY e.id""",
            (list(news),),
        ):
            if (event["reason"] or "").startswith("{"):
                event["reason"] = json.loads(event["reason"])["reason_text"]
            matches=json.loads(event.pop("matches",None) or "[]")
            event["companies"]=[{k:c.get(k,"") for k in ("name","inn","method","link_quote","region")} for c in matches[:10]]
            event["candidate_count"]=len(matches)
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
    groups = {"live": [], "history": [], "eis": [], "fns": []}
    for path in ordered:
        folder = path.parents[1].name
        category = (
            "eis"
            if folder.startswith(("eis-week-", "eis-month-"))
            else "fns"
            if folder.startswith("fns-debt-")
            else "history"
            if folder.startswith("rbc-history-")
            else "live"
        )
        group = groups[category]
        if len(group) < 100:
            group.append(path)
    return [path for group in groups.values() for path in group]


def registry_status(root):
    """Check the same fallback as the scheduler without scanning the full CSV per HTTP request."""
    base = root / "registry"
    fallback = Path(__file__).resolve().parents[1] / "data/registry.csv"
    try:
        path = registry_update.active_registry(base, fallback)
        with path.open(encoding="utf-8-sig") as stream:
            ready = bool(stream.readline() and stream.readline())
        release = registry_update.read_active(base) if path != fallback else None
        return {"has_rows": ready, "release": release.changed if release else None,
                "valid_until": release.valid_until if release else None}
    except (OSError, ValueError, TypeError):
        return {"has_rows": False, "release": None, "valid_until": None}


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
    current = {(s["region"], s["sector"]): s for s in regional["signals"] if s["ready"]}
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

    def do_POST(self):
        if self.path != "/api/news-preview":
            return self.send_error(404)
        if self.headers.get_content_type() != "application/json" or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
            return self.send_json(403, {"error": "Откройте проверку в панели разработчика."})
        now = datetime.now(timezone.utc)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 160000:
                raise ValueError
            options = news_preview.Input.model_validate_json(self.rfile.read(size))
            item = options.publication(now)
            if "\x00" in item.body + item.title:
                raise ValueError
        except ValueError:
            return self.send_json(400, {"error": "Проверьте дату и текст новости (до 30 000 символов)."})
        if not news_preview.busy.acquire(blocking=False):
            return self.send_json(429, {"error": "Уже идёт проверка. Повторите через некоторое время."})
        current = "collect"
        started = stage_started = perf_counter()

        def show(stage, state, message="", lines=()):
            nonlocal current, stage_started
            stamp = perf_counter()
            current = stage
            data = dict(stage=stage, state=state, message=message, lines=lines)
            if state == "running":
                stage_started = stamp
            else:
                start = started if stage == "done" else stage_started
                data["duration_ms"] = round((stamp - start) * 1000, 3)
            self.wfile.write((json.dumps(data, ensure_ascii=False) + "\n").encode())

        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                result = news_preview.run(ROOT, item, options, now, show)
            except ConnectionError:
                return
            except Exception as exc:
                logging.getLogger(__name__).error("Preview failed at %s (%s)", current, type(exc).__name__)
                show(current, "error", "Этап не завершён. Проверьте подключение к БД и файлы конфигурации.")
                result = "Проверка прервана."
            show("done", "done", result)
        finally:
            news_preview.busy.release()

    def do_GET(self):
        path = urlsplit(self.path).path
        mime = "application/json"
        if path == "/admin" or (
            path == "/"
            and any(k in parse_qs(urlsplit(self.path).query) for k in ("view", "run"))
        ):
            body = Path(__file__).with_name("monitor.html").read_bytes()
            mode = "Текст передаётся настроенной LLM." if os.getenv("LLM_URL") else "Парсер использует локальные шаблоны."
            body = body.replace(b"<!--preview-mode-->", mode.encode())
            example = news_preview.EXAMPLE.model_dump_json().replace("<", "\\u003c")
            body = body.replace(b"<!--preview-example-->", example.encode())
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
            query = parse_qs(urlsplit(self.path).query)
            dataset = query.get("dataset", ["live"])[0]
            policy_view = query.get("policy", ["current"])[0]
            if policy_view not in {"current", "recorded"}:
                self.send_json(400, {"error":"Неизвестный режим продуктовых правил"})
                return
            if dataset not in ("demo", "live", "all", "archive"):
                self.send_json(400, {"error": "Неизвестный набор данных"})
                return
            try:
                if dataset == "demo":
                    policy = current_policy()
                    data = [
                        item for row in client_history(ROOT, dataset)
                        if (item := historical_product(row, policy, recorded=policy_view == "recorded"))
                    ]
                else:
                    with history_store.connection(ROOT) as db:
                        data = history_store.feed(db, dataset, policy_view=policy_view)
                        contact_store.attach(db, data)
                    if policy_view == "current":
                        for row in data:
                            if row.get("event_type") and row.get("quote"):
                                row.update(client_rating(row))
                self.send_json(200, data)
            except FileNotFoundError:
                self.send_json(503, {"error": "Пока нет данных активных триггеров"})
            except (ValueError, psycopg.Error):
                logging.getLogger(__name__).exception(
                    "Client stream export has an incompatible format"
                )
                self.send_json(503, {"error": "Не удалось прочитать данные триггеров"})
            return
        elif path == "/client-notices.js":
            body = Path(__file__).with_name("client-notices.js").read_bytes()
            mime = "application/javascript"
        elif path in ("/admin-stats.js", "/client-analytics.js", "/outcome-charts.js", "/news-preview.js"):
            body = Path(__file__).with_name(path[1:]).read_bytes()
            mime = "application/javascript"
        elif path == "/api/client/decision-time":
            try:
                with history_store.connection(ROOT) as db:
                    now = datetime.now(timezone.utc)
                    metric = {**mean_first_decision(db, now), **mean_full_cycle(db, now)}
                self.send_json(200, metric)
            except (DatabaseConfigurationError, psycopg.Error):
                self.send_json(503, {"error": "Замеры времени временно недоступны"})
            return
        elif path == "/api/client/outcomes":
            dataset = parse_qs(urlsplit(self.path).query).get("dataset", ["all"])[0]
            if dataset not in ("all", "live", "archive", "demo"):
                self.send_json(400, {"error": "Неизвестный набор данных"})
                return
            result = {}
            if dataset in ("all", "live", "demo"):
                scope = "demo" if dataset == "demo" else "live"
                now = datetime.now(timezone.utc)
                try:
                    with psycopg.connect(database_url(), row_factory=dict_row) as db:
                        db.execute("SET TRANSACTION READ ONLY")
                        db.execute(sql.SQL("SET LOCAL search_path TO {}").format(
                            sql.Identifier(schema_for(ROOT / scope))))
                        result[scope] = news_outcomes(db, {"start": now - timedelta(days=30), "end": now})
                except (psycopg.Error, DatabaseConfigurationError):
                    result[scope] = None
            if dataset in ("all", "archive"):
                reviewed = rbc_reviewed_outcomes(ROOT)
                result["rbc"] = reviewed["counts"] if reviewed else None
                result["eis"] = eis_outcomes(ROOT)
            self.send_json(200, result)
            return
        elif path == "/api/client/signal-links":
            dataset = parse_qs(urlsplit(self.path).query).get("dataset", ["all"])[0]
            if dataset not in ("live", "archive", "all", "demo"):
                self.send_json(400, {"error": "Неизвестный набор данных"})
            else:
                self.send_json(200, channel_links(ROOT, dataset))
            return
        elif path == "/api/stats":
            params = parse_qs(urlsplit(self.path).query)
            dataset = params.get("dataset", ["live"])[0]
            if dataset not in ("live", "demo"):
                self.send_json(400, {"error": "Выберите рабочий поток или демоданные"})
                return
            try:
                with psycopg.connect(database_url(), row_factory=dict_row) as db:
                    db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                    schema = schema_for(ROOT / dataset)
                    db.execute(sql.SQL("SET LOCAL search_path TO {}").format(sql.Identifier(schema)))
                    data = stats_payload(db, params)
                data["registry"] = registry_status(ROOT) if dataset == "live" else None
                data["eis_outcomes"] = eis_outcomes(ROOT) if dataset == "live" else None
                data["rbc_outcomes"] = rbc_reviewed_outcomes(ROOT) if dataset == "live" else None
                data["channel_links"] = channel_links(ROOT, "all") if dataset == "live" else []
                self.send_json(200, data)
            except ValueError as exc:
                self.send_json(400, {"error": str(exc)})
            except (DatabaseConfigurationError, psycopg.Error):
                logging.getLogger(__name__).exception("Statistics request failed")
                message = (
                    "Статистика демо недоступна. Сначала выполните демонстрационный прогон."
                    if dataset == "demo"
                    else "Статистика рабочего потока временно недоступна."
                )
                self.send_json(503, {"error": message})
            return
        elif path in ("/api/client/prospects", "/api/client/notifications"):
            try:
                with history_store.connection(ROOT) as db:
                    if path.endswith("/notifications"):
                        raw = parse_qs(urlsplit(self.path).query).get("after", [None])[
                            0
                        ]
                        after = int(raw) if raw is not None else None
                        if after is not None and not 0 <= after < 2**63:
                            raise ValueError
                        data = history_store.notices(db, after, active_only=True)
                    else:
                        dataset = parse_qs(urlsplit(self.path).query).get("dataset", ["all"])[0]
                        if dataset == "history":
                            path = ROOT / "demand-history.json"
                            if not path.exists():
                                self.send_json(404, {"error": "Архив ещё не подготовлен"})
                                return
                            data = json.loads(path.read_bytes())
                        elif dataset in ("all", "live"):
                            data = history_store.candidates(db, dataset)
                            live = ROOT / "early.json"
                            data["at"] = json.loads(live.read_bytes()).get("at") if live.exists() else None
                        else:
                            self.send_json(400, {"error": "Неизвестный набор данных"})
                            return
                        contact_store.attach(db, data["regional"]["opportunities"])
                self.send_json(200, data)
            except ValueError:
                self.send_json(400, {"error": "Некорректный запрос"})
            except psycopg.Error:
                self.send_json(503, {"error": "История временно недоступна"})
            return
        elif path == "/early":
            body = Path(__file__).with_name("early.html").read_bytes()
            mime = "text/html"
        elif path == "/early.json":
            body = demand_snapshot(ROOT)
        elif path == "/early-archive.json":
            report = ROOT / "early-archive.json"
            body = report.read_bytes() if report.exists() else b"{}"
        elif path == "/demand-history.json":
            report = ROOT / "demand-history.json"
            body = report.read_bytes() if report.exists() else b"{}"
        elif path.startswith("/timing/"):
            file = next((p for p in snapshots() if path == "/timing/" + p.name), None)
            if not file:
                self.send_error(404)
                return
            # Portable replays have no source database on the recipient's machine.
            # The original timing belongs to this exact immutable run identifier.
            recorded = file.parents[1] / "timing" / file.name
            if recorded.is_file():
                self.send_json(200, json.loads(recorded.read_bytes()))
                return
            try:
                with psycopg.connect(database_url(), row_factory=dict_row) as db:
                    db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                    db.execute(sql.SQL("SET LOCAL search_path TO {}").format(
                        sql.Identifier(schema_for(file.parents[1]))))
                    result = records(db, json.loads(file.read_bytes()))
                self.send_json(200, result)
            except (OSError, ValueError, psycopg.Error, DatabaseConfigurationError):
                self.send_json(503, {"error": "Нет замеров для этого запуска"})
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
            coverage = file.parents[1] / "coverage.json"
            if file.parents[1].name.startswith("eis-month-") and coverage.exists():
                body = json.dumps(
                    {
                        **json.loads(body),
                        "coverage": json.loads(coverage.read_text(encoding="utf8")),
                    },
                    ensure_ascii=False,
                ).encode()
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    from .provider import configure

    configure()
    ThreadingHTTPServer(
        (os.getenv("MONITOR_BIND", "127.0.0.1"), 8080), Handler
    ).serve_forever()
