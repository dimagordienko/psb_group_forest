"""Public Russian industry sources for the sector watch."""

import json
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from html.parser import HTMLParser
from urllib.parse import quote, urlsplit

from . import turnover
from .collector import clean

FORUMS = {
    "Чипмейкер": "https://www.chipmaker.ru/",
    "Websvarka": "https://websvarka.ru/talk/",
}
PLAST = "https://forum.e-plastic.ru/feed"
METAL = "https://www.metalinfo.ru/ru/metalmarket/statistics"
FUEL = "https://www.petrolplus.ru/fuelindex/"
POLY = "https://plastindex.ru/go/gi.php?c=0&s=0&ind=1111111111"
COMPOSITE = "https://em152.ru/price"
EXCHANGE = "https://smart-lab.ru/q/futures/"
MONTHS = [
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
]


def russian_date(text):
    d, m, y = re.search(r"(\d{1,2})\s+([а-я]+)\s+(20\d\d)", text.lower()).groups()
    return date(int(y), MONTHS.index(m) + 1, int(d))


def rows(html):
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", html, re.DOTALL | re.IGNORECASE):
        yield (
            row,
            [
                clean(c)
                for c in re.findall(
                    r"<td\b[^>]*>(.*?)</td>", row, re.DOTALL | re.IGNORECASE
                )
            ],
        )


def value(text):
    return float(text.replace(" ", "").replace(",", "."))


def point(symbol, name, amount, unit, source, url, day, *, eligible=True, detail=""):
    if not 0 < amount < float("inf"):
        raise ValueError("invalid price")
    return {
        "symbol": symbol,
        "name": name,
        "last": amount,
        "currency": unit,
        "source": source,
        "url": url,
        "end": str(day),
        "eligible": eligible,
        "detail": detail,
        "first": None,
        "start": None,
        "change": None,
        "fresh": False,
    }


def steel(html, today):
    stamp = russian_date(re.search(r'class="price-date">([^<]+)', html)[1])
    for row, cells in rows(html):
        match = re.search(r'statistics#asrt(\d+)"', row)
        if match and len(cells) == 3:
            yield point(
                "STEEL-" + match[1],
                cells[0],
                float(cells[1].replace(",", "")),
                "₽/т",
                "Металлоснабжение и сбыт · Москва и Центр",
                METAL + "#asrt" + match[1],
                stamp,
                detail="Индекс издателя " + cells[2],
            )


def fuel(html, today):
    stamp = russian_date(clean(html).split("Актуальные данные на", 1)[1][:45])
    names = {"АИ-92": "AI92", "АИ-95": "AI95", "Дизельное топливо": "DT"}
    for name, price in re.findall(
        r'fuelindex-card__title[^>]*>([^<]+)</div>.{0,900}?itemprop="price"[^>]*>([\d.,]+)',
        html,
        re.DOTALL,
    ):
        if name in names:
            yield point(
                "FUEL-" + names[name],
                name,
                value(price),
                "₽/л",
                "Петрол Плюс · розница РФ",
                FUEL,
                stamp,
            )


def polymers(html, today):
    table = list(rows(html))
    month = table[0][1][1]
    for row, cells in table[1:]:
        if len(cells) != 4 or "/ppi/" not in row:
            continue
        code = re.search(r"/ppi/([\w-]+)/", row)[1]
        yield point(
            "POLY-" + code,
            cells[0],
            value(cells[1]),
            "значение индекса",
            "Пластинфо · Россия",
            "https://plastindex.ru/",
            month,
            eligible=False,
            detail="Изменение за месяц " + cells[3] + "%. Год в информере не указан.",
        )


def composites(html, today):
    for _, cells in rows(html):
        if len(cells) != 2 or not re.match(
            r"Стеклотекстолит|Стеклопластик|Стеклоткань|Эпоксидная смола", cells[0]
        ):
            continue
        match = re.match(r"(?:(.{1,45}?):\s*)?([\d.,]+)\s*руб/(кг|м2)", cells[1])
        if match:
            grade = (cells[0] + " " + (match[1] or "")).strip()
            yield point(
                "COMP-" + grade,
                grade,
                value(match[2]),
                "₽/" + match[3],
                "ЭМ-Маркет · Нижний Новгород",
                COMPOSITE,
                today,
                eligible=False,
                detail="Один прайс, первая указанная фасовка или марка. Дата наблюдения.",
            )


def futures(html, today):
    names = {
        "WHEAT": "Пшеница",
        "SUGAR": "Сахар",
        "AI92": "АИ-92",
        "AI95": "АИ-95",
        "DTL": "Дизель летний",
    }
    nearby = {}
    for row, c in rows(html):
        if len(c) < 13 or "MOEX." not in row:
            continue
        family = c[1].split("-")[0]
        if family not in names or not re.fullmatch(r"[A-Za-z0-9]+", c[2]):
            continue
        expiry = date.fromisoformat(c[12])
        if expiry < today or not c[7].replace(" ", "").isdigit() or value(c[7]) <= 0:
            continue
        if family not in nearby or expiry < nearby[family][0]:
            nearby[family] = (
                expiry,
                point(
                    "MOEX-" + family + "-" + c[2],
                    names[family] + " · " + c[1],
                    value(c[5]),
                    "₽/т",
                    "Мосбиржа через Smart-Lab",
                    EXCHANGE + c[2] + "/",
                    today,
                    detail=f"Наблюдение. Экспирация {expiry}. Объём {c[7]} контрактов. Изменение на сайте {c[6]}",
                ),
            )
    for _, item in nearby.values():
        yield item


SOURCES = [
    ("Мосбиржа", EXCHANGE, futures),
    ("Металлопрокат", METAL, steel),
    ("Топливо", FUEL, fuel),
    ("Полимеры", POLY, polymers),
    ("Композиты", COMPOSITE, composites),
]


def compare(items, history, today):
    """Compare only matching dated series, including the exact futures expiry."""
    for key in list(history):
        history[key] = {
            d: v
            for d, v in history[key].items()
            if 0 <= (today - date.fromisoformat(d)).days <= 35
        }
        if not history[key]:
            del history[key]
    for item in items:
        if item["symbol"].startswith("POLY-"):
            continue
        prefix = ""
        if item["symbol"].startswith("MOEX-"):
            if not item.get("trade_date_verified"):
                item["detail"] += " Дата котировки не подтверждена, без сравнения."
                continue
            # Older observations used the retrieval date, including weekends.
            prefix = "trade-date|"
        end = date.fromisoformat(item["end"])
        if not 0 <= (today - end).days <= 10:
            item["detail"] += " Дата вне окна актуальности."
            continue
        series = history.setdefault(
            prefix + item["symbol"] + "|" + item["name"] + "|" + item["currency"], {}
        )
        series[str(end)] = item["last"]
        dates = [d for d in series if 6 <= (end - date.fromisoformat(d)).days <= 8]
        if dates:
            start = min(
                dates, key=lambda d: abs((end - date.fromisoformat(d)).days - 7)
            )
            first = series[start]
            item.update(
                start=start,
                first=first,
                change=round(100 * (item["last"] / first - 1), 5),
                fresh=True,
            )


class Posts(HTMLParser):
    """Read the dated post body from public Invision forum pages."""

    def __init__(self):
        super().__init__()
        self.posts = []
        self.ident = self.stamp = self.last = None
        self.depth = self.quote = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "link" and a.get("rel") == "last":
            self.last = a.get("href")
        if a.get("data-commentid", "").isdigit():
            self.ident = a["data-commentid"]
            self.stamp = None
        if tag == "time" and not self.depth and not self.stamp:
            self.stamp = a.get("datetime")
        if tag == "div" and (self.depth or a.get("data-role") == "commentContent"):
            self.depth += 1
        if tag == "blockquote":
            self.quote += 1

    def handle_data(self, data):
        if self.depth and not self.quote:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "blockquote" and self.quote:
            self.quote -= 1
        if tag == "div" and self.depth:
            self.depth -= 1
            if not self.depth:
                if self.ident and self.stamp:
                    self.posts.append((self.stamp, " ".join(self.parts), self.ident))
                self.parts = []
                self.ident = None


def topics(site, read):
    base = FORUMS[site]
    html = read(base + "discover/").decode()
    found = {}
    pattern = (
        r"""<a\s+href=['"]("""
        + re.escape(base)
        + r"""topic/[\w%-]+/)\?do=findComment[^'"]*['"][^>]*data-searchable[^>]*>(.*?)</a>"""
    )
    for url, title in re.findall(pattern, html, re.DOTALL):
        found[url] = clean(title)
    if not found:
        raise ValueError("empty forum listing")
    return [(site, url, title) for url, title in list(found.items())[:8]]


def posts(url, read):
    page = Posts()
    page.feed(read(url).decode())
    pages = [page]
    if page.last and re.fullmatch(re.escape(url) + r"page/\d+/", page.last):
        last = int(page.last.rstrip("/").split("/")[-1])
        pages = pages if last <= 3 else []
        for n in range(max(2, last - 1), last + 1):
            page = Posts()
            page.feed(read(url + f"page/{n}/").decode())
            pages.append(page)
    result = [r for page in pages for r in page.posts]
    if not result:
        raise ValueError("no dated forum posts")
    return result


def plastic_threads(read):
    groups = defaultdict(list)
    for node in ET.fromstring(read(PLAST)).findall("{*}entry"):
        url = node.findtext("{*}id", "")
        if urlsplit(url).hostname != "forum.e-plastic.ru" or not url.startswith(
            "https://"
        ):
            continue
        title = clean(node.findtext("{*}title", "")).replace(" • Re: ", " • ")
        body = re.sub(
            r"<blockquote\b.*?</blockquote>",
            " ",
            node.findtext("{*}content", ""),
            flags=re.DOTALL | re.IGNORECASE,
        )
        groups[title].append((node.findtext("{*}published"), body, url))
    if not groups:
        raise ValueError("empty PlastExpert feed")
    return groups


def copper(html, today):
    match = re.search(r"Цена:\s*([\d.,]+)\s*р/кг", clean(html))
    if match:
        yield point(
            "CU-M1",
            "Шина медная М1",
            value(match[1]),
            "₽/кг",
            "УТМК · прайс",
            COPPER,
            today,
            eligible=False,
            detail="Дата наблюдения. Проверить цену и размер партии у поставщика.",
        )


COPPER = "https://utmk.ru/medniy-prokat/shina1/" + quote("медная-шина-м1") + "/"
SOURCES.append(("Медная шина", COPPER, copper))


def precious(read, today):
    start = today - timedelta(days=20)
    url = f"https://www.cbr.ru/scripts/xml_metall.asp?date_req1={start:%d/%m/%Y}&date_req2={today:%d/%m/%Y}"
    names = {"1": "Золото", "2": "Серебро", "3": "Платина", "4": "Палладий"}
    series = defaultdict(dict)
    for row in ET.fromstring(read(url).decode("cp1251")).findall("Record"):
        day = date.fromisoformat("-".join(reversed(row.attrib["Date"].split("."))))
        if day <= today:
            series[row.attrib["Code"]][day] = value(row.findtext("Buy"))
    if not series:
        raise ValueError("empty CBR series")
    for code, prices in series.items():
        if code not in names:
            continue
        end = max(prices)
        item = point(
            "CBR-" + code,
            names[code],
            prices[end],
            "₽/г",
            "Учётная цена Банка России",
            url,
            end,
        )
        compare(
            [item],
            {
                item["symbol"] + "|" + item["name"] + "|" + item["currency"]: {
                    str(k): v for k, v in prices.items()
                }
            },
            today,
        )
        yield item


def load_prices(read, today, history, attempt):
    items = []

    def collect(url, parser):
        batch = list(parser(read(url).decode("utf8"), today))
        if not batch:
            raise ValueError("empty price table")
        return batch

    for label, url, parser in SOURCES:
        items.extend(attempt(label, collect, url, parser) or [])

    def volume(item):
        html = read(item["url"]).decode("utf8")
        observation = turnover.record(item, html, today, history)
        price = re.search(r"По[сc]ледняя цена ([\d ]+(?:[.,]\d+)?)", clean(html))
        if price and value(price[1]) > 0:
            item.update(
                last=value(price[1]), end=observation["date"], trade_date_verified=True
            )

    # A missing contract card must not discard the price table.
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [
            pool.submit(volume, item)
            for item in items
            if item["symbol"].startswith("MOEX-")
        ]
        for job in jobs:
            attempt("Оборот фьючерсов", job.result)
    compare(items, history, today)
    items.extend(attempt("Банк России", lambda: list(precious(read, today))) or [])
    return items


ALUMINIUM = "https://utmk.ru/alyuminieviy-prokat/listi/alyuminievyj-list-ad1n/"


def aluminium(html, today):
    match = re.search(r"Цена:\s*от\s*([\d.,]+)\s*р/кг", clean(html))
    if match:
        yield point(
            "AL-AD1N",
            "Лист алюминиевый АД1Н · цена от",
            value(match[1]),
            "₽/кг",
            "УТМК · прайс",
            ALUMINIUM,
            today,
            eligible=False,
            detail="Нижняя граница прайса на дату наблюдения. Уточнить толщину и партию.",
        )


SOURCES.append(("Алюминиевый лист", ALUMINIUM, aluminium))


def klerk_topics(read):
    listing = json.loads(read("https://club.klerk.ru/top.json?period=weekly"))
    topics = sorted(
        listing["topic_list"]["topics"], key=lambda t: t["posts_count"], reverse=True
    )
    return [
        ("Клерк", f"https://club.klerk.ru/t/{int(t['id'])}", t["title"])
        for t in topics[:8]
    ]


def klerk_posts(url, read):
    posts = json.loads(read(url + ".json"))["post_stream"]["posts"]
    return [
        (
            r["created_at"],
            re.sub(r"<aside\b.*?</aside>", " ", r["cooked"], flags=re.DOTALL),
            str(r["post_number"]),
        )
        for r in posts
        if not r.get("deleted_at") and r.get("post_type") == 1
    ]
