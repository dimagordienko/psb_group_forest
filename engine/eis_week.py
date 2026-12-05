"""Load a week of published 44-FZ contracts and optionally replay it."""

import argparse
import hashlib
import json
import logging
import os
import subprocess
import sys
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlencode

from .collector import date as source_date
from .collector import download
from .history_loader import MOSCOW, write_json
from .mapper import valid_inn
from .registry_exports import EisAdapter

ROOT = Path(__file__).resolve().parents[1]
logger = logging.getLogger(__name__)


PAGE_SIZE = 100


def contract_page(request, start, end, region, offset, token):
    host = "v2.gosplan.info" if token else "v2test.gosplan.info"
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    params = {
        "region": region,
        "limit": PAGE_SIZE,
        "skip": offset,
        "sort": "published_at_asc",
        "published_after": start.isoformat(),
        "published_before": end.isoformat(),
    }
    raw, _ = request(
        f"https://{host}/fz44/contracts?{urlencode(params)}", headers=headers
    )
    batch = json.loads(raw, parse_float=Decimal)
    if not isinstance(batch, list) or len(batch) > PAGE_SIZE:
        raise ValueError("Invalid Gosplan contracts page")
    return batch


def fetch(start, end, region, pages):
    token = os.environ.get("GOSPLAN_API_KEY")
    lower = datetime.combine(start, time.min, MOSCOW)
    upper = datetime.combine(end, time.max, MOSCOW)
    records = []
    for index in range(pages):
        batch = contract_page(download, lower, upper, region, PAGE_SIZE * index, token)
        records.extend(batch)
        if len(batch) < PAGE_SIZE:
            return records, False
    return records, True


def publications(records, start, end, label):
    adapter = EisAdapter({"name": label, "directory": "."}, download)
    selected, skipped, seen = {}, 0, set()
    for entry in records:
        if not isinstance(entry, dict):
            skipped += 1
            continue
        stamp = source_date(entry.get("published_at"))
        if not stamp or not start <= stamp.astimezone(MOSCOW).date() <= end:
            skipped += 1
            continue
        number = entry.get("reg_num")
        if (
            not isinstance(number, str)
            or not number.isascii()
            or not number.isdecimal()
        ):
            skipped += 1
            continue
        if number in seen:
            continue
        suppliers = entry.get("suppliers")
        if (
            entry.get("stage") not in {"E", "EC"}
            or entry.get("currency_code") not in {"643", "RUB"}
            or not isinstance(suppliers, list)
            or len(suppliers) != 1
            or not isinstance(suppliers[0], str)
            or not valid_inn(suppliers[0])
            or isinstance(entry.get("price"), bool)
        ):
            skipped += 1
            continue
        try:
            item = adapter.result(
                {
                    "stage": "contract",
                    "published": stamp.isoformat(),
                    "contract_number": number,
                    "supplier_name": "Поставщик",
                    "supplier_inn": suppliers[0],
                    "price": entry["price"],
                    "currency": "RUB",
                }
            )
        except (ValueError, KeyError, ArithmeticError):
            skipped += 1
            continue
        seen.add(number)
        selected[number] = item.publication.model_dump()
    return list(selected.values()), skipped


def replay(output, start, end, label, trusted, *, coverage=None):
    # Keep old snapshots available after the change to exact kopeck handling.
    key = hashlib.sha256(b"contract-v2" + output.read_bytes() + str(trusted).encode()).hexdigest()[:10]
    period = "month" if coverage is not None else "week"
    folder = ROOT / "runtime" / f"eis-{period}-{start}_{end}-{key}"
    folder.mkdir(parents=True, exist_ok=True)
    if coverage is not None:
        write_json(folder / "coverage.json", coverage)
    if (folder / "ranking.json").exists():
        logger.info("Прогон уже доступен: %s", folder.name)
        return 0
    settings = folder / "settings.json"
    age = (datetime.now(MOSCOW).date() - start).days + 1
    write_json(
        settings,
        {
            "feeds": [],
            "trusted_sources": [label] if trusted else [],
            "max_age_days": age,
        },
    )
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "main.py"),
            "once",
            "--input",
            str(output.resolve()),
            "--settings",
            str(settings),
            "--out",
            str(folder),
        ],
        env={**os.environ, "LLM_URL": ""},
        cwd=ROOT,
        check=False,
    )
    return result.returncode


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "--region", default="50", help="Код региона заказчика (по умолчанию 50)"
    )
    cli.add_argument(
        "--end", type=date.fromisoformat, help="Последний день недели, ГГГГ-ММ-ДД"
    )
    cli.add_argument(
        "--pages", type=int, default=5, help="Максимум страниц по 100 контрактов"
    )
    cli.add_argument("--input", type=Path, help="Локальный JSON-массив ContractIndex")
    cli.add_argument(
        "--trust-input",
        action="store_true",
        help="Разрешить доверие к проверенному файлу только для демо",
    )
    cli.add_argument(
        "--out", type=Path, default=Path("runtime/eis-week/publications.json")
    )
    cli.add_argument("--replay", action="store_true")
    args = cli.parse_args()
    today = datetime.now(MOSCOW).date()
    end = args.end or today
    if end > today or end < date(2024, 1, 7) or not 1 <= args.pages <= 50:
        cli.error("Укажите допустимую дату и от 1 до 50 страниц")
    if (
        len(args.region) != 2
        or not args.region.isascii()
        or not args.region.isdecimal()
    ):
        cli.error("--region должен содержать две цифры")
    if args.trust_input and not args.input:
        cli.error("--trust-input применяется только вместе с --input")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    start = end - timedelta(days=6)
    try:
        if args.input:
            records = json.loads(
                args.input.read_text(encoding="utf-8-sig"), parse_float=Decimal
            )
            bounded = False
        else:
            records, bounded = fetch(start, end, args.region, args.pages)
        if not isinstance(records, list):
            raise TypeError("Ожидается JSON-массив контрактов")
        label = "eis-file" if args.input else (
            "eis-gosplan" if os.getenv("GOSPLAN_API_KEY") else "eis-gosplan-test"
        )
        items, skipped = publications(records, start, end, label)
    except URLError as exc:
        status = getattr(exc, "code", "сеть или TLS")
        logger.error(
            "ГосПлан недоступен (%s). Можно загрузить проверенный файл через --input.",
            status,
        )
        return 1
    except (OSError, ValueError, TypeError) as exc:
        logger.error("Не удалось прочитать данные контрактов: %s", type(exc).__name__)
        return 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    write_json(args.out, items)
    write_json(
        args.out.with_name(args.out.stem + "-download.json"),
        {
            "start": str(start),
            "end": str(end),
            "source": label,
            "received": len(records),
            "imported": len(items),
            "skipped": skipped,
            "duplicates": len(records) - len(items) - skipped,
            "page_limit_reached": bounded,
        },
    )
    logger.info(
        "%s — %s: получено %s, подготовлено %s, пропущено %s",
        start,
        end,
        len(records),
        len(items),
        skipped,
    )
    if bounded:
        logger.warning("Достигнут лимит страниц. Результат представляет выборку.")
    if not items:
        logger.warning("Подходящих контрактов для прогона нет")
    elif args.replay:
        return replay(args.out, start, end, label, label == "eis-gosplan" or args.trust_input)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
