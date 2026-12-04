"""Денежный масштаб одной сделки. Неизвестные значения остаются NULL."""

import re
from decimal import Decimal

MONEY = re.compile(
    r"(?<![\d.,])(\d+(?: \d{3})*(?:[,.]\d+)?)\s*(тыс|млн|млрд)?\.?\s*(?:руб\w*|₽|р\.)",
    re.IGNORECASE,
)
UNITS = {"": 1, "тыс": 1000, "млн": 10**6, "млрд": 10**9}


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
    if not 0 < value <= 10**18 or value != int(value):
        return None, None, "Некорректная цена", "invalid_amount"
    return (
        int(value),
        int(value),
        f"{m[1]} × {factor} = {int(value)} ₽. Масштаб сделки",
        "",
    )
