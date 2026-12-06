"""Amount extraction and explainable prioritization of validated events."""

import json
import re
from datetime import datetime, timezone
from decimal import Decimal

from .collector import date

MONEY = re.compile(
    r"(?<![\d.,])(\d+(?: \d{3})*(?:[,.]\d+)?)\s*(тыс|млн|млрд)?\.?\s*(?:руб\w*|₽|р\.)",
    re.IGNORECASE,
)
UNITS = {"": 1, "тыс": 1000, "млн": 10**6, "млрд": 10**9}

SCORING_VERSION = "1.0"
HALF_LIFE_DAYS = 90

# Expert starting points: tender wins and signed contracts are direct opportunities;
# operational signals are weaker; risk events score severity, not sales potential.
BASE_WEIGHTS = {
    "tender": 90,
    "contract": 75,
    "branch": 70,
    "jobs": 35,
    # Provisional operating signals, calibrated like hiring until pilot outcomes exist.
    "revenue_growth": 35,
    "material_purchase": 35,
    "tax": 80,
    "court": 90,
    "lawsuit": 60,
    "bankruptcy_petition": 90,
    "observation": 110,
    "bankruptcy": 150,
    "split": 65,
    "channel": 55,
    "industry": 45,
    "trade": 55,
    "subsidiary": 40,
    "cash": 35,
}
AMOUNT_MULTIPLIERS = (
    (1_000_000, 1.0),
    (10_000_000, 1.25),
    (100_000_000, 1.5),
    (None, 2.0),
)
INITIAL_PRICE = re.compile(
    r"\b(?:нмцк|начальн\w*\s+цен\w*|стартов\w*\s+цен\w*|"
    r"максимальн\w*\s+цен\w*|бюджет закупк\w*)\b",
    re.IGNORECASE,
)
TENDER_RESULT = re.compile(
    r"\b(?:выиграл\w*|победил\w*|победител\w*|"
    r"признан\w*\s+победител\w*)\b",
    re.IGNORECASE,
)
CONTRACT_RESULT = re.compile(
    r"\b(?:заключил\w*|подписал\w*|заключён\w*|заключен\w*)\b",
    re.IGNORECASE,
)

# Only the archive adapter emits this single-document rendering. Do not mix debt
# totals with tender prices, infer annual revenue or score the risk of default.
FNS_BALANCE = re.compile(
    r"По данным ФНС на (?P<as_of>\d{2}\.\d{2}\.\d{4}) .+? \(ИНН (?P<inn>\d{10})\)"
    r" имеет задолженность перед ФНС в сумме (?P<total>\d+\.\d{2}) ₽ "
    r"\(основной долг (?P<principal>\d+\.\d{2}), пени (?P<penalty>\d+\.\d{2}), "
    r"штрафы (?P<fine>\d+\.\d{2})\)\."
)


def tax_materiality(event):
    """Separately expose the published liability and its unknown relative burden."""
    data = {"status": "unknown", "total_rub": None, "as_of": None,
            "revenue_rub": None, "debt_to_revenue": None}
    if event.get("source") != "archive-fns-debt":
        return data
    match = FNS_BALANCE.fullmatch(event.get("quote") or "")
    if not match or match["inn"] != event.get("inn"):
        return data
    if Decimal(match["total"]) != sum(Decimal(match[k]) for k in ("principal","penalty","fine")):
        return data
    try:
        as_of = datetime.strptime(match["as_of"], "%d.%m.%Y").date().isoformat()
    except ValueError:
        return data
    return {**data, "total_rub":match["total"], "as_of":as_of}


def score(kind, quote):
    if kind not in ("tender", "contract"):
        return None, None, "Нет измеримой цены сделки", ""
    text = " ".join(quote.lower().split())
    amounts = list(MONEY.finditer(text))
    if not amounts:
        return None, None, "Цена в рублях не указана", ""
    if len(amounts) != 1 or re.search(
        r"\b(?:от|до|около|более|менее|примерно|бюджет|нмцк)\b", text
    ):
        return None, None, "Цена требует проверки", "ambiguous_amount"
    m = amounts[0]
    if not re.search(
        r"(?:\bна|\bза|ценой|стоимостью|сумм(?:а|ой|у)|стоимость|цена)\s*[:—-]?\s*$",
        text[: m.start()],
    ):
        return None, None, "Не установлена связь суммы со сделкой", "check_amount"
    factor = UNITS[m[2] or ""]
    value = Decimal(m[1].replace(" ", "").replace(",", ".")) * factor
    if not 1 <= value <= 10**18 or value * 100 != int(value * 100):
        return None, None, "Некорректная цена", "invalid_amount"
    if value != int(value):
        return (
            int(value), int(value),
            f"Точная цена {value:f} ₽. Для ранжирования взяты полные рубли без округления вверх.",
            "",
        )
    return (
        int(value),
        int(value),
        f"{m[1]} × {factor} = {int(value)} ₽. Масштаб сделки",
        "",
    )


def _reliable_amount(event):
    kind = event["event_type"]
    if kind not in ("tender", "contract") or event.get("warning"):
        return None
    quote = event.get("quote", "")
    if INITIAL_PRICE.search(quote):
        return None
    outcome = TENDER_RESULT if kind == "tender" else CONTRACT_RESULT
    if not outcome.search(quote):
        return None
    amount = event.get("amount_rub")
    if amount is None:
        amount = score(kind, quote)[0]
    if not isinstance(amount, int) or amount <= 0:
        return None
    return amount


def _amount_multiplier(amount):
    if amount is None:
        return 1.0
    for ceiling, multiplier in AMOUNT_MULTIPLIERS:
        if ceiling is None or amount < ceiling:
            return multiplier
    return 2.0


def explain_score(event):
    """Return an auditable score, or None unless the event is validated."""
    if event.get("status") != "validated":
        return None
    kind = event["event_type"]
    base = BASE_WEIGHTS.get(kind)
    if base is None:
        return None
    amount = _reliable_amount(event)
    multiplier = _amount_multiplier(amount)
    raw_score = base * multiplier
    amount_basis = (
        f"{amount} ₽ попадает в диапазон множителя ×{multiplier:g}."
        if amount is not None
        else "Надёжная сумма неизвестна; поправка на сумму не применяется."
    )
    return {
        "score": int(raw_score) if raw_score.is_integer() else raw_score,
        "scoring_version": SCORING_VERSION,
        "event_type": kind,
        "base_weight": base,
        "amount_adjustment": multiplier,
        "amount_rub": amount,
        "quote": event.get("quote", ""),
        "scale_ratio": None,
        "evidence": {
            "event_type": kind,
            "amount_basis": amount_basis,
            "revenue_status": "unknown",
            "event_date": event.get("event_date") or event.get("published"),
        },
    }


def _fact_key(event):
    identity = event.get("case_ref") or " ".join(
        event.get("quote", "").casefold().split()
    )
    return (
        event["inn"],
        event["event_type"],
        identity,
        event.get("company_role", ""),
    )


def _approved_companies(event):
    companies = event.get("approved", [])
    if isinstance(companies, str):
        companies = json.loads(companies)
    if companies:
        return companies
    inn = event.get("inn")
    return [{"inn": inn, "name": event.get("company", "")}] if inn else []


def _decay(event, now):
    value = date(event.get("event_date") or event.get("published"))
    if value is None:
        return 1.0
    age_days = max(0.0, (now - value).total_seconds() / 86400)
    return 0.5 ** (age_days / HALF_LIFE_DAYS)


def rank_companies(events, top_n=10, now=None):
    """Rank companies from validated events, counting each fact only once."""
    if not isinstance(top_n, int) or isinstance(top_n, bool) or top_n < 0:
        raise ValueError("top_n должен быть неотрицательным целым числом")
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now должен содержать часовой пояс")

    unique = {}
    for event in sorted(
        events,
        key=lambda item: (
            item.get("id", 0),
            item.get("url", ""),
            item.get("quote", ""),
        ),
    ):
        if event.get("status") != "validated":
            continue
        for company in _approved_companies(event):
            inn = company["inn"]
            if not inn:
                continue
            company_event = dict(event, inn=inn)
            key = _fact_key(company_event)
            unique.setdefault(key, (company_event, company))

    companies = {}
    for (inn, _, _, _), (event, company_info) in unique.items():
        details = explain_score(event)
        if details is None:
            continue
        factor = _decay(event, now)
        contribution = details["score"] * factor
        company = companies.setdefault(
            inn,
            {
                "inn": inn,
                "company": company_info.get("name", ""),
                "region": company_info.get("region", ""),
                "score": 0.0,
                "event_count": 0,
                "events": [],
            },
        )
        company["score"] += contribution
        company["event_count"] += 1
        company["events"].append(
            {
                **details,
                "decay_factor": round(factor, 8),
                "decayed_score": round(contribution, 8),
            }
        )

    result = []
    for company in companies.values():
        company["score"] = round(company["score"], 8)
        company["events"].sort(
            key=lambda item: (item["event_type"], item["quote"])
        )
        result.append(company)
    result.sort(key=lambda item: (-item["score"], item["inn"]))
    return result[:top_n]
