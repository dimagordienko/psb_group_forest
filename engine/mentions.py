"""Literal company mentions. Never infer ownership from proximity alone."""

import re

QUOTED = r'(?:«[^«»\n]{1,110}(?:«[^«»\n]{1,90}»»?|»)|"[^"\n]{1,120}")'
LEGAL = r"(?:ООО|ПАО|АО|ОАО|ЗАО|ИП)"
ENTITY = rf"(?:\b{LEGAL}\s*)?{QUOTED}"
TAIL = r"\s*(?:ИНН\s*[:№]?\s*\d+\s*|\((?:группа\s+[^()]{1,60}|ИНН\s*[:№]?\s*\d+|бренд\s+[^()]{1,100})\)\s*)?$"
BEFORE = re.compile(
    rf"(?P<name>{ENTITY}|\b(?:агентство|компания|сеть|бренд)\s+(?-i:[A-ZА-ЯЁ])[\w-]+){TAIL}",
    re.IGNORECASE,
)
AFTER = re.compile(
    rf"\s*(?:[а-яё-]+(?:ая|ое|ий)\s+)?(?:(?:компания|фирма|агентство)\s+)?(?P<name>{ENTITY})",
    re.IGNORECASE,
)
SPORT = re.compile(
    r"\b(?:форвард|хоккеист|футболист|баскетболист|нападающ|вратар|тренер|полузащитник|НХЛ|КХЛ|голкипер|до конца сезона)\w*",
    re.IGNORECASE,
)
BUSINESS = re.compile(
    r"\b(?:поставк|подряд|закупк|ремонт|строительств|оборудован|экипировк|аренд|спонсор|обслуживан|тендер)\w*",
    re.IGNORECASE,
)
REVERSAL = re.compile(
    r"\b(?:расторг\w*|расторжен\w*|расторжён\w*|отмен\w*|аннулиров\w*|сорвал\w*|не выполнил\w*)\b",
    re.IGNORECASE,
)


def excluded(kind, sentence, title):
    if (
        kind == "revenue_growth"
        and re.search(
            r"\b(?:внешнеторгов\w*\s+оборот|товарооборот)\b", sentence, re.IGNORECASE
        )
        and not re.search(
            r"компани|магазин|сети|предприяти|выручк|ООО|АО\b", sentence, re.IGNORECASE
        )
    ):
        return True
    return (
        kind == "contract"
        and not BUSINESS.search(sentence)
        and bool(SPORT.search(sentence) or SPORT.search(title))
    )


def actor(kind, quote, hit):
    reverse = quote[hit.start() :].casefold().startswith("победителем ")
    if reverse or kind in ("court", "subsidiary", "split"):
        match = AFTER.match(quote[hit.end() :])
        offset = hit.end()
    else:
        match = BEFORE.search(quote[: hit.start()])
        offset = 0
    if kind == "revenue_growth" and not match:
        match = re.search(
            rf"\b(?:выручк|оборот)\w*\s+(?:компании\s+)?(?P<name>{ENTITY})\s+(?:вырос|увеличил|удвоил|поднял)",
            quote,
            re.IGNORECASE,
        )
        offset = 0
    if not match:
        return "", ""
    if not offset and re.search(
        r"\b(?:с|со|для|у|от)\s+$", quote[: match.start("name")], re.IGNORECASE
    ):
        return "", ""
    name = re.sub(
        r"^(?:агентство|компания|сеть|бренд)\s+", "", match["name"], flags=re.IGNORECASE
    )
    inn = re.match(
        r"\s*\(?\s*ИНН\s*[:№]?\s*(\d+)\b",
        quote[offset + match.end("name") :],
        re.IGNORECASE,
    )
    return re.sub(r'[«»"]', "", name).strip(), inn[1] if inn else ""


LINKS = [
    re.compile(
        rf"\bбренд\s+(?P<brand>{QUOTED})\s+принадлежит\s+(?P<legal>{LEGAL}\s*{QUOTED})",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?P<legal>\b{LEGAL}\s*{QUOTED})\s*\(\s*бренд\s+(?P<brand>{QUOTED})\s*\)",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?P<brand>{QUOTED})\s*\(\s*(?:юрлицо|оператор)\s*[-—:]?\s*(?P<legal>{LEGAL}\s*{QUOTED})\s*\)",
        re.IGNORECASE,
    ),
]


def links(text):
    for pattern in LINKS:
        for match in pattern.finditer(text):
            yield match["brand"], match["legal"], match[0]
