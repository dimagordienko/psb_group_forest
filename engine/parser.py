import logging
import re
from datetime import datetime, timedelta, timezone

from .scoring import score

logger = logging.getLogger(__name__)
ARTICLE_RETRY = timedelta(minutes=15)
PROVIDER_RETRY = timedelta(minutes=15)
MAX_ARTICLE_ATTEMPTS = 2
PROVIDER_PREFIX = "provider: "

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


def run(db, rules, progress=None, *, now=None):
    from .llm import ModelError, ProviderUnavailable, infer

    def current_time():
        return now or datetime.now(timezone.utc)

    started = current_time()
    paused = db.execute(
        """SELECT max(parse_after) AS until FROM news
           WHERE status='accepted' AND starts_with(parse_error, %s) AND parse_after > %s""",
        (PROVIDER_PREFIX, started),
    ).fetchone()["until"]
    if paused:
        logger.info("LLM queue paused until %s", paused.isoformat())
        return 0

    failures = 0
    queue = db.execute(
        """SELECT id,title FROM news
           WHERE status='accepted' AND (parse_after IS NULL OR parse_after <= %s)
           ORDER BY parse_after NULLS FIRST, id""",
        (started,),
    ).fetchall()
    for index, item in enumerate(queue, 1):
        if progress:
            progress(index, len(queue), item["title"])
        try:
            with db.transaction():
                row = db.execute(
                    """SELECT * FROM news WHERE id=%s AND status='accepted'
                       AND (parse_after IS NULL OR parse_after <= %s)
                       FOR UPDATE SKIP LOCKED""",
                    (item["id"], started),
                ).fetchone()
                if not row:
                    continue
                try:
                    process(db, row, rules, infer)
                except ProviderUnavailable as exc:
                    delay = max(PROVIDER_RETRY, timedelta(seconds=exc.retry_after))
                    deadline = current_time() + delay
                    db.execute(
                        "UPDATE news SET parse_after=%s,parse_error=%s WHERE id=%s",
                        (deadline, PROVIDER_PREFIX + str(exc), row["id"]),
                    )
                    logger.warning(
                        "LLM queue paused until %s after news %s: %s",
                        deadline,
                        row["id"],
                        exc,
                    )
                    failures += 1
                    break
                except ModelError as exc:
                    attempts = row["parse_attempts"] + 1
                    failed = attempts >= MAX_ARTICLE_ATTEMPTS
                    db.execute(
                        """UPDATE news SET status=%s,parse_attempts=%s,parse_after=%s,
                           parse_error=%s WHERE id=%s""",
                        (
                            "parse_failed" if failed else "accepted",
                            attempts,
                            None if failed else current_time() + ARTICLE_RETRY,
                            str(exc),
                            row["id"],
                        ),
                    )
                    logger.warning(
                        "Parse failed for news %s (attempt %s/%s): %s",
                        row["id"],
                        attempts,
                        MAX_ARTICLE_ATTEMPTS,
                        exc,
                    )
                    failures += 1
        except Exception:
            if db.closed:
                raise
            logger.exception("Parse failed for news %s", item["id"])
            failures += 1
    return failures


def process(db, row, rules, infer):
    # Validate the whole answer before writing any events.
    events = list(infer(row["title"] + "\n" + row["body"], rules))
    for event in events:
        db.execute(
            """INSERT INTO events(news_id,event_type,subject,object,quote,claimed_inn,
                          sector,amount_rub,weight,basis,warning)
                          VALUES(%(news_id)s,%(event_type)s,%(subject)s,%(object)s,%(quote)s,%(claimed_inn)s,
                          %(sector)s,%(amount_rub)s,%(weight)s,%(basis)s,%(warning)s)
                          ON CONFLICT(news_id,event_type,quote_hash) DO NOTHING""",
            dict(event, news_id=row["id"]),
        )
    db.execute(
        """UPDATE news SET status='parsed', parse_attempts=0, parse_after=NULL,
           parse_error=NULL WHERE id=%s""",
        (row["id"],),
    )
