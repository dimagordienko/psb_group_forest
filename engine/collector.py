"""Входные адаптеры. URL служит ключом публикации."""

import logging
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlparse
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)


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


def download(url):
    if urlparse(url).scheme not in ("http", "https"):
        raise ValueError("Ожидается HTTP(S)")
    with urlopen(
        Request(url, headers={"User-Agent": "SME-monitor/0.1"}), timeout=12
    ) as r:
        raw = r.read(4_000_001)
        if len(raw) > 4_000_000:
            raise ValueError("Ответ больше 4 МБ")
        return raw, r.headers.get_content_charset() or "utf-8"


def save(db, item):
    from .contracts import Publication

    item = Publication.model_validate(item).model_dump()
    db.execute(
        """INSERT INTO news(source,url,title,body,published,case_ref)
                  VALUES(%(source)s,%(url)s,%(title)s,%(body)s,%(published)s,%(case_ref)s)
                  ON CONFLICT(url) DO NOTHING""",
        item,
    )


def feed(db, cfg):
    root = ET.fromstring(download(cfg["url"])[0])
    entries = root.findall(".//item") + root.findall("{*}entry")
    stats = {"source": cfg["name"], "received": len(entries), "duplicates": 0}
    for item in entries:
        link = item.find("{*}link")
        if link is None:
            continue
        url = (link.get("href") or link.text or "").strip()
        if not url:
            continue
        if db.execute("SELECT 1 FROM news WHERE url=%s", (url,)).fetchone():
            stats["duplicates"] += 1
            continue

        def field(*names, item=item):
            return next((v for n in names if (v := item.findtext("{*}" + n))), "")

        body = clean(field("full-text", "encoded", "content", "description", "summary"))
        if (
            cfg.get("full_text")
            and urlparse(url).hostname == urlparse(cfg["url"]).hostname
        ):
            try:
                raw, encoding = download(url)
                body = clean(raw.decode(encoding, "replace"), True) or body
            except Exception:
                logger.warning("Доступен только текст ленты %s", url, exc_info=True)
        title = field("title").strip()
        if title:
            save(
                db,
                {
                    "source": cfg["name"],
                    "url": url,
                    "title": title,
                    "body": body,
                    "published": field("pubDate", "published", "updated", "date"),
                },
            )
    return stats
