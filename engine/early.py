"""Sector watch with optional ingestion of public discussions into live."""

import argparse
import csv
import json
import logging
import re
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

import psycopg

from . import chats, regional, ru_sources
from .collector import clean, date, urlopen
from .mapper import valid_inn
from .registry_update import active_registry
from .scheduler import connect
from .scoring import rank_companies

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "runtime" / "early.json"
UTC = timezone.utc
# Each link is a hypothesis about suppliers, with a question for verification.
SECTORS = [
    (
        "Электромонтаж и кабельные системы",
        ["CU-M1"],
        ["43.21", "27.32", "27.12"],
        r"\b(?:цод|дата.?центр|кабел|электромонтаж|подстанци|data.cent(?:er|re)|substation|cabling)",
        "Есть ли новые заказы на подключение мощностей и закупку кабеля? Уточнить сроки оплаты перед обсуждением оборотного финансирования.",
    ),
    (
        "Энергоэффективность и отопление",
        ["FUEL-DT", "MOEX-DTL"],
        ["43.22", "28.25"],
        r"теплов\w* насос|котельн|теплоизоляц|heat pump|hvac|boiler",
        "Подтвердить заказы на модернизацию отопления. При закупке оборудования обсудить лизинг.",
    ),
    (
        "Сервис коммерческого транспорта",
        ["FUEL-DT", "FUEL-AI92", "FUEL-AI95", "MOEX-AI92", "MOEX-AI95", "MOEX-DTL"],
        ["45.20"],
        r"автопарк|грузовик|ремонт машин|fleet|trucking|truck repair",
        "Уточнить загрузку ремонта и потребность в запасных частях. Дорогое топливо может сократить пробег.",
    ),
    (
        "Сельхозтехника",
        ["MOEX-WHEAT"],
        ["28.30", "46.61"],
        r"сельхозтех|трактор|комбайн|зерноубор|tractor|harvester|farm equipment",
        "Проверить предзаказы и сезон поставки техники до обсуждения лизинга.",
    ),
    (
        "Металлоконструкции и обработка металла",
        ["STEEL", "AL-AD1N"],
        ["25.11", "25.62", "25.61"],
        r"алюминиев|металлоконструкц|металлообработ|свароч|сварк|арматур|металлопрокат|профнастил|листов\w+ стал|лазерн\w* резк|станк\w* с чпу",
        "Есть ли подтверждённые заказы и фиксация цены стали? Проверить потребность в оборотных средствах.",
    ),
    (
        "Пластмассы и упаковка",
        ["POLY"],
        ["22.21", "22.22", "22.29"],
        r"полимер|полиэтилен|полипропилен|экструзи|лить[её] под давлением|пластмасс|упаковк",
        "Как изменились партии сырья, загрузка линии и условия оплаты?",
    ),
    (
        "Композиты и электроизоляция",
        ["COMP"],
        ["23.14", "22.29", "27.90"],
        r"композит|стеклоткан|стеклопласт|стеклотекстолит|эпоксид|углеволок|препрег",
        "Уточнить марку, объём заказа и стоимость оснастки. Проверить направление бизнеса по продукции.",
    ),
    (
        "Ювелирные мастерские",
        ["CBR-1", "CBR-2", "CBR-3", "CBR-4"],
        ["32.12"],
        r"ювелир|драгметалл|серебрян\w+ издел",
        "Уточнить заказы и объём закупки металла. Рост затрат может снижать маржу.",
    ),
    (
        "Кондитерские производства",
        ["MOEX-SUGAR"],
        ["10.71", "10.72", "10.82"],
        r"кондитер|пекарн|производств\w* сладост",
        "Проверить объёмы заказов, цены сырья и возможность пересмотра отпускной цены.",
    ),
]
ACTION = re.compile(
    r"заказ\w* (?:стало больше|раст|увелич)|нов\w+ заказ|нанима|набираем|расширя|закупаем|запускаем|строим|открываем|взяли заказ|получили заказ|увеличили выпуск|ищем поставщика|добавили смену|new orders|more orders|hiring|expanding|we (?:ordered|bought|are building|are opening)",
    re.IGNORECASE,
)
DETAIL = re.compile(r"\d|у нас|на нашем|в нашей|мы |our |we ", re.IGNORECASE)
NEGATIVE = re.compile(
    r"отмен|сокращ|нет заказ|не (?:расшир|нанима|строим|планируем)|layoff|cancel|\bnot\b|no orders|hiring freeze",
    re.IGNORECASE,
)


def read(url, headers=None):
    request = Request(
        url, headers={"User-Agent": "Mozilla/5.0 SME-monitor/1.0", **(headers or {})}
    )
    try:
        return read_response(request)
    except HTTPError as exc:
        exc.close()
        if exc.code not in (502, 503, 504):
            raise
    except (OSError, HTTPException):
        pass
    time.sleep(2)
    return read_response(request)


def read_response(request):
    with urlopen(request, timeout=10) as response:
        raw = response.read(6_000_001)
    if len(raw) > 6_000_000:
        raise ValueError("response too large")
    return raw


def habr_list(hub):
    url = f"https://habr.com/ru/rss/hubs/{hub}/articles/?fl=ru"
    for item in ET.fromstring(read(url)).findall(".//item")[:10]:
        match = re.search(r"/(?:articles|news)/(\d+)/", item.findtext("link", ""))
        if match:
            yield ("habr", match[1], item.findtext("title", ""))


def comments(key):
    url = f"https://habr.com/kek/v2/articles/{key}/comments/?fl=ru&hl=ru"
    for row in json.loads(read(url))["comments"].values():
        if row.get("status") == "published" and not row.get("isSuspended"):
            yield row["timePublished"], row["message"], str(row["id"])


def thread(site, key, title, rows, now):
    link = f"https://habr.com/ru/articles/{key}/comments/" if site == "habr" else key
    counts = Counter()
    hints = []
    seen = set()
    relevant = any(
        re.search(pattern, title or "", re.IGNORECASE)
        for _, _, _, pattern, _ in SECTORS
    )
    for stamp, raw, ident in rows:
        when = date(stamp)
        if not when or not now - timedelta(days=7) <= when <= now or ident in seen:
            continue
        seen.add(ident)
        age = (now - when).total_seconds() / 86400
        counts["week"] += 1
        if age < 2:
            counts["recent"] += 1
        elif age < 4:
            counts["previous"] += 1
        raw = re.sub(
            r"<blockquote\b.*?</blockquote>", " ", raw, flags=re.IGNORECASE | re.DOTALL
        )
        text = " ".join(clean(raw).split())
        relevant = relevant or any(
            re.search(pattern, text, re.IGNORECASE) for _, _, _, pattern, _ in SECTORS
        )
        if len(text) < 80:
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            if (
                not ACTION.search(sentence)
                or not DETAIL.search(sentence)
                or NEGATIVE.search(sentence)
            ):
                continue
            for name, _, _, pattern, _ in SECTORS:
                if re.search(pattern, sentence, re.IGNORECASE):
                    href = chats.message_url(site, key, ident)
                    excerpt = re.sub(
                        r"[\w.+-]+@[\w.-]+|\+?\d[\d ()-]{9,}\d", "[скрыто]", sentence
                    )
                    hints.append(
                        {
                            "sector": name,
                            "text": excerpt[:400],
                            "url": href,
                            "date": when.isoformat(),
                        }
                    )
    if (
        not relevant
        or counts["week"] < 10
        or counts["recent"] < 3
        or counts["recent"] <= counts["previous"]
    ):
        return None
    return {
        "title": title,
        "url": link,
        "site": site,
        "week": counts["week"],
        "recent": counts["recent"],
        "previous": counts["previous"],
        "hints": hints,
    }


def signals(markets, threads):
    result = []
    for name, symbols, codes, _, question in SECTORS:
        related = [
            m
            for m in markets
            if any(
                m["symbol"] == key or m["symbol"].startswith(key + "-")
                for key in symbols
            )
        ]
        moves = [
            m
            for m in related
            if m["fresh"] and m.get("eligible", True) and m["change"] >= 3
        ]
        evidence = []
        seen = set()
        for discussion in threads:
            for hint in discussion["hints"]:
                key = hint["text"].casefold()
                if hint["sector"] == name and key not in seen:
                    evidence.append(dict(hint, thread=discussion["url"]))
                    seen.add(key)
                    break
        if not moves and not evidence:
            continue
        bonus = min(10, 4 + 2 * len(evidence)) if moves and evidence else 0
        result.append(
            {
                "name": name,
                "codes": codes,
                "markets": moves,
                "context": [m for m in related if m not in moves],
                "evidence": evidence,
                "bonus": bonus,
                "question": question,
            }
        )
    return sorted(result, key=lambda x: -x["bonus"])


def boost(code, sectors):
    return max(
        (
            s["bonus"]
            for s in sectors
            for prefix in s["codes"]
            if code == prefix or code.startswith(prefix + ".")
        ),
        default=0,
    )


def ranking(db, sectors, now):
    rows = db.execute("""WITH sales AS (
        SELECT DISTINCT event_id,inn,company,region,okved FROM stream
        WHERE active=1 AND kind='sale'
    ) SELECT e.id,e.status,e.event_type,e.amount_rub,e.quote,e.warning,
        n.case_ref,n.url,n.published,
        json_agg(json_build_object('inn',s.inn,'name',s.company,'region',s.region,
                 'okved',s.okved)) AS approved
        FROM events e JOIN news n ON n.id=e.news_id JOIN sales s ON s.event_id=e.id
        WHERE e.status='validated' GROUP BY e.id,n.id ORDER BY e.id""").fetchall()
    codes = {c["inn"]: c["okved"] or "" for row in rows for c in row["approved"]}
    result = []
    for company in rank_companies(rows, top_n=len(codes) + len(rows), now=now):
        if company["inn"] not in codes:
            continue
        code = codes[company["inn"]]
        bonus = boost(code, sectors)
        result.append(
            {
                "inn": company["inn"],
                "company": company["company"],
                "okved": code,
                "base": company["score"],
                "bonus": bonus,
                "score": round(company["score"] + bonus, 3),
            }
        )
    return sorted(result, key=lambda x: (-x["score"], x["inn"]))[:100]


def prospects(path, sectors):
    groups = {s["name"]: [] for s in sectors if s["bonus"]}
    if not groups:
        return groups
    with path.open(encoding="utf-8-sig", newline="") as file:
        for row in csv.DictReader(file):
            if row["active"] != "1" or len(row["inn"]) != 10:
                continue
            for sector in sectors:
                group = groups.get(sector["name"])
                if (
                    group is not None
                    and len(group) < 10
                    and boost(row["okved"], [sector])
                    and valid_inn(row["inn"])
                ):
                    group.append(
                        {k: row[k] for k in ("inn", "name", "region", "okved")}
                    )
            if all(len(g) == 10 for g in groups.values()):
                break
    return groups


def run(now, *, publish_chats=False):
    errors = []

    def attempt(label, fn, *args):
        try:
            return fn(*args)
        except (
            OSError,
            HTTPException,
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
            ET.ParseError,
            psycopg.Error,
        ) as exc:
            errors.append(f"{label} — {type(exc).__name__} {getattr(exc, 'code', '')}")
            logging.getLogger(__name__).warning("%s: %s", label, exc)
            return None

    previous = json.loads(OUT.read_text(encoding="utf8")) if OUT.exists() else {}
    history = previous.get("history", {})
    today = now.astimezone(timezone(timedelta(hours=3))).date()
    last_prices = date(previous.get("prices_at") or "")
    if (
        previous.get("market_schema")==2
        and last_prices
        and timedelta(0) <= now - last_prices < timedelta(minutes=30)
        and last_prices.astimezone(timezone(timedelta(hours=3))).date() == today
    ):
        markets = previous["markets"]
        prices_at = previous["prices_at"]
        errors.extend(previous.get("price_errors", []))
    else:
        markets = ru_sources.load_prices(read, today, history, attempt)
        prices_at = now.isoformat()
    price_errors = list(errors)
    candidates = []
    for hub in (
        "electronics",
        "energy",
        "datacenter",
        "engineering_systems",
        "industrial_control_system",
        "transport",
    ):
        candidates.extend(attempt(hub, lambda hub=hub: list(habr_list(hub))) or [])
    for site in ru_sources.FORUMS:
        candidates.extend(attempt(site, ru_sources.topics, site, read) or [])
    candidates.extend(attempt("Клерк", ru_sources.klerk_topics, read) or [])
    plastic = attempt("ПластЭксперт", ru_sources.plastic_threads, read) or {}
    candidates.extend(
        ("ПластЭксперт", rows[0][2], title) for title, rows in plastic.items()
    )
    candidates = list({(s, k): (s, k, t) for s, k, t in candidates}.values())

    volumes = {}
    messages = {}

    def inspect(item):
        site, key, title = item
        if site in ru_sources.FORUMS:
            rows = attempt(site + "/" + key, ru_sources.posts, key, read)
            if rows is None:
                return None
        elif site == "Клерк":
            rows = attempt(site + "/" + key, ru_sources.klerk_posts, key, read)
            if rows is None:
                return None
        elif site == "ПластЭксперт":
            rows = plastic[title]
        else:
            rows = comments(key)
        rows = attempt(site + "/" + key, list, rows)
        if rows is None:
            return None
        volumes[site, key] = len(rows)
        if publish_chats:
            messages[site, key] = (
                attempt(
                    site, lambda: list(chats.publications(site, key, title, rows, now))
                )
                or []
            )
        result = attempt(site + "/" + key, thread, site, key, title, rows, now)
        return result

    with ThreadPoolExecutor(3) as pool:
        threads = [t for t in pool.map(inspect, candidates) if t]
    threads.sort(key=lambda t: (-t["recent"], -t["week"], t["url"]))
    threads = threads[:10]
    sectors = signals(markets, threads)

    def publish():
        policy = json.loads((ROOT / "config/rules.yaml").read_text(encoding="utf8"))
        with closing(connect(ROOT / "runtime/live", migrate=False)) as db:
            items = (item for key in sorted(messages) for item in messages[key])
            collected = chats.ingest(db, items, policy)
            cfg = json.loads((ROOT / "config/settings.json").read_text(encoding="utf8"))
            sources = [f["name"] for f in cfg["feeds"]]
            sources.extend("chat:" + site for site, _, _ in candidates)
            return dict(
                collected=collected,
                funnel=chats.funnel(db, sources),
                **chats.report(db),
            )

    def ranked():
        with closing(connect(ROOT / "runtime/live", migrate=False)) as db:
            return ranking(db, sectors, now)

    def matched():
        path = active_registry(ROOT / "runtime/registry", ROOT / "data/registry.csv")
        return prospects(path, sectors)

    def local_demand():
        path = active_registry(ROOT / "runtime/registry", ROOT / "data/registry.csv")
        cfg = json.loads((ROOT / "config/settings.json").read_text(encoding="utf8"))
        with closing(connect(ROOT / "runtime/live", migrate=False)) as db:
            return regional.collect(
                db,
                markets,
                SECTORS,
                path,
                now,
                cfg.get("blocked_urls", []),
                [f["name"] for f in cfg["feeds"] if f.get("adapter") != "eis_api"],
            )

    report = {
        "chats": attempt("Обсуждения", publish) if publish_chats else None,
        "regional": attempt("Региональный спрос", local_demand)
        if publish_chats
        else None,
        "market_schema":2,
        "prices_at": prices_at,
        "price_errors": price_errors,
        "at": now.isoformat(),
        "reddit": False,
        "scope": "RU",
        "history": history,
        "coverage": dict(Counter(site for site, _, _ in candidates)),
        "messages": {
            site: sum(n for (source, _), n in volumes.items() if source == site)
            for site, _, _ in candidates
        },
        "markets": markets,
        "examined": len(candidates),
        "threads": threads,
        "sectors": sectors,
        "ranking": attempt("PostgreSQL", ranked),
        "prospects": attempt("ФНС", matched),
        "errors": sorted(errors),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=OUT.parent, delete=False, mode="w", encoding="utf8"
    ) as file:
        json.dump(report, file, ensure_ascii=False, allow_nan=False)
    Path(file.name).replace(OUT)
    print(
        now,
        len(markets),
        "markets,",
        len(threads),
        "threads,",
        len(errors),
        "errors",
        flush=True,
    )
    return report


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("--watch", action="store_true")
    cli.add_argument("--publish-chats", action="store_true")
    args = cli.parse_args()
    while True:
        start = time.monotonic()
        report = run(datetime.now(UTC), publish_chats=args.publish_chats)
        if not args.watch:
            raise SystemExit(int(bool(report["errors"])))
        time.sleep(max(0, 300 - (time.monotonic() - start)))
