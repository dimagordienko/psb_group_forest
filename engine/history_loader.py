"""Download a bounded sample of public RBC search results for historical replay."""

import argparse
import hashlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from .collector import clean, download
from .collector import date as parse_stamp
from .contracts import Publication

SEARCH = "https://www.rbc.ru/search/ajax/"
MOSCOW = timezone(timedelta(hours=3))
DEFAULT_QUERIES = ("заключил контракт", "выиграл тендер")
logger = logging.getLogger(__name__)


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf8"
    )
    temporary.replace(path)


def search_day(day, queries, limit):
    params_date = {
        "dateFrom": day.strftime("%d.%m.%Y"),
        "dateTo": day.strftime("%d.%m.%Y"),
    }
    candidates = {}
    for query in queries:
        raw, _ = download(f"{SEARCH}?{urlencode(dict(params_date, query=query))}")
        document = json.loads(raw)
        entries = document["items"]
        if not isinstance(entries, list):
            raise TypeError("Ожидается список результатов поиска РБК")
        selected = 0
        for entry in entries:
            stamp = parse_stamp(
                (entry.get("publish_date") or "").replace("UTC", "+00:00")
            )
            url = entry.get("fronturl") or ""
            address = urlsplit(url)
            host = address.hostname or ""
            if (
                not stamp
                or stamp.astimezone(MOSCOW).date() != day
                or entry.get("is_paywall")
                or not entry.get("title")
                or address.scheme != "https"
                or address.username
                or address.password
                or not (host == "rbc.ru" or host.endswith(".rbc.ru"))
            ):
                continue
            candidates[url] = Publication(
                source="rbc",
                url=url,
                title=clean(entry["title"]),
                body=clean(entry.get("body") or ""),
                published=stamp.isoformat(),
            )
            selected += 1
            if selected == limit:
                break
    return list(candidates.values())


def article(item):
    try:
        raw, encoding = download(item.url)
        text = clean(raw.decode(encoding, "replace"), article=True)
        if text:
            return item.model_copy(update={"body": text})
    except (OSError, ValueError, LookupError) as exc:
        logger.warning(
            "Доступен только текст поиска для %s (%s)", item.url, type(exc).__name__
        )
    return item


def refresh(start, end, queries, limit, output):
    output.parent.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(json.dumps([queries, limit]).encode()).hexdigest()[:12]
    checkpoints = output.parent / "rbc-history-cache" / key
    checkpoints.mkdir(parents=True, exist_ok=True)
    publications = {}
    failures = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        for offset in range((end - start).days + 1):
            day = start + timedelta(days=offset)
            checkpoint = checkpoints / f"{day.isoformat()}.json"
            if checkpoint.exists():
                batch = json.loads(checkpoint.read_text(encoding="utf8"))
            else:
                try:
                    batch = [
                        item.model_dump()
                        for item in pool.map(article, search_day(day, queries, limit))
                    ]
                    write_json(checkpoint, batch)
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    logger.error(
                        "Не удалось загрузить %s (%s)", day, type(exc).__name__
                    )
                    failures += 1
                    continue
            publications.update((item["url"], item) for item in batch)
            write_json(output, list(publications.values()))
            logger.info("%s: %s записей, всего %s", day, len(batch), len(publications))
    return int(failures > 0)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--from", dest="start", type=date.fromisoformat, required=True)
    cli.add_argument("--to", dest="end", type=date.fromisoformat, required=True)
    cli.add_argument("--query", action="append")
    cli.add_argument("--per-query", type=int, default=3)
    cli.add_argument("--out", type=Path, default=Path("runtime/rbc-history.json"))
    args = cli.parse_args()
    today = datetime.now(MOSCOW).date()
    if not 0 <= (args.end - args.start).days < 31 or args.end > today:
        cli.error("Укажите период до 31 дня без будущих дат")
    if not 1 <= args.per_query <= 20:
        cli.error("--per-query должен быть от 1 до 20")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    return refresh(
        args.start, args.end, args.query or DEFAULT_QUERIES, args.per_query, args.out
    )


if __name__ == "__main__":
    raise SystemExit(main())
