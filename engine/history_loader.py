"""Download a bounded sample of public RBC search results for historical replay."""

import argparse
import hashlib
import json
import logging
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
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
            if not isinstance(entry, dict):
                continue
            timestamp, title, url = (
                entry.get(field) for field in ("publish_date", "title", "fronturl")
            )
            if not all(isinstance(value, str) for value in (timestamp, title, url)):
                continue
            title = clean(title)
            stamp = parse_stamp(timestamp.replace("UTC", "+00:00"))
            try:
                address = urlsplit(url)
            except ValueError:
                continue
            host = address.hostname or ""
            if (
                not stamp
                or stamp.astimezone(MOSCOW).date() != day
                or entry.get("is_paywall")
                or not title
                or address.scheme != "https"
                or address.username
                or address.password
                or not (host == "rbc.ru" or host.endswith(".rbc.ru"))
            ):
                continue
            body = entry.get("body")
            candidates[url] = Publication(
                source="rbc",
                url=url,
                title=title,
                body=clean(body) if isinstance(body, str) else "",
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


def refresh(start, end, queries, limit, output, *, workers=1):
    output.parent.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(json.dumps([queries, limit]).encode()).hexdigest()[:12]
    checkpoints = output.parent / "rbc-history-cache" / key
    checkpoints.mkdir(parents=True, exist_ok=True)
    publications = {}
    failures = 0
    days = (end - start).days + 1

    def load_day(day):
        checkpoint = checkpoints / f"{day.isoformat()}.json"
        if checkpoint.exists():
            return json.loads(checkpoint.read_text(encoding="utf8"))
        batch = [article(item).model_dump() for item in search_day(day, queries, limit)]
        write_json(checkpoint, batch)
        return batch

    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {
            pool.submit(load_day, start + timedelta(days=i)): i for i in range(days)
        }
        for done, job in enumerate(as_completed(jobs), 1):
            day = start + timedelta(days=jobs[job])
            try:
                batch = job.result()
            except (OSError, ValueError, TypeError, KeyError) as exc:
                logger.error("Не удалось загрузить %s (%s)", day, type(exc).__name__)
                failures += 1
            else:
                publications.update((item["url"], item) for item in batch)
            if done % 10 == 0 or done == days:
                ordered = sorted(
                    publications.values(),
                    key=lambda item: (item["published"], item["url"]),
                )
                write_json(output, ordered)
                logger.info(
                    "Дней обработано %s/%s · публикаций %s · ошибок по дням %s",
                    done,
                    days,
                    len(ordered),
                    failures,
                )
    return int(failures > 0)


def replay(start, end, output, *, fresh=False):
    data = output.read_bytes()
    if not json.loads(data):
        logger.warning("Для прогона нет публикаций")
        return 0
    root = Path(__file__).resolve().parents[1]
    key = hashlib.sha256(data).hexdigest()[:10]
    if fresh:
        key += "-" + datetime.now(MOSCOW).strftime("%Y%m%d%H%M%S%f")
    folder = root / "runtime" / f"rbc-history-{start}_{end}-{key}"
    folder.mkdir(parents=True, exist_ok=True)
    if (folder / "ranking.json").is_file():
        logger.info("Прогон уже доступен в панели: %s", folder.name)
        return 0
    # Keep the original timestamps. The replay's age window covers the selected dates.
    age = (datetime.now(MOSCOW).date() - start).days + 1
    settings = folder / "settings.json"
    write_json(settings, {"feeds": [], "max_age_days": age})
    result = subprocess.run(
        [
            sys.executable,
            str(root / "main.py"),
            "once",
            "--input",
            str(output.resolve()),
            "--settings",
            str(settings),
            "--out",
            str(folder),
        ],
        cwd=root,
        env={**os.environ, "LLM_URL": ""},
        check=False,
    )
    return result.returncode


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--from", dest="start", type=date.fromisoformat)
    cli.add_argument("--to", dest="end", type=date.fromisoformat)
    cli.add_argument(
        "--days", type=int, help="Сколько последних дней загрузить, включая сегодня"
    )
    cli.add_argument("--year", type=int, help="Календарный год")
    cli.add_argument(
        "--replay", action="store_true", help="Показать результат в архивной вкладке"
    )
    cli.add_argument(
        "--reprocess",
        action="store_true",
        help="Повторить разбор сохранённого JSON в новой схеме без скачивания",
    )
    cli.add_argument("--query", action="append")
    cli.add_argument("--per-query", type=int, default=3)
    cli.add_argument(
        "--out", type=Path, default=Path("runtime/rbc-history/publications.json")
    )
    args = cli.parse_args()
    today = datetime.now(MOSCOW).date()
    start, end = args.start, args.end
    if (
        sum(
            (
                args.days is not None,
                args.year is not None,
                start is not None or end is not None,
            )
        )
        > 1
    ):
        cli.error(
            "Используйте только один способ задать период: --days, --year или --from и --to"
        )
    if args.year is not None:
        if not 1 <= args.year <= today.year:
            cli.error("Укажите прошедший или текущий год")
        start, end = date(args.year, 1, 1), min(date(args.year, 12, 31), today)
    elif start is None and end is None:
        days = args.days if args.days is not None else 365
        if not 1 <= days <= 366:
            cli.error("--days должен быть от 1 до 366")
        start, end = today - timedelta(days=days - 1), today
    if start is None or end is None or not 0 <= (end - start).days < 366 or end > today:
        cli.error(
            "Укажите --from и --to в формате ГГГГ-ММ-ДД, до 366 дней без будущих дат"
        )
    if not 1 <= args.per_query <= 20:
        cli.error("--per-query должен быть от 1 до 20")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if args.reprocess:
        if not args.out.is_file():
            cli.error("Нет сохранённой выборки --out")
        return replay(start, end, args.out, fresh=True)
    result = refresh(
        start, end, args.query or DEFAULT_QUERIES, args.per_query, args.out, workers=6
    )
    if result == 0 and args.replay:
        return replay(start, end, args.out)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
