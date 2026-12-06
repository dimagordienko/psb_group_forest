import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

from engine import fns_debt, rules, validator
from engine import publication_review as review
from engine.contracts import Settings
from engine.database import save_publication
from engine.document_evidence import Document, EvidenceIndex, load_archive
from engine.scheduler import connect

NOW = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)
DAY = date(2026, 11, 25)
INN = "7700000016"
NAME = "ООО «Север»"
URL = "https://bulletin.example/2026/issue"
QUOTE = f"По состоянию на 10.11.2026 {NAME} (ИНН {INN}) имеет задолженность перед ФНС в сумме 123,45 руб."
COMPANY = {
    "inn": INN,
    "name": NAME,
    "method": "inn",
    "active": "1",
    "region": "50",
    "okved": "28",
}
DOC = Document(
    "tax",
    INN,
    fns_debt.release_url(DAY) + "#doc1",
    "doc1",
    date(2026, 11, 10),
    DAY,
    Decimal("123.45"),
    "fns_xml",
    "a" * 64,
    NOW,
    name=NAME,
)
CFG = {
    "feeds": [],
    "trusted_sources": [],
    "confirmed_urls": [],
    "blocked_urls": [],
    "max_age_days": 30,
}


def event(**kw):
    base = {
        "url": URL,
        "source": "journal",
        "event_type": "tax",
        "inn": INN,
        "claimed_inn": INN,
        "subject": NAME,
        "published": "2026-12-01T10:00:00+00:00",
        "title": "Отчёт",
        "news_status": "parsed",
        "map_status": "mapped",
        "matches": json.dumps([COMPANY]),
        "quote": QUOTE,
        "warning": "",
    }
    base.update(kw)
    return dict(base, body=base.get("body", base["quote"]))


class CompareTests(unittest.TestCase):
    def test_exact_tax_fields_and_conflicting_releases(self):
        index = EvidenceIndex([DOC])
        res = index.assess(event(), NOW)
        self.assertEqual(res["result"], "primary_fields_match")
        for changes, reason in [
            (
                {"quote": QUOTE.replace("10.11.2026", "02.11.2026")},
                "snapshot_date_not_grounded",
            ),
            (
                {"quote": QUOTE.replace("123,45", "123,46")},
                "amount_unresolved_or_different",
            ),
            ({"quote": QUOTE.replace("имеет", "не имеет")}, "claim_requires_review"),
            ({"quote": QUOTE.replace("имеет", "уплатил")}, "debtor_role_not_grounded"),
            (
                {"quote": QUOTE.replace("10.11.2026", "10.11.2026 рынок вырос.")},
                "debtor_name_not_grounded",
            ),
            (
                {"quote": QUOTE.replace("в сумме", "и купило товар на")},
                "amount_role_not_grounded",
            ),
            (
                {"quote": QUOTE.replace("123,45", "123,45 тыс.")},
                "amount_unresolved_or_different",
            ),
            ({"subject": "ООО Заказчик"}, "debtor_name_not_grounded"),
            ({"body": "Другая редакция"}, "quote_not_in_current_revision"),
            ({"amount_rub": 123450}, "extracted_amount_differs"),
            ({"warning": "check_role"}, "claim_requires_review"),
            ({"map_status": "not_found", "inn": ""}, "identity_unresolved"),
            ({"news_status": "retracted"}, "publication_not_active"),
            (
                {"matches": json.dumps([dict(COMPANY, active="0")])},
                "unsupported_identity",
            ),
            ({"claimed_inn": "1234"}, "different_legal_entity"),
            ({"published": "2026-10-25T00:00:00+00:00"}, "document_postdates_claim"),
        ]:
            with self.subTest(changes=changes):
                result = index.assess(event(**changes), NOW)
                self.assertNotEqual(result["result"], "primary_fields_match")
                self.assertIn(reason, result["documents"][0]["reasons"])
        self.assertEqual(
            index.assess(event(source="archive-fns-debt"), NOW)["result"], "same_origin"
        )
        self.assertEqual(index.assess(event(), NOW, [DOC.url])["result"], "no_document")
        self.assertEqual(index.assess(event(), NOW, [URL])["result"], "blocked")
        cutoff = NOW.replace(day=5)
        self.assertIn(
            "document_fact_too_old",
            index.assess(event(), NOW, max_age_days=7)["documents"][0]["reasons"],
        )
        self.assertIn(
            "outside_cutoff", index.assess(event(), cutoff)["documents"][0]["reasons"]
        )
        changed = replace(DOC, amount=Decimal(1000), reference="amendment")
        self.assertEqual(
            EvidenceIndex([DOC, changed]).assess(event(), NOW)["result"], "conflict"
        )
        later = replace(changed, available=NOW.replace(day=7))
        self.assertEqual(
            EvidenceIndex([DOC, later]).assess(event(), NOW)["result"],
            "primary_fields_match",
        )

    def test_eis_mirror_does_not_confirm_supplier_or_winner(self):
        number = "1234567890123456789"
        doc = replace(
            DOC, kind="contract", origin="eis_mirror", reference=number, stage="E"
        )
        index = EvidenceIndex([doc])
        e = event(
            event_type="contract",
            quote=f"Договор {number}, поставщик (ИНН {INN}), 123,45 руб.",
        )
        self.assertEqual(
            index.assess(e, NOW)["documents"][0]["reasons"], ["mirror_only"]
        )
        self.assertEqual(index.assess(e, NOW)["result"], "candidate")
        ambiguous = dict(
            e,
            event_type="tender",
            quote=e["quote"]
            .replace(number, "извещение")
            .replace("поставщик", "заказчик"),
        )
        row = index.assess(ambiguous, NOW)["documents"][0]
        self.assertTrue(
            {
                "different_event_stage",
                "contract_id_not_grounded",
                "supplier_role_not_grounded",
            }
            <= set(row["reasons"])
        )
        self.assertEqual(
            EvidenceIndex([replace(doc, stage="ET")]).assess(e, NOW)["result"],
            "conflict",
        )
        self.assertEqual(
            index.assess(dict(e, inn="123", claimed_inn="123"), NOW)["result"],
            "conflict",
        )


def fixture(folder):
    name = "VO_OTKRDAN_6_test.xml"
    root = ET.Element("Файл", ИдФайл=name[:-4], ТипИнф="ОТКРДАННЫЕ6", КолДок="1")
    d = ET.SubElement(
        root, "Документ", ИдДок="doc1", ДатаСост="10.11.2026", ДатаДок="25.11.2026"
    )
    ET.SubElement(d, "СведНП", ИННЮЛ=INN, НаимОрг=NAME)
    ET.SubElement(
        d,
        "СведНедоим",
        СумНедНалог="123.45",
        СумПени="0.00",
        СумШтраф="0.00",
        ОбщСумНедоим="123.45",
    )
    raw = ET.tostring(root, encoding="utf-8")
    (folder / name).write_bytes(raw)
    data = {
        "member": name,
        "release": str(DAY),
        "retrieved_at": NOW.isoformat(),
        "url": fns_debt.release_url(DAY),
        "passport": fns_debt.PASSPORT,
        "limit": 1,
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    (folder / "provenance.json").write_text(json.dumps(data), encoding="utf-8")
    return folder / name


class ReceiptTests(unittest.TestCase):
    def test_validator_rechecks_revision_and_primary_document(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        xml = fixture(root)
        docs = list(load_archive(root))
        self.assertEqual(len(docs), 1)
        db = connect(root)
        self.addCleanup(db.close)
        schema = db.execute("SELECT current_schema() AS name").fetchone()["name"]
        self.addCleanup(db.execute, f"DROP SCHEMA {schema} CASCADE")
        q2 = "Компания открыла склад."
        data = event(body=QUOTE + " " + q2)
        save_publication(
            db, {k: data[k] for k in ("source", "url", "title", "body", "published")}
        )
        n = db.execute(
            "UPDATE news SET status='parsed' WHERE url=%s RETURNING id", (URL,)
        ).fetchone()["id"]
        for typ, q in (("tax", QUOTE), ("expansion", q2)):
            db.execute(
                """INSERT INTO events(news_id,event_type,subject,quote,inn,claimed_inn,map_status,matches)
                         VALUES (%s,%s,%s,%s,%s,%s,'mapped',%s)""",
                (n, typ, NAME, q, INN, INN, json.dumps([COMPANY])),
            )
        report = review.preview(db, URL, CFG, NOW, EvidenceIndex(docs))
        out = root / "test-settings.json"
        review.save_fact_settings(out, CFG, report, {docs[0].sha256: root})
        cfg = Settings.model_validate_json(out.read_text(encoding="utf-8")).model_dump()
        self.assertEqual(cfg["confirmed_urls"], [])
        self.assertEqual(len(cfg["confirmed_facts"]), 1)

        def verify(config, count):
            validator.run(db, config, NOW)
            rules.run(db, {"tax": {"risk": ["Проверка"], "why": "Риск задолженности"}})
            rows = db.execute(
                "SELECT event_type,is_valid,reason FROM events ORDER BY id"
            ).fetchall()
            self.assertEqual([r["is_valid"] for r in rows], [count, 0])
            self.assertEqual(
                db.execute(
                    "SELECT count(*) AS n FROM triggers WHERE active=1"
                ).fetchone()["n"],
                count,
            )
            if count:
                self.assertEqual(
                    json.loads(rows[0]["reason"])["evidence"]["verified_document"][
                        "sha256"
                    ],
                    docs[0].sha256,
                )
            return rows

        verify(CFG, 0)
        verify(cfg, 1)
        verify(dict(cfg, max_age_days=7), 0)
        verify(dict(cfg, blocked_urls=[docs[0].url]), 0)
        db.execute("UPDATE news SET body=body||' Уточнение.' WHERE id=%s", (n,))
        verify(cfg, 0)
        db.execute("UPDATE news SET body=%s WHERE id=%s", (data["body"], n))
        verify(cfg, 1)
        db.execute("UPDATE news SET status='retracted' WHERE id=%s", (n,))
        verify(cfg, 0)
        db.execute("UPDATE news SET status='parsed' WHERE id=%s", (n,))
        xml.write_bytes(xml.read_bytes() + b" ")
        verify(cfg, 0)
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            list(load_archive(root))
        with self.assertRaisesRegex(ValueError, "Нет проверенного"):
            review.save_fact_settings(
                root / "empty.json",
                CFG,
                review.preview(db, URL, CFG, NOW, EvidenceIndex([])),
                {},
            )
        self.assertFalse((root / "empty.json").exists())
