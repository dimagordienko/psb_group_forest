"""Nominal RUB value of sampled contracts grouped by the notice period."""

from decimal import Decimal, InvalidOperation


def _amount(row):
    try:
        amount = Decimal(str(row.get("amount")))
        if (
            amount.is_finite()
            and amount > 0
            and amount == amount.quantize(Decimal("0.01"))
        ):
            return amount
    except InvalidOperation:
        pass
    return None


def summarize(rows, region, sector, before_ids, current_ids, classify):
    """Only wholly attributable contracts count. A mixed or missing price
    makes that period unknown. Never infer zero revenue from absent notices.
    """
    groups = [set(before_ids), set(current_ids)]
    seen = {}
    covered = [set(), set()]
    incomplete = [False, False]
    values = [{}, {}]
    for row in rows:
        notice = str(row.get("notice") or "")
        if str(row.get("region") or "").zfill(2) != region:
            continue
        if notice not in groups[0] and notice not in groups[1]:
            continue
        period = int(notice in groups[1])
        codes = row.get("codes") or []
        sectors = [classify([code]) for code in set(codes)]
        if sectors and all(s and sector not in s for s in sectors):
            continue
        key = str(row.get("contract_id") or "").strip()
        amount = _amount(row)
        if (
            not key
            or amount is None
            or not row.get("codes_complete", True)
            or not sectors
            or any(s != {sector} for s in sectors)
        ):
            incomplete[period] = True
            continue
        previous = seen.setdefault(key, (period, notice, amount))
        if previous != (period, notice, amount):
            incomplete[previous[0]] = incomplete[period] = True
            continue
        values[period][key] = amount
        covered[period].add(notice)

    totals = []
    notes = []
    for i, label in enumerate(("Первый период", "Второй период")):
        complete = groups[i] and covered[i] == groups[i] and not incomplete[i]
        totals.append(sum(values[i].values()) if complete else None)
        if complete:
            notes.append(
                f"{label} — контрактов {len(values[i])}, извещений {len(groups[i])}."
            )
        elif not groups[i]:
            notes.append(f"{label} — нет отраслевых извещений.")
        else:
            notes.append(f"{label} — неполные, смешанные или противоречивые данные.")
    before, current = totals
    return {
        "before": format(before, ".2f") if before is not None else None,
        "current": format(current, ".2f") if current is not None else None,
        "change": float(round(100 * (current / before - 1), 2))
        if before and current
        else None,
        "detail": " ".join(notes)
        + " Номинальная стоимость контрактов выборки в рублях по периоду извещения. Оплата и фактические поставки неизвестны.",
    }
