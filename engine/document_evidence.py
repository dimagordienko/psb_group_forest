"""Compare grounded claims with frozen files. Never grant trust or mutate events."""

import hashlib
import json
import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

from . import eis_month, fns_debt
from .collector import date as timestamp
from .mapper import valid_inn


@dataclass(frozen=True)
class Document:
    kind: str
    inn: str
    url: str
    reference: str
    as_of: date
    release: date
    amount: Decimal
    origin: str
    sha256: str
    available: datetime | None = None
    notice: str = ""
    stage: str = ""
    name: str = ""


def load_archive(folder):
    """Only supported loader layouts; arbitrary publication JSON is not primary evidence."""
    manifest = folder / "provenance.json"
    if manifest.is_file():
        meta = json.loads(manifest.read_text(encoding="utf-8-sig"))
        member = meta["member"]
        release = date.fromisoformat(meta["release"])
        available = timestamp(meta["retrieved_at"])
        if (
            not re.fullmatch(r"VO_OTKRDAN_6_[\w-]+\.xml", member, re.ASCII)
            or meta["url"] != fns_debt.release_url(release)
            or meta["passport"] != fns_debt.PASSPORT
            or available is None
            or available.date() < release
            or not isinstance(meta["limit"], int)
            or not 1 <= meta["limit"] <= 100
        ):
            raise ValueError("Недопустимый паспорт архивной выгрузки ФНС")
        raw = (folder / member).read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest != meta["sha256"]:
            raise ValueError("SHA-256 XML ФНС расходится с сохранённым паспортом")
        # Reuse the importer's structural, arithmetic and identity checks.
        fns_debt.publications(raw, member, release, meta["limit"])
        for doc in ET.fromstring(raw).findall("Документ")[: meta["limit"]]:
            inn = doc.find("СведНП").attrib["ИННЮЛ"]
            as_of = date.fromisoformat(
                "-".join(reversed(doc.attrib["ДатаСост"].split(".")))
            )
            yield Document(
                "tax",
                inn,
                meta["url"] + "#" + doc.attrib["ИдДок"],
                doc.attrib["ИдДок"],
                as_of,
                release,
                sum(
                    Decimal(row.attrib["ОбщСумНедоим"])
                    for row in doc.findall("СведНедоим")
                ),
                "fns_xml",
                digest,
                available,
                name=doc.find("СведНП").attrib["НаимОрг"],
            )
        return
    coverage = json.loads((folder / "coverage.json").read_text(encoding="utf-8-sig"))
    if coverage.get("source") != "СпросРадар по данным ЕИС, выборка 44-ФЗ":
        raise ValueError("Неизвестный тип архива")
    cards = sorted((folder / "cards").glob("*.json"))
    if len(cards) != coverage["notices"]:
        raise ValueError("Архив карточек ЕИС неполон")
    for path in cards:
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        for row in json.loads(raw):
            # Keep withdrawn/other stages so conflicting revisions cannot vote positively.
            number, stage = row.get("reg_num"), row.get("current_contract_stage")
            if not isinstance(number, str) or not re.fullmatch(r"[0-9]{19}", number):
                continue
            official, notice = row.get("eis_url"), row.get("notice")
            orgs = row.get("legal_entity_suppliers") or []
            if (
                official != eis_month.CARD + number
                or not isinstance(notice, str)
                or not re.fullmatch(r"[0-9]{19}", notice)
                or path.stem != notice
                or len(orgs) != 1
                or (row.get("supplier_counts") or {}).get("total") != 1
                or row.get("currency") != "RUB"
            ):
                continue
            inn = str(orgs[0].get("inn", ""))
            if (
                not valid_inn(inn)
                or not row.get("sign_date")
                or row.get("price") is None
            ):
                continue
            signed, amount = (
                date.fromisoformat(row["sign_date"]),
                Decimal(str(row["price"])),
            )
            if amount.is_finite() and amount >= 0:
                yield Document(
                    "contract",
                    inn,
                    official,
                    number,
                    signed,
                    signed,
                    amount,
                    "eis_mirror",
                    digest,
                    notice=notice,
                    stage=stage,
                )


DATE_RE = r"(?:\d{2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2})"
MONEY = re.compile(
    r"(?<![\d.,])(\d+(?:[ \u00a0\u202f]\d{3})*(?:[.,]\d{1,2})?)\s*(?:₽|руб\w*)",
    re.IGNORECASE,
)
REVERSAL = re.compile(
    r"\b(?:не|если|опроверг\w*|опроверж\w*|ошибоч\w*|отмен\w*|расторг\w*|погаш\w*|погас\w*|аннулиров\w*|возможно|якобы|планиру\w*)\b",
    re.IGNORECASE,
)


def event_key(event):
    fields = (
        "url",
        "source",
        "published",
        "title",
        "body",
        "case_ref",
        "event_type",
        "subject",
        "object",
        "quote",
        "claimed_inn",
        "inn",
        "sector",
        "amount_rub",
        "warning",
        "map_status",
        "matches",
        "company_role",
        "event_date",
    )
    return hashlib.sha256(
        json.dumps([event.get(k) for k in fields], ensure_ascii=False).encode()
    ).hexdigest()


def quote_fields(event):
    q = event["quote"]
    dates = set()
    for s in re.findall(
        r"\b(?:по состоянию на|на дату|на)\s+(" + DATE_RE + r")\b", q, re.IGNORECASE
    ):
        try:
            dates.add(
                date.fromisoformat("-".join(reversed(s.split("."))))
                if "." in s
                else date.fromisoformat(s)
            )
        except ValueError:
            pass
    amounts = [
        Decimal(re.sub(r"\s", "", s).replace(",", ".")) for s in MONEY.findall(q)
    ]
    return dates, amounts


def compare(event, doc, now, max_age_days):
    q, typ, inn = event["quote"], event["event_type"], event["inn"] or ""
    dates, amounts = quote_fields(event)
    reasons = []

    def check(fails, reason):
        if fails:
            reasons.append(reason)

    check(
        event["url"].split("#")[0] == doc.url.split("#")[0]
        or event["source"]
        in {
            "archive-fns-debt",
            "archive-sprosradar-44",
            "eis-gosplan",
            "eis-gosplan-test",
        },
        "same_or_derived_origin",
    )
    check(
        not q or q not in event["body"] and q not in event["title"],
        "quote_not_in_current_revision",
    )
    check(event.get("news_status") != "parsed", "publication_not_active")
    check((now.date() - doc.as_of).days > max_age_days, "document_fact_too_old")
    pub = timestamp(event["published"])
    check(
        pub is None
        or pub > now
        or doc.release > now.date()
        or (doc.available is not None and doc.available > now),
        "outside_cutoff",
    )
    check(typ != doc.kind, "different_event_stage")
    if typ == "contract":
        check(doc.stage not in {"E", "EC"}, "unverified_contract_state")
    check(event["map_status"] != "mapped" or not inn, "identity_unresolved")
    check(bool(inn) and inn != doc.inn, "different_legal_entity")
    check(
        bool(event.get("claimed_inn")) and event["claimed_inn"] != doc.inn,
        "different_legal_entity",
    )
    check(
        bool(event["warning"])
        or REVERSAL.search(q)
        or REVERSAL.search(event["title"] + " " + event["body"]),
        "claim_requires_review",
    )
    check(pub is None or doc.as_of > pub.date(), "document_postdates_claim")
    matches = json.loads(event.get("matches") or "[]")
    check(
        len(matches) != 1
        or matches[0].get("inn") != inn
        or matches[0].get("active") != "1"
        or matches[0].get("method") not in {"inn", "legal"},
        "unsupported_identity",
    )
    if doc.kind == "contract":
        # Notice numbers may describe multiple lots/contracts. Require the exact contract number.
        check(
            not re.search(r"(?<!\d)" + doc.reference + r"(?!\d)", q),
            "contract_id_not_grounded",
        )
        check(
            not re.search(
                r"поставщик\w*\s*\(?ИНН\s*[:№]?\s*" + doc.inn + r"\b", q, re.IGNORECASE
            ),
            "supplier_role_not_grounded",
        )
        reasons.append("mirror_only")
    else:
        check(dates != {doc.as_of}, "snapshot_date_not_grounded")
        # The snapshot is about the debtor, never the counterparty or a parent company.
        check(
            not re.search(
                r"\bИНН\s*[:№]?\s*"
                + doc.inn
                + r"\b\s*\)?\s*(?:имеет|имел[аои]?|накопил[аои]?)\s+(?:налоговую задолженность|задолженность (?:перед ФНС|по налогам))\b",
                q,
                re.IGNORECASE,
            )
            or len(re.findall(r"\bИНН\b", q, re.IGNORECASE)) != 1,
            "debtor_role_not_grounded",
        )
    check(amounts != [doc.amount], "amount_unresolved_or_different")
    if doc.kind == "tax":
        check(doc.amount <= 0, "no_positive_debt")
        # A conflicting extracted sum must never be scored on the strength of the quote.
        check(
            event.get("amount_rub") is not None
            and Decimal(event["amount_rub"]) != doc.amount,
            "extracted_amount_differs",
        )
        # Require the mapped name and the exact claim to belong to one clause, avoiding
        # unrelated dates, debtors and amounts in neighbouring sentences.
        name = (matches[0].get("name") or "") if len(matches) == 1 else ""

        def tokens(s):
            return " ".join(re.findall(r"\w+", s.casefold()))

        prefix = re.search(
            r"\b(?:по состоянию на|на дату|на)\s+"
            + DATE_RE
            + r"\s+([^.;!?\n]{1,160}?)\s*\(?ИНН\s*[:№]?\s*"
            + doc.inn
            + r"\b\s*\)?\s*(?:имеет|имел[аои]?|накопил[аои]?)\s+"
            + r"(?:налоговую задолженность|задолженность (?:перед ФНС|по налогам))\s+"
            + r"(?:(?:в сумме|в размере)\s+)?"
            + MONEY.pattern,
            q,
            re.IGNORECASE,
        )
        check(
            not name
            or not prefix
            or tokens(prefix.group(1)) != tokens(name)
            or tokens(doc.name) != tokens(name)
            or tokens(event.get("subject") or "") != tokens(name),
            "debtor_name_not_grounded",
        )
        check(
            not re.search(
                r"(?:налоговую задолженность|задолженность (?:перед ФНС|по налогам))\s+(?:(?:в сумме|в размере)\s+)?"
                + MONEY.pattern,
                q,
                re.IGNORECASE,
            ),
            "amount_role_not_grounded",
        )
    verdict = (
        "same_origin"
        if "same_or_derived_origin" in reasons
        else "conflict"
        if "different_legal_entity" in reasons or "unverified_contract_state" in reasons
        else "candidate"
        if reasons
        else "primary_fields_match"
    )
    return {
        "result": verdict,
        "reasons": reasons,
        "url": doc.url,
        "source_type": doc.origin,
        "document_id": doc.reference,
        "notice": doc.notice or None,
        "inn": doc.inn,
        "document_name": doc.name or None,
        "amount_rub": str(doc.amount),
        "as_of": str(doc.as_of),
        "release": str(doc.release),
        "retrieved_at": doc.available.isoformat() if doc.available else None,
        "sha256": doc.sha256,
    }


class EvidenceIndex:
    def __init__(self, documents):
        self.by_inn, self.by_ref = defaultdict(set), defaultdict(set)
        for doc in documents:
            self.by_inn[doc.inn].add(doc)
            for ref in (doc.reference, doc.notice):
                if ref:
                    self.by_ref[ref].add(doc)

    def assess(self, event, now, blocked=(), max_age_days=30):
        if now.tzinfo is None:
            raise ValueError("Момент проверки требует часовой пояс")
        docs = set()
        q = event["quote"]
        for ref in re.findall(
            r"(?<!\d)\d{19}(?!\d)", q + " " + (event.get("case_ref") or "")
        ):
            docs.update(self.by_ref.get(ref, ()))
        if event["event_type"] in {"contract", "tender", "tax"}:
            # An INN supplied by the parser can locate a document, but only the
            # validated identity from the mapper can ever confirm the claim.
            ids = {event["inn"], event.get("claimed_inn")}
            target = (
                "contract" if event["event_type"] == "tender" else event["event_type"]
            )
            docs.update(
                d for inn in ids for d in self.by_inn.get(inn, ()) if d.kind == target
            )
        rows = [
            compare(event, d, now.astimezone(timezone.utc), max_age_days)
            for d in docs
            if d.url not in blocked and d.url.split("#")[0] not in blocked
        ]
        rows.sort(key=lambda r: (r["result"], r["url"], r["sha256"]))
        states = {r["result"] for r in rows}
        # Two releases can disagree about the same taxpayer and snapshot. Never choose by file order.
        conflict = any(
            r["result"] == "primary_fields_match"
            and any(
                d["inn"] == r["inn"]
                and d["as_of"] == r["as_of"]
                and d["source_type"] == r["source_type"]
                and Decimal(d["amount_rub"]) != Decimal(r["amount_rub"])
                and "outside_cutoff" not in d["reasons"]
                for d in rows
            )
            for r in rows
        )
        status = (
            "blocked"
            if event["url"] in blocked
            else "conflict"
            if conflict or "conflict" in states
            else "primary_fields_match"
            if "primary_fields_match" in states
            else "candidate"
            if "candidate" in states
            else "same_origin"
            if rows
            else "no_document"
        )
        return {
            "result": status,
            "revision_sha256": event_key(event),
            "candidate_count": len(rows),
            "documents": rows,
        }


def verify_receipts(events, cfg, now):
    """Verify local primary documents again; a missing file revokes this trust basis."""
    entries = cfg.get("confirmed_facts", [])
    if not entries:
        return
    by_revision = defaultdict(list)
    for r in entries:
        by_revision[r["revision_sha256"]].append(r)
    cache, indexes = {}, {}
    for event in events:
        event.pop("verified_document", None)
        revision = event_key(event)
        for r in by_revision.get(revision, []):
            folders = tuple(
                sorted({Path(r["archive"]), *(Path(p) for p in r.get("corpus", []))})
            )
            for folder in folders:
                if folder not in cache:
                    try:
                        cache[folder] = list(load_archive(folder))
                    except (
                        OSError,
                        ValueError,
                        TypeError,
                        AttributeError,
                        KeyError,
                        ArithmeticError,
                        ET.ParseError,
                    ) as exc:
                        logging.getLogger(__name__).warning(
                            "Основание недоступно: %s (%s)", folder, type(exc).__name__
                        )
                        cache[folder] = None
            if any(cache[f] is None for f in folders):
                continue
            if folders not in indexes:
                indexes[folders] = EvidenceIndex(d for f in folders for d in cache[f])
            result = indexes[folders].assess(
                event, now, cfg.get("blocked_urls", []), cfg["max_age_days"]
            )
            if result["result"] == "primary_fields_match":
                for doc in result["documents"]:
                    if (
                        doc["result"] == "primary_fields_match"
                        and doc["url"] == r["document_url"]
                        and doc["sha256"] == r["document_sha256"]
                    ):
                        event["verified_document"] = dict(doc, revision_sha256=revision)
                        break
