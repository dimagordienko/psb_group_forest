"""Source-specific parsing. The collector owns fetching policy and persistence."""

import json
import logging
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.client import IncompleteRead
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

from .contracts import Publication

logger = logging.getLogger(__name__)
TOMBSTONE = "{http://purl.org/atompub/tombstones/1.0}deleted-entry"


@dataclass(frozen=True)
class Collected:
    publication: Publication
    retracted: bool = False
    incomplete: bool = False
    replaces_url: str | None = None


@dataclass(frozen=True)
class Page:
    items: list[Collected]
    next_cursor: str | None = None
    skipped: int = 0
    warnings: int = 0
    success_cursor: str | None = None


def web_url(value, base=""):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        url = urljoin(base, value.strip())
        parts = urlsplit(url)
        if parts.scheme in ("http", "https") and parts.hostname and parts.username is None:
            return url
    except ValueError:
        pass
    return None


def pagination_url(value, current):
    if not value:
        return None
    url = web_url(value, current)
    if url:
        next_parts = urlsplit(url)
        parts = urlsplit(current)
        if (
            next_parts.hostname == parts.hostname
            and next_parts.port == parts.port
            and (next_parts.scheme == "https" or next_parts.scheme == parts.scheme)
        ):
            return url
    raise ValueError("Next page must remain on the feed host and use HTTP(S)")


def publication_date(value):
    from .collector import date

    parsed = date(value) if isinstance(value, str) else None
    return parsed.isoformat() if parsed else None


def xml_text(node, *tags):
    for tag in tags:
        field = node.find("{*}" + tag)
        if field is not None:
            value = " ".join(field.itertext()).strip()
            if value:
                return value
    return ""


def xml_link(node, relation):
    for link in node.findall("{*}link"):
        if link.get("rel", "alternate") == relation:
            value = (link.get("href") or link.text or "").strip()
            if value:
                return value
    return ""


class FeedAdapter:
    """Parse RSS, Atom, and JSON Feed using a configured source identity."""

    def __init__(self, cfg: dict, download: Callable[[str], tuple[bytes, str]]):
        self.cfg = cfg
        self.download = download

    def start_cursor(self, saved: str | None = None) -> str:
        return saved or self.cfg["url"]

    def page(self, cursor: str) -> Page:
        raw, _ = self.download(cursor)
        if raw.removeprefix(b"\xef\xbb\xbf").lstrip().startswith((b"{", b"[")):
            return self.json_page(json.loads(raw), cursor)
        return self.xml_page(ET.fromstring(raw), cursor)

    def xml_page(self, root, cursor):
        kind = root.tag.rsplit("}", 1)[-1]
        if kind == "feed":
            channel = root
            entries = root.findall("{*}entry")
        elif kind == "rss":
            channel = root.find("{*}channel")
            if channel is None:
                raise ValueError("RSS channel is missing")
            entries = channel.findall("{*}item")
        elif kind == "RDF":
            channel = root.find("{*}channel")
            if channel is None:
                raise ValueError("RSS channel is missing")
            entries = root.findall("{*}item")
        else:
            raise ValueError(f"Unsupported feed format: {kind}")

        items = [self.xml_entry(entry, cursor) for entry in entries]
        items.extend(self.tombstone(entry, cursor) for entry in channel.findall(TOMBSTONE))
        next_cursor = pagination_url(xml_link(channel, "next"), cursor)
        return self.make_page(items, next_cursor)

    def xml_entry(self, entry, cursor):
        from .collector import clean

        link = xml_link(entry, "alternate")
        if not link:
            guid = entry.find("{*}guid")
            if guid is not None and guid.get("isPermaLink", "true") != "false":
                link = web_url(guid.text)
        url = web_url(link, cursor)
        title = clean(xml_text(entry, "title"))
        if not url or not title:
            return None
        body, incomplete = self.xml_body(entry, url)
        timestamp = xml_text(entry, "pubDate", "published", "date", "updated")
        return Collected(
            Publication(
                source=self.cfg["name"],
                url=url,
                title=title,
                body=body,
                published=publication_date(timestamp),
                case_ref=xml_text(entry, "case_ref"),
            ),
            incomplete=incomplete,
        )

    def tombstone(self, entry, cursor):
        url = web_url(xml_link(entry, "alternate"), cursor) or web_url(entry.get("ref"))
        if not url:
            return None
        return Collected(
            Publication(
                source=self.cfg["name"],
                url=url,
                title="Публикация отозвана",
                published=publication_date(entry.get("when")),
            ),
            retracted=True,
        )

    def xml_body(self, entry, url):
        from .collector import clean

        fallback = clean(xml_text(entry, "full-text", "encoded", "content", "description", "summary"))
        return self.full_body(url, fallback)

    def full_body(self, url, fallback):
        if (
            not self.cfg.get("full_text")
            or urlsplit(url).hostname != urlsplit(self.cfg["url"]).hostname
        ):
            return fallback, False
        try:
            raw, encoding = self.download(url)
            article = self.article_body(raw.decode(encoding, "replace"))
        except (OSError, IncompleteRead, ValueError, LookupError) as exc:
            logger.debug("Доступен только текст ленты %s: %s", url, exc)
            return fallback, True
        return (article, False) if article else (fallback, True)

    def article_body(self, html):
        from .collector import clean

        return clean(html, article=True)

    def json_page(self, document, cursor):
        if isinstance(document, dict):
            entries = document.get("items")
            next_cursor = pagination_url(document.get("next_url"), cursor)
        else:
            entries = document
            next_cursor = None
        if not isinstance(entries, list):
            raise ValueError("JSON feed items must be an array")
        return self.make_page([self.json_entry(entry, cursor) for entry in entries], next_cursor)

    def json_entry(self, entry, cursor):
        from .collector import clean

        if not isinstance(entry, dict):
            return None
        url = web_url(entry.get("url") or entry.get("external_url"), cursor)
        retracted = entry.get("retracted") is True
        title = text_value(entry.get("title")) or ("Публикация отозвана" if retracted else "")
        if not url or not title:
            return None
        body = text_value(entry.get("body") or entry.get("content_text"))
        body = (
            body or clean(text_value(entry.get("content_html"))) or text_value(entry.get("summary"))
        )
        if not retracted:
            body, incomplete = self.full_body(url, body)
        else:
            incomplete = False
        return Collected(
            Publication(
                source=self.cfg["name"],
                url=url,
                title=title,
                body=body,
                published=publication_date(entry.get("published") or entry.get("date_published")),
                case_ref=text_value(entry.get("case_ref")),
            ),
            retracted=retracted,
            incomplete=incomplete,
            replaces_url=web_url(entry.get("replaces_url"), cursor),
        )

    @staticmethod
    def make_page(items, next_cursor=None, success_cursor=None):
        valid = [item for item in items if item is not None]
        return Page(
            items=valid,
            next_cursor=next_cursor,
            skipped=len(items) - len(valid),
            warnings=sum(item.incomplete for item in valid),
            success_cursor=success_cursor,
        )


class RbcAdapter(FeedAdapter):
    def xml_body(self, entry, url):
        from .collector import clean

        embedded = clean(xml_text(entry, "full-text"))
        return (embedded, False) if embedded else super().xml_body(entry, url)


class RiaAdapter(FeedAdapter):
    def article_body(self, html):
        from .collector import ria_text

        return ria_text(html)


class RegionalAdapter(FeedAdapter):
    """Regional publisher RSS, including E1 and 63.ru."""

    def xml_body(self, entry, url):
        from .collector import clean

        summary = clean(xml_text(entry, "description", "summary"))
        return self.full_body(url, summary) if summary else super().xml_body(entry, url)


def text_value(value):
    if isinstance(value, str):
        return " ".join(value.split())
    if type(value) is int:
        return str(value)
    return ""


class VacanciesAdapter(FeedAdapter):
    """Работа России open-data API. Offsets count pages starting at zero."""

    @staticmethod
    def query(url):
        return dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))

    @staticmethod
    def with_query(url, query):
        return urlsplit(url)._replace(query=urlencode(query)).geturl()

    def auto_window(self):
        query = self.query(self.cfg["url"])
        return "modifiedFrom" not in query and "modifiedTo" not in query

    def start_cursor(self, saved: str | None = None) -> str:
        url = super().start_cursor(saved)
        query = self.query(url)
        if not self.auto_window() or "modifiedTo" in query:
            return url
        now = datetime.now(timezone.utc).replace(microsecond=0)
        start = now - timedelta(hours=self.cfg.get("lookback_hours", 24))
        query.setdefault("modifiedFrom", start.isoformat().replace("+00:00", "Z"))
        query["modifiedTo"] = now.isoformat().replace("+00:00", "Z")
        return self.with_query(url, query)

    def page(self, cursor: str) -> Page:
        document = json.loads(self.download(cursor)[0])
        if str(document.get("status")) != "200":
            raise ValueError("API «Работа России» вернул ошибку")
        query = self.query(cursor)
        offset = int(query.get("offset", 0))
        limit = int(document["meta"].get("limit", query.get("limit", 100)))
        total = int(document["meta"]["total"])
        if offset < 0 or limit <= 0 or total < 0:
            raise ValueError("Некорректные параметры пагинации API «Работа России»")
        entries = document["results"].get("vacancies", [])
        if not isinstance(entries, list) or (not entries and offset * limit < total):
            raise ValueError("API «Работа России» вернул некорректный список вакансий")
        items = [self.vacancy(entry) for entry in entries]
        if entries and (offset + 1) * limit < total:
            query.update(offset=offset + 1, limit=limit)
            return self.make_page(items, next_cursor=self.with_query(cursor, query))
        return self.make_page(items, success_cursor=self.success_cursor(query))

    def success_cursor(self, query):
        if not self.auto_window() or "modifiedTo" not in query:
            return None
        end = datetime.fromisoformat(query["modifiedTo"])
        start = end - timedelta(minutes=10)
        url = self.cfg["url"]
        next_query = self.query(url)
        next_query["modifiedFrom"] = start.isoformat().replace("+00:00", "Z")
        return self.with_query(url, next_query)

    def vacancy(self, record):
        from .collector import clean

        vacancy = record.get("vacancy") if isinstance(record, dict) else None
        if not isinstance(vacancy, dict):
            return None
        url = web_url(vacancy.get("vac_url"))
        name = text_value(vacancy.get("job-name"))
        if not url or not name:
            return None
        company = vacancy.get("company")
        company = company if isinstance(company, dict) else {}
        region = vacancy.get("region")
        region = region if isinstance(region, dict) else {}
        employer = text_value(company.get("name"))
        title = f"{employer}: вакансия «{name}»" if employer else f"Вакансия «{name}»"
        body = [title]
        for label, value in (
            ("ИНН работодателя", company.get("inn")),
            ("Регион", region.get("name")),
            ("Число рабочих мест", vacancy.get("work_places")),
            ("Оплата", vacancy.get("salary")),
            ("Обязанности", vacancy.get("duty")),
        ):
            if value := clean(text_value(value)):
                body.append(f"{label}: {value}")
        created = text_value(vacancy.get("creation-date"))
        if len(created) == 10:
            created += "T00:00:00Z"
        vacancy_id = text_value(vacancy.get("id"))
        return Collected(
            Publication(
                source=self.cfg["name"],
                url=url,
                title=title,
                body=". ".join(body),
                published=publication_date(created) or publication_date(vacancy.get("date_modify")),
                case_ref=f"vacancy-{vacancy_id}" if vacancy_id else "",
            )
        )
