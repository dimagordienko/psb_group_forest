import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from engine import company_contacts as contacts, contact_worker as worker

NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)
INN = "7700000016"


class Contacts(unittest.TestCase):
    def test_extract_identity_and_field(self):
        header = "ИНН 7 7 0 0 0 0 0 0 1 6 "
        text = header + "Адрес электронной почты 12 Адрес электронной почты OFFICE@EXAMPLE.ORG"
        self.assertEqual(contacts.registry_email(text, INN), "office@example.org")
        self.assertEqual(contacts.registry_email(
            header + "Адрес электронной почты 9 E-mail INFO@EXAMPLE.ORG", INN
        ), "info@example.org")
        self.assertIsNone(contacts.registry_email(header + "Представитель person@example.org", INN))
        with self.assertRaises(ValueError):
            contacts.registry_email(text, "7700000023")

    def test_publication_requires_direct_attribution(self):
        line = "ООО «Пример» ИНН 7700000016. Контакты компании 8 (495) 123-45-67, info@example.org"
        values = contacts.published_contacts(line + "\n" + line, INN)
        self.assertEqual([c["value"] for c in values], ["info@example.org", "+74951234567"])
        for bad in [line + " ИНН 7700000023", line + " заказчик", line + " редакция",
                    line.replace(INN, "7700000023"), line.replace("Контакты компании", "Автор")]:
            self.assertEqual(contacts.published_contacts(bad, INN), [])

    def test_tax_section_ignores_officers_but_rejects_conflicting_header(self):
        body = ("Адрес электронной почты 9 E-mail INFO@EXAMPLE.ORG "
                "Сведения о лице, имеющем право ИНН 123456789012 "
                "ИНН юридического лица 7700000016")
        self.assertEqual(contacts.registry_email(body, INN), "info@example.org")
        with self.assertRaises(ValueError):
            contacts.registry_email("ИНН 7700000023 " + body, INN)
        self.assertIsNone(contacts.registry_email(
            "ИНН 7700000016 Сведения о филиалах Адрес электронной почты branch@example.org", INN
        ))

    def test_cache_exact_identity_expiry_and_chat_exclusion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worker.save(root, {INN: dict(status="found", email="info@example.org", checked=NOW.isoformat())})
            rows = [dict(inn=INN), dict(inn="7700000023"), dict(inn="123"),
                    dict(inn="7700000023", source="chat:sample",
                         quote="ИНН 7700000023 Контакты компании chat@example.org")]
            contacts.attach(rows, root, NOW)
            self.assertEqual([len(r["contacts"]) for r in rows], [1, 0, 0, 0])
            contacts.attach(rows, root, NOW + timedelta(days=31))
            self.assertFalse(rows[0]["contacts"])

    @patch.object(worker.time, "sleep")
    @patch.object(worker, "extract_text", return_value="ИНН 7700000016 Адрес электронной почты info@example.org")
    @patch.object(worker, "request")
    def test_lookup_requires_exact_search_result(self, request, extract, sleep):
        key = "12345678"
        request.side_effect = [{"t": key}, {"rows": [{"i": INN, "k": "ul", "t": key}]},
                               {"t": key}, {"status": "ready"}, b"pdf"]
        self.assertEqual(worker.lookup(INN), "info@example.org")
        request.side_effect = [{"t": key}, {"rows": [{"i": "7700000023", "k": "ul", "t": key}]}]
        with self.assertRaises(ValueError):
            worker.lookup(INN)
        extract.assert_called_once()

    @patch.object(worker.time, "sleep")
    @patch.object(worker, "lookup", return_value=None)
    def test_one_request_per_legal_entity(self, lookup, sleep):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = [dict(inn=INN), dict(inn=INN), dict(inn="123")]
            with patch.object(worker, "datetime") as clock:
                clock.now.return_value = NOW
                worker.refresh(root, rows)
                worker.refresh(root, rows)
            lookup.assert_called_once_with(INN)
            self.assertEqual(contacts.load(root)[INN]["status"], "missing")
