import logging
import os
import re
from datetime import datetime, timedelta, timezone

from .mentions import REVERSAL, actor, excluded, risk_warning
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
    title = text[:300]
    for sentence in re.split(
        r"[\r\n]+|(?<=[!?;])\s+|(?<!млн\.)(?<!тыс\.)(?<!млрд\.)(?<=\.)\s+", text.strip()
    ):
        quote = sentence.strip()
        names = list(ORG.finditer(quote))
        inns, codes = INN.findall(quote), SECTOR.findall(quote)
        for kind, rule in rules.items():
            hit = re.search(rule["pattern"], quote, re.IGNORECASE)
            if not hit or excluded(kind, quote, title):
                continue
            amount, weight, basis, warning = score(kind, quote)
            industry = kind == "industry"
            if DOUBT.search(quote) or re.search(
                r"\b(?:опровержение|отрицает|ошибочно|фейк)\b", quote, re.IGNORECASE
            ):
                warning = "uncertain"
            directed_risk = rule.get("risk") and hit.groupdict().get("after")
            if (len(names) > 1 and not directed_risk) or len(inns) > 1 or (industry and len(codes) != 1):
                warning = "ambiguous_context"
            subject, claimed = actor(kind, quote, hit) if not industry else ("", "")
            if not subject and names and not industry:
                after = kind in ("court", "subsidiary", "split")
                if (names[0].start() > hit.start()) != after:
                    warning = "check_role"
                elif len(names) == 1 and not re.search(
                    r'[«"]', quote[: names[0].start()]
                ):
                    subject = " ".join(names[0].groups())
                    warning = warning or "check_role"
            if (
                not names
                and not subject
                and len(inns) == 1
                and not re.search(r'[«"]', quote)
            ):
                claimed = inns[0]
            if subject and re.search(
                r"\b(?:подписали|заключили)\b", quote, re.IGNORECASE
            ):
                warning = warning or "check_role"
            if inns and not claimed:
                warning = "ambiguous_context"
            if rule.get("risk"):
                if hit.groupdict().get("review"):
                    subject, claimed = actor(kind, quote, hit)
                warning = warning or risk_warning(kind, quote, rule["pattern"], quote)
            yield {
                "event_type": kind,
                "quote": quote,
                "object": quote[hit.end() :].strip(" .,:"),
                "subject": subject,
                "claimed_inn": claimed,
                "sector": codes[0] if industry and codes else "",
                "amount_rub": amount,
                "weight": weight,
                "basis": basis,
                "warning": warning,
            }


def indexed_contract(row):
    from .demand import META

    ref = row["case_ref"] or ""
    match = re.fullmatch(r"(?:test:)?eis:contract:([0-9]+)", ref)
    if not match or row["url"].split("#")[0] != (
        "https://zakupki.gov.ru/epz/contract/contractCard/common-info.html?reestrNumber="
        + match[1]
    ):
        return None
    quote = row["body"].split(META, 1)[0]
    supplier = re.fullmatch(
        r"Поставщик \(ИНН ([0-9]{10}|[0-9]{12})\) заключил контракт на [0-9]+(?:[.,][0-9]+)? руб\.",
        quote,
    )
    if not supplier:
        return None
    amount, weight, basis, warning = score("contract", quote)
    return {
        "event_type": "contract",
        "subject": "",
        "claimed_inn": supplier[1],
        "object": "Контракт № " + match[1],
        "quote": quote,
        "sector": "",
        "amount_rub": amount,
        "weight": weight,
        "basis": basis,
        "warning": warning,
    }


def run(db, rules, progress=None, *, now=None, limit=None):
    """Сначала читаем структурированные контракты. Сбой модели не должен остановить их разбор."""
    from .llm import ModelError, ProviderUnavailable, infer

    def current_time():
        return now or datetime.now(timezone.utc)

    started = current_time()
    # Structured contracts have all required fields even during provider outages.
    if "contract" in rules:
        with db.transaction():
            for row in db.execute(
                """SELECT * FROM news WHERE status='accepted'
                   AND (case_ref LIKE 'eis:contract:%' OR case_ref LIKE 'test:eis:contract:%')
                   ORDER BY id FOR UPDATE SKIP LOCKED"""
            ).fetchall():
                event = indexed_contract(row)
                if event:
                    save_events(db, row, [event])
    paused = db.execute(
        """SELECT max(parse_after) AS until FROM news
           WHERE status IN ('accepted','chat_pending') AND starts_with(parse_error, %s) AND parse_after > %s""",
        (PROVIDER_PREFIX, started),
    ).fetchone()["until"]
    if paused:
        logger.info("LLM queue paused until %s", paused.isoformat())
        return 0

    failures = 0
    queue = db.execute(
        """SELECT id,title FROM news
           WHERE status IN ('accepted','chat_pending') AND (parse_after IS NULL OR parse_after <= %s)
             AND (%s OR NOT starts_with(source,'chat:'))
           ORDER BY parse_after NULLS FIRST, id LIMIT %s""",
        (started, bool(os.getenv("LLM_URL")), limit),
    ).fetchall()
    for index, item in enumerate(queue, 1):
        if progress:
            progress(index, len(queue), item["title"])
        try:
            with db.transaction():
                row = db.execute(
                    """SELECT * FROM news WHERE id=%s AND status IN ('accepted','chat_pending')
                       AND (parse_after IS NULL OR parse_after <= %s)
                       FOR UPDATE SKIP LOCKED""",
                    (item["id"], started),
                ).fetchone()
                if not row:
                    continue
                try:
                    if row["source"].startswith("chat:"):
                        from . import chats

                        save_events(
                            db,
                            row,
                            list(chats.infer(row, chats.neighbors(db, row), rules)),
                        )
                    else:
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
    text = row["title"] + "\n" + row["body"]
    events = []
    for event in infer(text, rules):
        kind = event["event_type"]
        if excluded(kind, event["quote"], text[:300]):
            continue
        if kind in ("contract", "tender") and REVERSAL.search(text):
            event["warning"] = event["warning"] or "uncertain"
        if rules[kind].get("risk") and re.search(
            r"\b(?:отменил[аи]? решение|решение отменено|дело прекращено|"
            r"иск отозван|задолженность погашена|долг погашен|производство прекращено)\b",
            text, re.I,
        ):
            event["warning"] = event["warning"] or "uncertain"
        events.append(event)
    save_events(db, row, events)


def save_events(db, row, events):
    """Фиксируем факты и окончание разбора вместе, в транзакции вызывающего кода."""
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
