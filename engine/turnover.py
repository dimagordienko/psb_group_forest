"""Trading activity of the same futures contract, never physical deliveries."""

import re
from datetime import date, timedelta, timezone
from decimal import Decimal

from .collector import clean

MSK = timezone(timedelta(hours=3))


def rising(m, now):
    t = m.get("turnover") or {}
    try:
        age = (now.astimezone(MSK).date() - date.fromisoformat(t["end"])).days
        return bool(
            m.get("eligible", True)
            and t["eligible"]
            and t["pairs"] >= 3
            and 1 <= age <= 7
            and t["last"] > t["first"] > 0
        )
    except (KeyError, ValueError, TypeError):
        return False


def observation(html):
    text = clean(html)
    stamp = re.search(r"Дата торгов (\d{4}-\d\d-\d\d)", text)
    count = re.search(r"Объ[её]м контрактов, сегодня ([\d ]+)", text)
    cash = re.search(r"Объ[её]м сегодня, млн руб\.? ([\d ]+(?:[.,]\d+)?)", text)
    if not stamp or not count:
        raise ValueError("Missing dated futures volume")
    value = cash[1].replace(" ", "").replace(",", ".") if cash else ""
    return date.fromisoformat(stamp[1]), {
        "contracts": int(count[1].replace(" ", "")),
        "mln_rub": float(value) if value else None,
    }


def money(rows):
    if any(r["mln_rub"] is None for r in rows):
        return None
    return float(sum(Decimal(str(r["mln_rub"])) for r in rows))


def record(item, html, today, history):
    day, point = observation(html)
    if not 0 <= (today - day).days <= 35:
        raise ValueError("Trading date outside history window")
    series = history.setdefault("turnover|" + item["symbol"] + "|" + item["name"], {})
    series[str(day)] = point
    # A snapshot for today may still be intraday. Do not use it unless
    # observed again after the calendar day has ended.
    point["closed"] = day < today
    pairs = []
    for offset in range(1, 8):
        end = today - timedelta(days=offset)
        start = end - timedelta(days=7)
        old, new = series.get(str(start)), series.get(str(end))
        if old and new and old.get("closed") and new.get("closed"):
            pairs.append((start, end, old, new))
    result = {
        "date": str(day),
        "latest": point["contracts"],
        "latest_mln_rub": point["mln_rub"],
        "first": None,
        "last": None,
        "change": None,
        "start": None,
        "end": None,
        "unit": "контрактов",
        "first_mln_rub": None,
        "last_mln_rub": None,
        "pairs": len(pairs),
        "eligible": False,
        "detail": "Фьючерсы. Для сравнения нужны три пары завершённых торговых дней с интервалом ровно неделю.",
    }
    if pairs:
        before = sum(p[2]["contracts"] for p in pairs)
        current = sum(p[3]["contracts"] for p in pairs)
        stable = (
            len(pairs) >= 3
            and before > 0
            and all(
                current - p[3]["contracts"] > before - p[2]["contracts"] for p in pairs
            )
        )
        result.update(
            first=before,
            last=current,
            change=round(100 * (current / before - 1), 2) if before else None,
            first_mln_rub=money([p[2] for p in pairs]),
            last_mln_rub=money([p[3] for p in pairs]),
            start=str(pairs[-1][0]),
            end=str(pairs[0][1]),
            eligible=stable,
            dates=[[str(a), str(b)] for a, b, _, _ in pairs],
        )
        if len(pairs) >= 3:
            result["detail"] = (
                "Рост числа фьючерсных контрактов сохраняется при удалении любой пары дней."
                if stable
                else "Нет устойчивого роста числа фьючерсных контрактов."
            )
    item["turnover"] = result
    return result
