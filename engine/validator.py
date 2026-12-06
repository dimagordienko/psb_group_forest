import json
import re
from collections import defaultdict
from datetime import timedelta
from urllib.parse import urlsplit

from . import regional
from .collector import date

PRIMARY_HOSTS = (
    "zakupki.gov.ru",
    "nalog.gov.ru",
    "fedresurs.ru",
    "kad.arbitr.ru",
    "fssp.gov.ru",
)
CANCELLATION = re.compile(
    r"(?:результат\w*\s+отмен|побед\w+\s+отмен|"
    r"отмен\w+\s+(?:результат|закупк|тендер|контракт)|"
    r"расторг\w+\s+договор)",
    re.IGNORECASE,
)
MANUAL_REVIEW_CODES = {
    "brand_review",
    "ambiguous",
    "ambiguous_amount",
    "ambiguous_context",
    "check_amount",
    "check_role",
    "conflict",
    "uncertain",
}
REASON_TEXT = {
    "brand_review": "Сверьте оператора бренда и ИНН с первичным документом.",
    "validated": "Факт прошёл проверки и может участвовать в выдаче.",
    "ambiguous": "Нужно уточнить компанию: найдено несколько совпадений.",
    "ambiguous_amount": "Сумма требует ручной проверки.",
    "ambiguous_context": "Контекст события неоднозначен.",
    "check_amount": "Не удалось надёжно связать сумму с событием.",
    "check_role": "Нужно проверить роль компании в событии.",
    "error": "Не удалось безопасно сопоставить компанию.",
    "invalid_date": "Дата события или публикации отсутствует, недопустима либо вне срока.",
    "inactive": "Для события не найдено действующей компании.",
    "blocked": "URL публикации находится в списке блокировки.",
    "unconfirmed": "Источник или URL не подтверждён настройками доверия.",
    "not_found": "Компания не сопоставлена с реестром.",
    "conflict": "Сопоставление компании неоднозначно.",
    "uncertain": "Извлечённый факт требует ручной проверки.",
    "result_cancelled": "Результат по связанному факту отменён.",
    "conflicting_amounts": "Публикации по одному факту указывают разные суммы.",
    "superseded_by_primary": "Публикация уступает связанному первичному документу.",
    "duplicate": "Этот факт уже представлен другой публикацией.",
}


def _is_primary(event):
    host = urlsplit(event["url"]).hostname or ""
    return any(
        host == domain or host.endswith("." + domain) for domain in PRIMARY_HOSTS
    )


def _fact_key(event):
    case_ref = (event["case_ref"] or "").strip()
    identity = case_ref or " ".join(event["quote"].casefold().split())
    return (
        event["inn"] or "",
        event["event_type"],
        identity,
        event.get("company_role", ""),
    )


def _cancelled(event):
    return bool(CANCELLATION.search(event["quote"]))


def _trusted(event, cfg):
    return bool(
        event.get("verified_document")
        or event["source"] in cfg["trusted_sources"]
        or event["url"] in cfg["confirmed_urls"]
    )


def _candidate_rank(event, cfg, now):
    checked_date = date(event.get("event_date") or event["published"])
    fresh = checked_date is not None and timedelta(
        0
    ) <= now - checked_date <= timedelta(days=cfg["max_age_days"])
    active = any(company["active"] == "1" for company in json.loads(event["matches"]))
    return (
        not _is_primary(event),
        event["url"] in cfg["blocked_urls"],
        not _trusted(event, cfg),
        event["map_status"] != "mapped",
        bool(event["warning"]),
        not fresh,
        not active,
        event["id"],
    )


def _reason(code, event, related, checked_date):
    references = [
        {
            "url": item["url"],
            "source": item["source"],
            "amount_rub": item["amount_rub"],
            "published": item["published"],
            "event_date": item.get("event_date"),
            "primary_source": _is_primary(item),
        }
        for item in related
    ]
    return json.dumps(
        {
            "reason_code": code,
            "reason_text": REASON_TEXT.get(code, code.replace("_", " ").capitalize()),
            "evidence": {
                "fact_key": _fact_key(event),
                "url": event["url"],
                "source": event["source"],
                "amount_rub": event["amount_rub"],
                "event_date": event.get("event_date"),
                "published": event["published"],
                "freshness_date": checked_date.isoformat() if checked_date else None,
                "related_publications": references,
                **({"verified_document": event["verified_document"]} if event.get("verified_document") else {}),
            },
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def evaluate(events, cfg, now):
    """Сравниваем связанные факты на заданный момент. Гипотезы спроса проверяем отдельно."""
    results = {}
    by_fact = defaultdict(list)
    cancelled_facts = set()
    for event in sorted(events, key=lambda item: item["id"]):
        if event["event_type"] == regional.KIND or event["source"] == regional.SOURCE:
            # The collector may insert a group while the mapper scans the registry.
            # Leave it queued until the next mapping pass.
            if (
                event["source"] == regional.SOURCE
                and event["event_type"] == regional.KIND
                and event.get("news_status") == "parsed"
                and event.get("map_status") == "pending"
            ):
                results[event["id"]] = {
                    "status": "pending",
                    "is_valid": None,
                    "reason": json.dumps({
                        "reason_code": "awaiting_mapping",
                        "reason_text": "Гипотеза ожидает сверки с реестром МСП.",
                        "evidence": {},
                    }, ensure_ascii=False),
                    "approved": [],
                }
                continue
            active = regional.eligible(event, now, cfg["blocked_urls"])
            reason = {
                "reason_code": "regional_demand" if active else "inactive_hypothesis",
                "reason_text": (
                    "Проверить спрос. Регион и основной ОКВЭД соответствуют гипотезе. Заказ компании не подтверждён."
                    if active
                    else "Гипотеза отозвана либо не прошла проверку источников, срока или реестра."
                ),
                "evidence": {
                    "inn": event.get("inn"),
                    "map_status": event.get("map_status"),
                    "signal": json.loads(event["object"]) if active else None,
                },
            }
            results[event["id"]] = {
                "status": "hypothesis" if active else "rejected",
                "is_valid": None if active else 0,
                "reason": json.dumps(reason, ensure_ascii=False),
                "approved": [],
            }
            continue
        key = _fact_key(event)
        by_fact[key].append(event)
        trusted = _trusted(event, cfg)
        if (
            event["case_ref"]
            and event["url"] not in cfg["blocked_urls"]
            and trusted
            and _cancelled(event)
        ):
            cancelled_facts.add(key)

    conflict_facts = set()
    primary_winners = {}
    for key, group in by_fact.items():
        if not key[2] or key in cancelled_facts:
            continue
        eligible = [event for event in group if event["url"] not in cfg["blocked_urls"]]
        if not eligible:
            continue
        primary = [event for event in eligible if _is_primary(event)]
        considered = primary or eligible
        amounts = {
            event["amount_rub"]
            for event in considered
            if event["amount_rub"] is not None
        }
        if len(amounts) > 1:
            conflict_facts.add(key)
            continue
        primary_winners[key] = min(
            considered,
            key=lambda event: _candidate_rank(event, cfg, now),
        )

    for key, group in by_fact.items():
        ordered = sorted(
            group,
            key=lambda event: _candidate_rank(event, cfg, now),
        )
        winner = primary_winners.get(key)
        for event in ordered:
            codes = []
            if event["map_status"] != "mapped":
                codes.append(event["map_status"])
            if event["warning"]:
                codes.append(event["warning"])

            checked_date_value = event.get("event_date") or event["published"]
            checked_date = date(checked_date_value)
            if not checked_date or not timedelta(0) <= now - checked_date <= timedelta(
                days=cfg["max_age_days"]
            ):
                codes.append("invalid_date")
            if event["url"] in cfg["blocked_urls"]:
                codes.append("blocked")
            if not _trusted(event, cfg):
                codes.append("unconfirmed")

            matches = json.loads(event["matches"])
            if any(c.get("method") in {"article","brand","directory"} for c in matches):
                codes.append("brand_review")
            active = [company for company in matches if company["active"] == "1"]
            if matches and not active:
                codes.append("inactive")

            if key in cancelled_facts:
                codes.append("result_cancelled")
            if key in conflict_facts:
                codes.append("conflicting_amounts")
            if winner and event["id"] != winner["id"] and key not in conflict_facts:
                codes.append(
                    "superseded_by_primary"
                    if _is_primary(winner) and not _is_primary(event)
                    else "duplicate"
                )

            if not codes and not active:
                codes.append("not_found")

            priority = (
                "result_cancelled",
                "conflicting_amounts",
                "blocked",
                "inactive",
                "invalid_date",
                "unconfirmed",
                "superseded_by_primary",
                "duplicate",
                "not_found",
            )
            reason_code = next(
                (code for code in priority if code in codes),
                codes[0] if codes else "validated",
            )
            terminal_rejections = {
                "blocked",
                "conflicting_amounts",
                "duplicate",
                "inactive",
                "invalid_date",
                "not_found",
                "result_cancelled",
                "superseded_by_primary",
                "unconfirmed",
            }
            manual_review = reason_code not in terminal_rejections and (
                reason_code in MANUAL_REVIEW_CODES
                or event["map_status"] in {"ambiguous", "conflict"}
                or event["warning"] in MANUAL_REVIEW_CODES
            )
            status = (
                "validated"
                if not codes
                else "needs_manual_review"
                if manual_review
                else "rejected"
            )
            results[event["id"]] = {
                "status": status,
                "is_valid": 1
                if status == "validated"
                else None
                if manual_review
                else 0,
                "reason": _reason(reason_code, event, group, checked_date),
                "approved": active if status == "validated" else [],
            }
    return results


def run(db, cfg, now):
    content = ",n.title,n.body" if cfg.get("confirmed_facts") else ""
    events = db.execute(
        f"""SELECT e.*,n.source,n.url,n.published,n.case_ref,n.status AS news_status{content}
            FROM events e JOIN news n ON n.id=e.news_id"""
    ).fetchall()
    if cfg.get("confirmed_facts"):
        from .document_evidence import verify_receipts
        verify_receipts(events, cfg, now)
    results = evaluate(events, cfg, now)
    for event_id, decision in results.items():
        db.execute(
            """UPDATE events SET status=%s,is_valid=%s,reason=%s,approved=%s
               WHERE id=%s""",
            (
                decision["status"],
                decision["is_valid"],
                decision["reason"],
                json.dumps(decision["approved"], ensure_ascii=False),
                event_id,
            ),
        )
