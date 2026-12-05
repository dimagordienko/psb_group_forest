"""Regional demand hypotheses. No evidence here asserts a supplier won an order."""

import csv
import hashlib
import json
import re
from collections import defaultdict
from datetime import date as calendar_date
from datetime import timedelta, timezone
from functools import lru_cache
from pathlib import Path

from . import demand
from .collector import date
from .database import save_publication
from .mapper import valid_inn
from .parser import save_events

SOURCE = "regional-demand"
KIND = "demand_hypothesis"
REGIONS = {
    "77": r"москв(?:а|е|у|ы|ой)",
    "50": r"подмосковь\w*|московск\w+ обл\w*",
    "78": r"(?:санкт[- ])?петербург\w*|спб",
    "47": r"ленинградск\w+ обл\w*",
    "16": r"татарстан\w*|казан[ьи]|набережн\w+ челн\w+",
    "66": r"свердловск\w+ обл\w*|екатеринбург\w*",
    "74": r"челябинск(?:е|а|ую|ой|ая)?|магнитогорск\w*",
    "59": r"перм(?:ь|и|ском крае|ский край)",
    "54": r"новосибирск\w*",
    "52": r"нижн\w+ новгород\w*|нижегородск\w+ обл\w*",
    "63": r"самар(?:а|е|ы|ск\w+ обл\w*)|тольятти",
    "23": r"краснодар\w*|кубан[ьи]|сочи",
    "61": r"ростов(?:е)?[- ]на[- ]дону|ростовск\w+ обл\w*",
    "02": r"башкир\w*|башкортостан\w*|уф[аеы]",
    "18": r"удмурти\w*|ижевск\w*",
    "24": r"красноярск\w*",
    "72": r"тюмен\w*",
    "36": r"воронеж\w*",
    "42": r"кузбасс\w*|кемеров\w*|новокузнецк\w*",
    "55": r"омск\w*",
    "64": r"саратов\w*",
    "34": r"волгоград\w*",
    "71": r"тул(?:а|е|ьск\w+ обл\w*)",
    "39": r"калининград\w*",
    "25": r"приморск\w+ кра\w+|владивосток\w*",
    "27": r"хабаровск\w*",
    "38": r"иркутск\w*",
    "76": r"ярославл[ьея]|ярославск\w+ обл\w*",
    "44": r"костром(?:а|е|ы|ск\w+ обл\w*)",
    "53": r"велик\w+ новгород\w*|новгородск\w+ обл\w*",
    "57": r"орловск\w+ обл\w*",
    "12": r"марий эл|йошкар-ол\w*",
    "04": r"республик\w+ алтай|горно-алтайск\w*",
    "49": r"магадан\w*",
}
GEO = {k: re.compile(r"\b(?:" + v + r")\b", re.IGNORECASE) for k, v in REGIONS.items()}
DEMAND = re.compile(
    r"\b(?:закупаем|закупили|заказали|докупаем|ищем поставщик\w*|получили заказ\w*|"
    r"нужны поставщик\w*|увеличили закупки|добавили смену|расширяем|открываем цех|"
    r"набираем|заказов стало больше|раст[еуё]т спрос|спрос вырос|привезли партию)\b",
    re.IGNORECASE,
)
DOUBT = re.compile(
    r"\b(?:не|нет|если|слух\w*|отмен\w*|сократ\w*|возможно|продам|реклама|предлагаем|промокод)\b|\?",
    re.IGNORECASE,
)
WEAK = re.compile(
    r"\b(?:заказал[ао]?|закупил[ао]?|решение о закупке|ищу поставщик\w*)\b",
    re.IGNORECASE,
)


def code_match(code, prefixes):
    return any(code == p or code.startswith(p + ".") for p in prefixes)


def moving(m, now):
    try:
        end = calendar_date.fromisoformat(m["end"])
        start = calendar_date.fromisoformat(m["start"])
        today = now.astimezone(timezone(timedelta(hours=3))).date()
        return bool(
            m.get("fresh")
            and m.get("eligible", True)
            and 0 < m["first"]
            and m["last"] >= m["first"] * 1.03
            and m["change"] >= 3
            and (end - start).days in (6, 7, 8)
            and 0 <= (today - end).days <= 10
        )
    except (KeyError, ValueError, TypeError):
        return False


def observations(rows, markets, sectors, now):
    groups = defaultdict(dict)
    for row in rows:
        when = date(row["published"])
        if not when or not now - timedelta(days=7) <= when <= now:
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", row["body"]):
            strong = bool(DEMAND.search(sentence))
            if (
                not (strong or WEAK.search(sentence))
                or DOUBT.search(sentence)
                or len(sentence) > 900
            ):
                continue
            regions = list(demand.places(sentence, GEO))
            region = regions[0] if len(regions) == 1 else ""
            for name, _, _, pattern, _ in sectors:
                if re.search(pattern, sentence, re.IGNORECASE):
                    normalized = " ".join(re.findall(r"\w+", sentence.casefold()))
                    groups[name, region, strong].setdefault(
                        normalized,
                        {
                            "text": sentence,
                            "url": row["url"],
                            "date": row["published"],
                            "thread": row["source"]
                            + "/"
                            + row["case_ref"].split("/")[0],
                        },
                    )
    result = []
    for name, symbols, codes, _, question in sectors:
        moves = [
            m
            for m in markets
            if moving(m, now)
            and any(
                m["symbol"] == s or m["symbol"].startswith(s + "-") for s in symbols
            )
        ]
        for (sector, region, strong), quotes in sorted(groups.items()):
            if sector != name:
                continue
            examples = {}
            for q in quotes.values():
                examples.setdefault(q["thread"], q)
            result.append(
                {
                    "sector": name,
                    "region": region,
                    "codes": codes,
                    "question": question,
                    "evidence": list(examples.values())[:5],
                    "threads": len(examples),
                    "markets": moves,
                    "strong": strong,
                    "ready": bool(strong and region and moves),
                }
            )
    return result


@lru_cache(maxsize=1)
def shortlist(path, signature, targets):
    groups = defaultdict(list)
    by_region = defaultdict(list)
    for sector, region, codes, excluded in targets:
        by_region[region].append((sector, codes, set(excluded)))
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            region = row["region"].strip().zfill(2)
            if region not in by_region or row["active"] != "1":
                continue
            for sector, codes, excluded in by_region[region]:
                group = groups[sector, region]
                if (
                    len(group) < 10
                    and row["inn"] not in excluded
                    and code_match(row["okved"], codes)
                    and valid_inn(row["inn"])
                ):
                    group.append(
                        {k: row[k] for k in ("inn", "name", "region", "okved")}
                    )
            if all(len(groups[s, r]) >= 10 for s, r, _, _ in targets):
                break
    return groups


def candidates(path, signals):
    keys = tuple(
        sorted(
            (s["sector"], s["region"], tuple(s["codes"]), tuple(s.get("excluded", [])))
            for s in signals
            if s["ready"]
        )
    )
    if not keys:
        return {}
    path = Path(path).resolve()
    stat = path.stat()
    return shortlist(path, (stat.st_ino, stat.st_mtime_ns, stat.st_size), keys)


def publish(db, signals, groups):
    active = []
    with db.transaction():
        for signal in signals:
            if not signal["ready"]:
                continue
            for company in groups.get((signal["sector"], signal["region"]), []):
                if company["inn"] in signal.get("excluded", []):
                    continue
                identity = json.dumps(
                    [signal["sector"], signal["region"], company["inn"]]
                )
                ref = "hypothesis:" + hashlib.sha256(identity.encode()).hexdigest()
                url = "urn:psb:" + ref
                proof = json.dumps(signal, ensure_ascii=False, sort_keys=True)
                newest = max(signal["evidence"], key=lambda q: date(q["date"]))
                title = f"Гипотеза · {signal['sector']} · регион {signal['region']} · {company['name']}"
                active.append(url)
                outcome = save_publication(
                    db,
                    {
                        "source": SOURCE,
                        "url": url,
                        "title": title,
                        "body": proof,
                        "published": newest["date"],
                        "case_ref": ref,
                    },
                )
                row = db.execute(
                    "SELECT id,status FROM news WHERE url=%s", (url,)
                ).fetchone()
                if outcome == "unchanged" and row["status"] == "parsed":
                    continue
                db.execute(
                    "UPDATE news SET keywords='Гипотеза · проверить спрос' WHERE id=%s",
                    (row["id"],),
                )
                save_events(
                    db,
                    row,
                    [
                        {
                            "event_type": KIND,
                            "subject": company["name"],
                            "claimed_inn": company["inn"],
                            "sector": company["okved"],
                            "object": proof,
                            "quote": newest["text"],
                            "amount_rub": None,
                            "weight": None,
                            "basis": "Совпадение региона и основного ОКВЭД. Заказ компании не подтверждён.",
                            "warning": "hypothesis",
                        }
                    ],
                )
        db.execute(
            """UPDATE news SET status='retracted' WHERE source=%s AND status!='retracted'
                      AND NOT (url=ANY(%s))""",
            (SOURCE, active),
        )
    return len(active)


def opportunities(db, now, blocked):
    """One manager feed. Only the first group comes from validated triggers."""
    cards = []
    confirmed = db.execute("""SELECT inn,company,region,okved,event_type,product,quote,url,
                                 rationale,published,kind FROM stream
                             WHERE active=1 ORDER BY published DESC,id DESC""")
    for row in confirmed:
        cards.append(dict(row, status="confirmed", action=row["product"]))
    for row in db.execute(
        """SELECT e.*,n.status AS news_status,n.source,n.url,n.published
                             FROM events e JOIN news n ON n.id=e.news_id
                             WHERE n.source=%s AND n.status='parsed' AND e.event_type=%s AND e.status='hypothesis'
                             ORDER BY n.published DESC,e.id""",
        (SOURCE, KIND),
    ):
        if not eligible(row, now, blocked):
            continue
        proof = json.loads(row["object"])
        cards.append(
            {
                "status": "hypothesis",
                "kind": "review",
                "action": "Проверить спрос",
                "event_type": KIND,
                "inn": row["inn"],
                "company": row["subject"],
                "region": proof["region"],
                "okved": row["sector"],
                "product": None,
                "quote": row["quote"],
                "url": proof["evidence"][0]["url"],
                "rationale": proof["question"],
                "published": row["published"],
                "proof": proof,
                "signal_count": proof.get("score", 2),
                "reinforced": proof.get("score", 2) > 1,
                "priority": proof.get("priority", [proof.get("score", 2), 0, 0]),
            }
        )
    cards.sort(
        key=lambda c: (c["status"] != "confirmed", *[-v for v in c.get("priority", [])])
    )
    return cards


def inputs(db, now, news_sources):
    lower = (now - timedelta(days=31)).isoformat()
    return db.execute(
        """SELECT source,case_ref,url,published,title,body FROM news
        WHERE (source LIKE 'chat:%%' OR source=ANY(%s) OR source='eis-gosplan')
        AND status!='retracted' AND published >= %s ORDER BY published DESC,id DESC""",
        (news_sources, lower),
    ).fetchall()


def analyze(rows, markets, sectors, contracts, now, blocked):
    catalog = [*sectors, *demand.EXTRA]
    chats = [
        r for r in rows if r["source"].startswith("chat:") and r["url"] not in blocked
    ]
    articles = [
        r
        for r in rows
        if not r["source"].startswith("chat:") and r["source"] != "eis-gosplan"
    ]
    observations_by_area = observations(chats, markets, catalog, now)
    signals, count = demand.combine(
        catalog,
        observations_by_area,
        markets,
        articles,
        contracts,
        now,
        blocked,
        GEO,
        moving,
    )
    return {
        "signals": signals,
        "notices": count,
        "news_read": len(articles),
        "chats_read": len(chats),
        "moves": [m for m in markets if m["url"] not in blocked and moving(m, now)],
    }


def collect(db, markets, sectors, path, now, blocked=(), news_sources=()):
    rows = inputs(db, now, list(news_sources))
    contracts = [
        c
        for r in rows
        if r["source"] == "eis-gosplan" and (c := demand.live_contract(r))
    ]
    result = analyze(rows, markets, sectors, contracts, now, blocked)
    signals = result["signals"]
    count = publish(db, signals, candidates(path, signals))
    return {
        **result,
        "candidates": count,
        "opportunities": opportunities(db, now, blocked),
    }


def eligible(event, now, blocked):
    """Recheck registry and evidence at decision time, even if early stopped."""
    if (
        event["source"] != SOURCE
        or event["event_type"] != KIND
        or event.get("news_status") != "parsed"
        or event["map_status"] != "mapped"
        or event["url"] in blocked
    ):
        return False
    try:
        proof = json.loads(event["object"])
        (company,) = json.loads(event["matches"])
        if proof.get("version") == 2:
            return bool(
                proof["ready"]
                and company["active"] == "1"
                and valid_inn(company["inn"])
                and company["inn"] == event["inn"] == event["claimed_inn"]
                and company["inn"] not in proof["excluded"]
                and company["region"].strip().zfill(2) == proof["region"]
                and code_match(company["okved"], proof["codes"])
                and demand.valid(proof, now, blocked, moving)
            )
        return bool(
            proof["ready"]
            and proof["strong"]
            and company["active"] == "1"
            and valid_inn(company["inn"])
            and company["inn"] == event["inn"] == event["claimed_inn"]
            and company["region"].strip().zfill(2) == proof["region"]
            and code_match(company["okved"], proof["codes"])
            and any(
                q["url"] not in blocked
                and date(q["date"])
                and timedelta(0) <= now - date(q["date"]) <= timedelta(days=7)
                for q in proof["evidence"]
            )
            and any(
                m["url"] not in blocked and moving(m, now) for m in proof["markets"]
            )
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
