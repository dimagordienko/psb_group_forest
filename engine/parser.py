import re

from .scoring import score

ORG = re.compile(r'\b(ООО|АО|ПАО|ИП)\s*[«"]([^»"]+)[»"]', re.IGNORECASE)
INN = re.compile(r"\bИНН\s*[:№]?\s*(\d+)", re.IGNORECASE)
SECTOR = re.compile(r"\bОКВЭД\s*[:№]?\s*(\d{2}(?:\.\d{1,2})*)", re.IGNORECASE)
DOUBT = re.compile(
    r"\b(?:не|якобы|слух\w*|опроверг\w*|отмен\w*|планир\w*|возможно|может|если|намерен\w*)\b|\?",
    re.IGNORECASE,
)


def extract(text, rules):
    for sentence in re.split(
        r"[\r\n]+|(?<=[!?;])\s+|(?<!млн\.)(?<!тыс\.)(?<!млрд\.)(?<=\.)\s+", text.strip()
    ):
        quote = sentence.strip()
        names = list(ORG.finditer(quote))
        inns, codes = INN.findall(quote), SECTOR.findall(quote)
        for kind, rule in rules.items():
            hit = re.search(rule["pattern"], quote, re.IGNORECASE)
            if not hit:
                continue
            amount, weight, basis, warning = score(kind, quote)
            industry = kind == "industry"
            if DOUBT.search(quote) or re.search(
                r"\b(?:опровержение|отрицает|ошибочно|фейк)\b", quote, re.IGNORECASE
            ):
                warning = "uncertain"
            if len(names) > 1 or len(inns) > 1 or (industry and len(codes) != 1):
                warning = "ambiguous_context"
            if names and not industry:
                after = kind in ("court", "subsidiary", "split")
                if (names[0].start() > hit.start()) != after:
                    warning = "check_role"
            yield {
                "event_type": kind,
                "quote": quote,
                "object": quote[hit.end() :].strip(" .,:"),
                "subject": " ".join(names[0].groups()) if names else "",
                "claimed_inn": inns[0] if inns else "",
                "sector": codes[0] if industry and codes else "",
                "amount_rub": amount,
                "weight": weight,
                "basis": basis,
                "warning": warning,
            }


def run(db, rules, progress=None):
    import logging

    from .llm import infer

    failures = 0
    queue = db.execute(
        "SELECT id,title FROM news WHERE status='accepted' ORDER BY id"
    ).fetchall()
    for index, item in enumerate(queue, 1):
        if progress:
            progress(index, len(queue), item["title"])
        try:
            with db.transaction():
                row = db.execute(
                    "SELECT * FROM news WHERE id=%s AND status='accepted' FOR UPDATE SKIP LOCKED",
                    (item["id"],),
                ).fetchone()
                if row:
                    process(db, row, rules, infer)
        except Exception:
            logging.getLogger(__name__).exception(
                "Parse failed for news %s", item["id"]
            )
            failures += 1
    return failures


def process(db, row, rules, infer):
    for event in infer(row["title"] + "\n" + row["body"], rules):
        db.execute(
            """INSERT INTO events(news_id,event_type,subject,object,quote,claimed_inn,
                          sector,amount_rub,weight,basis,warning)
                          VALUES(%(news_id)s,%(event_type)s,%(subject)s,%(object)s,%(quote)s,%(claimed_inn)s,
                          %(sector)s,%(amount_rub)s,%(weight)s,%(basis)s,%(warning)s)
                          ON CONFLICT(news_id,event_type,quote_hash) DO NOTHING""",
            dict(event, news_id=row["id"]),
        )
    db.execute("UPDATE news SET status='parsed' WHERE id=%s", (row["id"],))
