"""Evidence for regional supplier demand. All dates are evaluated at a supplied cutoff."""

import json
import re
from collections import Counter, defaultdict
from datetime import date as calendar_date
from datetime import timedelta, timezone

from . import purchase_value, turnover
from .collector import date

MSK = timezone(timedelta(hours=3))
META = "\nЕИС · параметры закупки "
# Product codes describe purchases. The paired OKVEDs below describe potential
# suppliers, so the two classifiers must never be joined by prefix alone.
ELECTRIC = "Электромонтаж и кабельные системы"
PACK = "Пластмассы и упаковка"
STEEL = "Металлоконструкции и обработка металла"
HEAT = "Энергоэффективность и отопление"
ROAD = "Дорожные работы"
BUILD = "Подготовка площадки и общестроительные работы"
IT = "Поставка и обслуживание ИТ"
FOOD = "Поставка продуктов питания"
PHARMA = "Оптовая поставка лекарств"
MED = "Поставка медицинских изделий"
FUEL = "Поставка топлива"
SERVICE = "Монтаж и обслуживание промышленного оборудования"
EXTRA = [
    (
        ROAD,
        ["FUEL-DT", "MOEX-DTL", "STEEL"],
        ["42.11", "42.13"],
        r"асфальт|ремонт дорог|дорожн\w+ работ",
        "Есть ли планы участия в дорожных работах? При подтверждённом заказе уточнить сроки оплаты техники и материалов.",
    ),
    (
        BUILD,
        ["STEEL", "FUEL-DT"],
        ["41.20", "43.12", "43.99"],
        r"генподряд|подготовк\w+ площадк|землян\w+ работ",
        "Открыт ли отбор подрядчиков? Проверить аккредитацию, аванс и потребность в гарантии.",
    ),
    (
        IT,
        [],
        ["46.51", "62.02", "62.03", "95.11"],
        r"сервер|компьютерн\w+ оборудован|системн\w+ блок",
        "Уточнить участие в поставках и сервисе, отсрочку заказчика и условия оплаты техники.",
    ),
    (
        FOOD,
        [],
        ["46.31", "46.32", "46.33", "46.38", "46.39", "10.32"],
        r"поставк\w+ продукт|оптов\w+ поставк\w+ питан|партия сока",
        "Проверить ассортимент и участие в следующих поставках. Обсудить оборотное финансирование при отсрочке.",
    ),
    (
        PHARMA,
        [],
        ["46.46"],
        r"поставк\w+ лекарств|фармдистриб",
        "Проверить ассортимент, лицензию и планы участия в закупках. Уточнить срок расчёта с заказчиком.",
    ),
    (
        MED,
        [],
        ["46.46", "32.50"],
        r"медиздел|медицинск\w+ расходн",
        "Проверить номенклатуру и право поставки. Уточнить потребность в гарантии или финансировании партии.",
    ),
    (
        FUEL,
        ["FUEL-DT", "FUEL-AI92", "FUEL-AI95", "MOEX-DTL"],
        ["46.71", "47.30"],
        r"дизтоплив|поставк\w+ бензин",
        "Уточнить участие в поставках топлива, условия фиксации цены и срок оплаты.",
    ),
    (
        SERVICE,
        [],
        ["33.12", "33.20"],
        r"монтаж\w* оборудован|обслуживан\w+ станк",
        "Кто отвечает за монтаж и сервис линии? Уточнить условия допуска и закупки запасных частей.",
    ),
]
PRODUCTS = {
    ROAD: ["42.11", "42.13"],
    BUILD: ["41.20", "43.12", "43.99"],
    IT: ["26.20", "62.02", "62.03", "58.29"],
    FOOD: ["10.1", "10.2", "10.3", "10.5", "10.7", "10.8", "11.07"],
    PHARMA: ["21.20"],
    MED: ["32.50", "26.60"],
    FUEL: ["19.20"],
    SERVICE: ["33.12", "33.20"],
    ELECTRIC: ["43.21", "27.32", "27.12"],
    PACK: ["22.22"],
    STEEL: ["25.11", "25.62"],
    HEAT: ["43.22", "28.25"],
}


def classify(codes):
    return {
        sector
        for sector, prefixes in PRODUCTS.items()
        if any(
            isinstance(code, str)
            and (
                code == p
                or code.startswith(p + ".")
                or (len(p) == 4 and code.startswith(p))
            )
            for p in prefixes
            for code in codes
        )
    }


def trend(a, n, b, m):
    # a/n before, b/m now. Compare by cross multiplication without rounding.
    return n > 0 and m > 0 and b > a and b * n > a * m


def procurement(rows, now, blocked):
    """Collapse split awards. Use the first observed date for each notice."""
    end = now.astimezone(MSK).date()
    notices = {}
    included = defaultdict(list)
    for r in rows:
        stamp = date(r["date"])
        region = str(r.get("region") or "").zfill(2)
        key = str(r.get("notice") or "")
        if (
            not stamp
            or stamp > now
            or r["url"] in blocked
            or not re.fullmatch("[0-9]{2}", region)
            or region == "00"
            or not re.fullmatch("[0-9]+", key)
        ):
            continue
        signed = stamp.astimezone(MSK).date()
        if not 0 <= (end - signed).days < 30:
            continue
        included[region].append(r)
        item = notices.setdefault(
            (region, key), {"day": signed, "sectors": {}, "suppliers": set()}
        )
        item["day"] = min(item["day"], signed)
        item["suppliers"].update(r.get("suppliers", []))
        for sector in classify(r.get("codes") or []):
            item["sectors"].setdefault(sector, r)
    totals = defaultdict(lambda: [0, 0])
    recent_by_day = Counter()
    groups = defaultdict(lambda: [[], []])
    for (region, key), item in notices.items():
        period = int((end - item["day"]).days < 15)
        totals[region][period] += 1
        if period:
            recent_by_day[region, item["day"]] += 1
        for sector, r in item["sectors"].items():
            groups[region, sector][period].append((key, item, r))
    result = {}
    for (region, sector), (before, current) in groups.items():
        if not current:
            continue
        n, m = totals[region]
        a, b = len(before), len(current)
        days = Counter(item["day"] for _, item, _ in current)
        rising = trend(a, n, b, m) and len(days) >= 2
        stable = (
            rising
            and trend(a, n, b - 1, m - 1)
            and (len(days) > 2 or min(days.values()) >= 2)
        )
        # Drop a whole registration day, including unrelated regional notices
        # from the denominator. Dropping a day without sector notices cannot
        # invalidate a rising trend.
        day_check = None
        if rising:
            sensitive_dates = [
                day.isoformat()
                for day, size in sorted(days.items())
                if len(days) - 1 < 2
                or not trend(a, n, b - size, m - recent_by_day[region, day])
            ]
            day_check = {"tested": len(days), "sensitive_dates": sensitive_dates}
        evidence = [
            {
                "kind": "eis",
                "text": r["text"],
                "url": r["url"],
                "date": r["date"],
                "notice": key,
            }
            for key, _, r in sorted(current, key=lambda t: t[1]["day"], reverse=True)
        ]
        result[region, sector] = {
            "value": purchase_value.summarize(
                included[region],
                region,
                sector,
                {x[0] for x in before},
                {x[0] for x in current},
                classify,
            ),
            "before": a,
            "total_before": n,
            "current": b,
            "total_current": m,
            "delta_pp": round(100 * (b / m - a / n), 2) if n else None,
            "days": len(days),
            "rising": rising,
            "stable": stable,
            "day_check": day_check,
            "evidence": evidence,
            "previous_notices": [k for k, _, _ in before],
            "excluded": sorted(
                {inn for _, item, _ in before + current for inn in item["suppliers"]}
            ),
        }
    return result, len(notices)


PLACE = {
    "01": r"адыге[еяию]",
    "29": r"архангельск\w*",
    "40": r"калуг[аеуы]|калужск\w+ обл\w*",
    "66": r"верхн\w+ салд\w*|краснотурьинск\w*",
    "50": r"мытищ\w*",
}
STOP = re.compile(
    r"отмен\w*|приостанов\w*|запретил\w*|отказал\w*|расторг\w*|заморож\w*|не (?:будут|постро|начал|стро|выда|получ|открыл|запустил)|банкрот|закрыти\w*|\?",
    re.IGNORECASE,
)
PERMIT = re.compile(
    r"(?:выда\w*|получил\w*).{0,65}разрешени\w* на строительств", re.IGNORECASE
)
WORK = re.compile(
    r"приступил\w* к (?:строительств|реконструкц)|начал\w* (?:строительств|строить|реконструкц)|"
    r"\bстроится|\bстроят\b|\bстроит\b|вед[еуё]тся строительств|восстанавливают|"
    r"выбран подрядчик|заключ\w+ контракт на (?:строительств|ремонт)",
    re.IGNORECASE,
)
PLAN = re.compile(
    r"планиру\w* строительство|построят|построит\b|перестроят|расширят|планиру\w*.{0,60}(?:постро|откры|запус)|инвестиру\w*|вложит\b",
    re.IGNORECASE,
)
OPEN = re.compile(
    r"запустил\w*|ввел\w* в эксплуатацию|введ[её]н\w* в эксплуатацию|открыл[аио]?\b|начал работу|заработал[аио]?\b",
    re.IGNORECASE,
)
FACILITY = re.compile(
    r"завод|фабрик|цех\b|производств\w* (?:корпус|комплекс|лини)|складск\w+ комплекс|бизнес-центр|дата-центр|\bцод\b|логистическ\w+ центр",
    re.IGNORECASE,
)
ROADWORK = re.compile(
    r"\bтрасс\w*|автодорог\w*|ремонт мост\w*|дорожн\w+ работ", re.IGNORECASE
)
MEAL = re.compile(
    r"готов\w+ (?:блюд|ед)|пищев\w+ производств|фасовк|розлив", re.IGNORECASE
)

# A request names the work or supply being sought. The series can be narrower
# than the sector's usual market basket (e.g. diesel, excluding petrol).
REQUEST = (
    r"\b(?:ищ(?:ет|ут|ем)|требу(?:ется|ются)|нуж(?:ен|на|но|ны)|закупа(?:ет|ют|ем))\s+"
)
REQUEST_START = re.compile(REQUEST, re.IGNORECASE)
BUYER = re.compile(
    r"\b(?:завод|предприяти|комбинат|компани|фабрик|заказчик|подрядчик|"
    r"перевозчик|оператор|производител|муниципалитет|мэри|администраци|ооо\b|пао\b|ао\b)",
    re.IGNORECASE,
)
UNCERTAIN_REQUEST = re.compile(
    r"\b(?:не|нет|если|возможно|якобы|вероятно|ранее|прежде|опроверг\w*|"
    r"опровержени\w*|отмен\w*|отказ\w*|заверш\w*|прекра\w*)\b|\?",
    re.IGNORECASE,
)
REQUEST_RULES = {
    "electrical-copper-v1": (
        ELECTRIC,
        ("CU-M1",),
        (
            r"(?:помощь\s+)?(?:электромонтажник\w*|электротехник(?:и|ов|ам)|электрик(?:и|ов))"
            r"|подрядчик\w*\s+(?:на|для)\s+электромонтаж\w*"
        ),
    ),
    "steelwork-steel-v1": (
        STEEL,
        ("STEEL",),
        r"(?:поставщик\w*\s+)?(?:стальн\w*\s+металлоконструкци\w*|стальн\w*\s+конструкци\w*)",
    ),
    "diesel-supply-v1": (
        FUEL,
        ("FUEL-DT", "MOEX-DTL"),
        r"(?:поставщик\w*\s+)?(?:дизтоплив\w*|дизельн\w*\s+топлив\w*)",
    ),
}
REQUEST_PATTERNS = {
    key: re.compile(REQUEST + "(?:" + target + r")\b", re.IGNORECASE)
    for key, (_, _, target) in REQUEST_RULES.items()
}


def places(text, geo):
    locations = {code for code, rx in geo.items() if rx.search(text)}
    locations.update(
        k
        for k, pattern in PLACE.items()
        if re.search(r"\b(?:" + pattern + r")\b", text, re.IGNORECASE)
    )
    return locations


def _local_story(row, geo):
    title = row["title"].strip()
    lead = " ".join(row["body"].split())[:460]
    text = title + " " + lead
    if STOP.search(text) or re.search(
        r"дайджест|итоги недели|топ-?\d|самое интересное", title, re.IGNORECASE
    ):
        return None
    locations = places(text, geo)
    if len(locations) != 1:
        return None
    if re.search(
        r"пешеходн\w* переход|перехода над|открыли (?:готовые )?офис",
        title,
        re.IGNORECASE,
    ):
        return None
    return locations.pop(), title, lead


def _project(row, region, title, lead):
    text = title + " " + lead
    facility = FACILITY.search(title) or re.search(
        r"\bпроизводств[оа]\b", title, re.IGNORECASE
    )
    if OPEN.search(title) or (
        OPEN.search(lead)
        and not (PLAN.search(title) or WORK.search(text) or PERMIT.search(text))
    ):
        if not facility:
            return None
        stage = "launch"
        targets = [PACK] if MEAL.search(text) else [SERVICE]
    else:
        stage = (
            "work"
            if WORK.search(text)
            else "permit"
            if PERMIT.search(text)
            else "plan"
            if PLAN.search(text)
            else None
        )
        if not stage:
            return None
        if ROADWORK.search(title):
            targets = [ROAD]
        elif FACILITY.search(title) or (
            FACILITY.search(lead)
            and re.search(r"производств|строител", title, re.IGNORECASE)
        ):
            targets = [BUILD, ELECTRIC]
            if re.search(r"цод\b|дата-центр", text, re.IGNORECASE):
                targets.append(HEAT)
        else:
            return None
    return (
        region,
        targets,
        {
            "kind": "news",
            "stage": stage,
            "text": title,
            "detail": lead,
            "url": row["url"],
            "date": row["published"],
        },
    )


def project(row, geo):
    """Classify a local construction or launch story."""
    story = _local_story(row, geo)
    return _project(row, *story) if story else None


def news_targets(row, geo):
    story = _local_story(row, geo)
    if not story:
        return
    region, title, lead = story
    found = _project(row, *story)
    items = {sector: found[2] for sector in found[1]} if found else {}
    text = title + " " + lead
    if REQUEST_START.search(text) and not UNCERTAIN_REQUEST.search(text):
        headline_places = places(title, geo)
        for field in (title, lead):
            for quote in re.split(r"[.!?;,]\s*|\s+[—–]\s+", field):
                if not BUYER.search(quote):
                    continue
                for key, pattern in REQUEST_PATTERNS.items():
                    if not pattern.search(quote):
                        continue
                    if not headline_places and region not in places(quote, geo):
                        continue
                    sector = REQUEST_RULES[key][0]
                    item = items.get(sector) or {
                        "kind": "news",
                        "stage": "plan",
                        "text": title,
                        "detail": lead,
                        "url": row["url"],
                        "date": row["published"],
                    }
                    items[sector] = dict(
                        item, request_rule=key, request_quote=quote.strip()
                    )
    for sector, item in items.items():
        yield region, sector, item


def matches_symbol(symbol, prefixes):
    return any(symbol == p or symbol.startswith(p + "-") for p in prefixes)


def market_links(markets, symbols, region, evidence, now, blocked, moving):
    """Only relate comparable series to a local observation near the measurement."""
    days = [(date(q["date"]).astimezone(MSK).date(), q) for q in evidence]

    def near(series, candidates):
        try:
            start = calendar_date.fromisoformat(series["start"])
            end = calendar_date.fromisoformat(series["end"])
        except (ValueError, KeyError, TypeError):
            return set()
        return {
            (day, q["url"])
            for day, q in candidates
            if start - timedelta(days=7) <= day <= end + timedelta(days=7)
        }

    result = []
    for m in markets:
        if m["url"] in blocked or not matches_symbol(m["symbol"], symbols):
            continue
        if m.get("region") and str(m["region"]).zfill(2) != region:
            continue
        if "Москва и Центр" in m.get("source", "") and region not in ("77", "50"):
            continue
        candidates = [
            (day, q)
            for day, q in days
            if q["url"] != m["url"]
            and (
                "request_rule" not in q
                or matches_symbol(m["symbol"], REQUEST_RULES[q["request_rule"]][1])
            )
        ]
        price = near(m, candidates) if moving(m, now) else set()
        volume = near(m["turnover"], candidates) if turnover.rising(m, now) else set()
        if price or volume:
            matches = price | volume
            linked = dict(
                m,
                price_signal=bool(price),
                volume_signal=bool(volume),
                linked_urls=sorted({url for _, url in matches}),
            )
            linked.pop("request_links", None)  # Recompute when validating stored proof.
            pairs = [
                {
                    "rule": q["request_rule"],
                    "news_url": q["url"],
                    "measures": [
                        k
                        for k, hits in (("price", price), ("volume", volume))
                        if (day, q["url"]) in hits
                    ],
                }
                for day, q in candidates
                if "request_rule" in q and (day, q["url"]) in matches
            ]
            if pairs:
                linked["request_links"] = pairs
            result.append(linked)
    return result


def priority(signal):
    """Lexicographic ordering. Additional measurements within one source break ties."""
    stats = signal.get("eis") or {}
    value = stats.get("value") or {}
    growth = bool(stats.get("rising") and (value.get("change") or 0) > 0)
    both = any(
        m.get("price_signal") and m.get("volume_signal")
        for m in signal.get("markets", [])
    )
    return [
        len(signal.get("channels", [])),
        int(bool(stats.get("stable"))),
        int(growth)
        + int(both)
        + int(any(m.get("request_links") for m in signal.get("markets", []))),
    ]


def decision(eis, news, chat, market):
    channels = []
    if eis and eis["rising"]:
        channels.append("eis")
    if news:
        channels.append("news")
    if chat:
        channels.append("chat")
    if market:
        channels.append("market")
    concrete = any(n["stage"] in ("work", "launch", "permit") for n in news)
    price = any(m.get("price_signal", True) for m in market)
    pair = any(m.get("request_links") for m in market)
    ready = bool("eis" in channels or concrete or pair or (chat and (price or news)))
    return channels, ready


def combine(sectors, chats, markets, news, contracts, now, blocked, geo, moving):
    catalog = {
        name: (symbols, codes, question)
        for name, symbols, codes, _, question in sectors
    }
    eis, count = procurement(contracts, now, blocked)
    projects = defaultdict(dict)
    for row in news:
        stamp = date(row["published"])
        if (
            row["url"] in blocked
            or not stamp
            or not timedelta(0) <= now - stamp < timedelta(days=30)
        ):
            continue
        for region, sector, item in news_targets(row, geo):
            projects[region, sector].setdefault(item["url"], item)
    local = {
        (s["region"], s["sector"]): s for s in chats if s["region"] and s["strong"]
    }
    signals = [s for s in chats if not s["region"] or not s["strong"]]
    for region, sector in sorted(set(eis) | set(projects) | set(local)):
        if sector not in catalog:
            continue
        symbols, codes, question = catalog[sector]
        articles = list(projects[region, sector].values())
        chat = local.get((region, sector), {})
        quotes = [dict(q, kind="chat") for q in chat.get("evidence", [])]
        stats = eis.get((region, sector))
        if stats and stats["day_check"]:
            dates = stats["day_check"]["sensitive_dates"]
            detail = (
                "Если исключить все извещения региона за "
                + " или ".join(dates)
                + ", критерии роста перестают выполняться."
                if dates
                else "Рост сохраняется, даже если исключить все извещения региона за любой один день второго периода."
            )
            question = detail + " " + question
        evidence = (
            articles
            + quotes
            + ((stats or {}).get("evidence", []) if stats and stats["rising"] else [])
        )
        prices = market_links(markets, symbols, region, evidence, now, blocked, moving)
        channels, ready = decision(stats, articles, quotes, prices)
        signals.append(
            {
                "version": 2,
                "sector": sector,
                "region": region,
                "codes": codes,
                "question": question,
                "evidence": evidence,
                "markets": prices,
                "threads": chat.get("threads", 0),
                "strong": True,
                "ready": ready,
                "channels": channels,
                "market_symbols": symbols,
                "score": len(channels),
                "eis": stats,
                "window_end": str(now.astimezone(MSK).date()),
                "excluded": (stats or {}).get("excluded", []),
            }
        )
    for signal in signals:
        signal["priority"] = priority(signal)
    signals.sort(
        key=lambda s: (
            not s["ready"],
            *[-v for v in s["priority"]],
            s["region"],
            s["sector"],
        )
    )
    return signals, count


def valid(proof, now, blocked, moving):
    if proof.get("version") != 2:
        return False
    evidence = proof["evidence"]
    if any(q["url"] in blocked for q in evidence):
        return False
    if "market_symbols" not in proof and (
        any("request_rule" in q for q in evidence)
        or any("request_links" in m for m in proof["markets"])
    ):
        return False

    def fresh(q, days):
        stamp = date(q["date"])
        return stamp and timedelta(0) <= now - stamp < timedelta(days=days)

    news = [q for q in evidence if q["kind"] == "news" and fresh(q, 30)]
    for q in news:
        if "request_rule" in q:
            rule = q["request_rule"]
            quote = q.get("request_quote") or ""
            if (
                rule not in REQUEST_RULES
                or REQUEST_RULES[rule][0] != proof["sector"]
                or not REQUEST_PATTERNS[rule].search(quote)
                or not BUYER.search(quote)
                or not (quote in q["text"] or quote in q["detail"])
                or UNCERTAIN_REQUEST.search(q["text"] + " " + q["detail"])
            ):
                return False
    chat = [q for q in evidence if q["kind"] == "chat" and fresh(q, 7)]
    prices = [m for m in proof["markets"] if m["url"] not in blocked and moving(m, now)]
    stats = (
        proof.get("eis")
        if str(now.astimezone(MSK).date()) == proof["window_end"]
        else None
    )
    if "market_symbols" in proof:
        local = news + chat + [q for q in evidence if q["kind"] == "eis" and stats]
        prices = market_links(
            proof["markets"],
            proof["market_symbols"],
            proof["region"],
            local,
            now,
            blocked,
            moving,
        )
        if prices != proof["markets"]:
            return False
    channels, ready = decision(stats, news, chat, prices)
    return (
        ready
        and channels == proof["channels"]
        and bool(
            news
            or chat
            or any(q["kind"] == "eis" and fresh(q, 15 + 1) for q in evidence)
        )
    )


def live_contract(row):
    if META not in row["body"]:
        return None
    try:
        data = json.loads(row["body"].split(META, 1)[1])
        return dict(data, date=row["published"], url=row["url"])
    except (ValueError, TypeError):
        return None
