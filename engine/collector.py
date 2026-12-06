"""Загрузка и транзакционная обработка страниц источников."""

import logging
import time
from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .contracts import Publication
from .database import (
    begin_collection,
    collection_lock,
    record_collection_failure,
    record_collection_page,
    save_publication,
)

logger = logging.getLogger(__name__)
RETRYABLE = {408, 429, 500, 502, 503, 504}
MAX_BYTES = 4_000_000


def date(value):
    try:
        try:
            dt = datetime.fromisoformat(value or "")
        except ValueError:
            dt = parsedate_to_datetime(value or "")
        return dt.astimezone(timezone.utc) if dt.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


class Text(HTMLParser):
    def __init__(self, article):
        super().__init__()
        self.parts = []
        self.article = article
        self.depth = 0
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("p", "h1", "h2"):
            self.depth += 1
        if tag in ("script", "style"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("p", "h1", "h2"):
            self.depth = max(0, self.depth - 1)
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden and (self.depth or not self.article):
            self.parts.append(data)


def clean(html, article=False):
    parser = Text(article)
    parser.feed(html)
    return " ".join(" ".join(parser.parts).split())


class RiaText(HTMLParser):
    """RIA publishes paragraphs in article__text blocks rather than p tags."""

    def __init__(self):
        super().__init__()
        self.depth = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if self.depth:
            if tag not in ("br", "img", "hr", "input", "meta", "link", "source", "wbr"):
                self.depth += 1
        elif "article__text" in dict(attrs).get("class", "").split():
            self.depth = 1

    def handle_endtag(self, tag):
        if self.depth and tag not in ("br", "img", "hr", "input", "meta", "link", "source", "wbr"):
            self.depth -= 1

    def handle_data(self, data):
        if self.depth:
            self.parts.append(data)


def ria_text(html):
    parser = RiaText()
    parser.feed(html)
    return " ".join(" ".join(parser.parts).split())


class SameHostRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        previous, target = urlsplit(req.full_url), urlsplit(newurl)
        if (
            target.hostname != previous.hostname
            or target.port != previous.port
            or target.scheme not in ("http", "https")
            or (previous.scheme == "https" and target.scheme != "https")
            or target.username is not None
            or target.password is not None
            or req.has_header("Authorization")
        ):
            raise HTTPError(req.full_url, code, "Недопустимый редирект источника", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


urlopen = build_opener(SameHostRedirect()).open


def retry_delay(headers, attempt):
    value = headers.get("Retry-After", "") if headers else ""
    try:
        seconds = int(value)
    except ValueError:
        until = date(value)
        seconds = (until - datetime.now(timezone.utc)).total_seconds() if until else 0
    return max(2 ** attempt, min(seconds, 60))


def download(url, *, data=None, headers=None):
    address = urlsplit(url)
    if address.scheme not in ("http", "https") or not address.hostname:
        raise ValueError("Ожидается HTTP(S)")
    request = Request(url, data=data, headers={"User-Agent": "SME-monitor/0.1", **(headers or {})})
    for attempt in range(3):
        delay = 2 ** attempt
        try:
            with urlopen(request, timeout=12) as r:
                raw = r.read(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES:
                    raise ValueError("Ответ больше 4 МБ")
                return raw, r.headers.get_content_charset() or "utf-8"
        except HTTPError as exc:
            if exc.code not in RETRYABLE or attempt == 2:
                exc.close()
                raise
            delay = retry_delay(exc.headers, attempt)
            exc.close()
        except (URLError, TimeoutError, ConnectionError, IncompleteRead):
            if attempt == 2:
                raise
        time.sleep(delay)


def save(db, item):
    return save_publication(db, Publication.model_validate(item))


def adapter_for(cfg):
    from .eis_source import EisApiAdapter
    from .registry_api_adapters import ArbitrationAdapter, FsspAdapter
    from .registry_exports import EisAdapter, FnsAdapter
    from .source_adapters import FeedAdapter, RbcAdapter, RegionalAdapter, RiaAdapter, VacanciesAdapter

    adapter = cfg.get("adapter") or {"rbc": "rbc", "ria": "ria"}.get(cfg["name"], "rss")
    adapters = {
        "rss": FeedAdapter,
        "rbc": RbcAdapter,
        "ria": RiaAdapter,
        "regional": RegionalAdapter,
        "vacancies": VacanciesAdapter,
        "eis": EisAdapter,
        "eis_api": EisApiAdapter,
        "fns": FnsAdapter,
        "arbitration": ArbitrationAdapter,
        "fssp": FsspAdapter,
    }
    return adapter, adapters[adapter](cfg, download)


def store_page(db, page):
    """Учитываем исправления и удаления в той же порции, что и новые публикации."""
    counts = Counter(skipped=page.skipped, warnings=page.warnings)
    for entry in page.items:
        if entry.replaces_url and entry.replaces_url != entry.publication.url:
            target = entry.publication.model_copy(update={"url": entry.replaces_url})
            counts[save_publication(db, target, retracted=True, incomplete=True)] += 1
        counts[save_publication(
            db, entry.publication, retracted=entry.retracted, incomplete=entry.incomplete
        )] += 1
    return counts


def feed(db, cfg):
    kind, adapter = adapter_for(cfg)
    source = cfg["name"]
    entrypoint = adapter.entrypoint if hasattr(adapter, "entrypoint") else cfg["url"]
    key = f"{kind}:{entrypoint}"
    limit = cfg.get("max_pages", 10)
    visited = set()
    received = 0
    total = Counter()
    with collection_lock(db, source, key) as acquired:
        if not acquired:
            logger.info("Источник %s уже обрабатывается", source)
            return
        saved = begin_collection(db, source, key)
        try:
            cursor = adapter.start_cursor(saved)
            for index in range(limit):
                visited.add(cursor)
                page = adapter.page(cursor)
                if page.next_cursor in visited:
                    raise ValueError("Обнаружен цикл пагинации")
                with db.transaction():
                    counts = store_page(db, page)
                    record_collection_page(
                        db, source, key, page.next_cursor, counts,
                        deferred=page.next_cursor is not None and index + 1 == limit,
                        success_cursor=page.success_cursor,
                    )
                received += len(page.items) + page.skipped
                total.update(counts)
                if page.next_cursor is None:
                    break
                cursor = page.next_cursor
        except Exception as exc:
            if not db.closed:
                try:
                    record_collection_failure(db, source, key, f"{type(exc).__name__}: {exc}")
                except Exception:
                    logger.exception("Не удалось записать ошибку источника %s", source)
            raise
        finally:
            logger.info("Источник %s, запрошено страниц %d, результаты %s", source, len(visited), dict(total))

    return {"source": source, "received": received, "duplicates": total["duplicate"] + total["unchanged"], "counts": dict(total)}
