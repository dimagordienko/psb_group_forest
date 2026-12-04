import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
from zipfile import ZipFile

from engine.registry_exports import EisAdapter, FnsAdapter


CONTRACT = b"""<e:export xmlns:e="urn:eis" xmlns="urn:types"><e:contract>
<regNum>0165100003026000001</regNum><signDate>2026-12-04+07:00</signDate>
<price>120000000.00</price><currency><code>RUB</code></currency>
<suppliersInfo><supplierInfo><legalEntityRF><EGRULInfo>
<shortName>Sever</shortName><INN>7700000016</INN>
</EGRULInfo></legalEntityRF></supplierInfo></suppliersInfo>
</e:contract></e:export>"""


class ExportTests(unittest.TestCase):
    def test_eis_archive_pagination_and_correction_watermark(self):
        award = {
            "stage": "award",
            "purchase_number": "0165100003026000001",
            "lot": "1",
            "record_url": "https://example.org/protocol/lot-1",
            "supplier_name": "ООО «Север»",
            "supplier_inn": "7700000016",
            "price": "10000000",
            "currency": "RUB",
            "published": "2026-12-04T12:00:00+03:00",
        }
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            with ZipFile(folder / "0001.zip", "w") as archive:
                archive.writestr("contract.xml", CONTRACT)
                archive.writestr("result.json", json.dumps([award]))
            adapter = EisAdapter({"name": "eis", "directory": directory}, Mock())
            first = adapter.page(adapter.start_cursor())
            self.assertIn("ИНН 7700000016", first.items[0].publication.body)
            self.assertIn("120000000.00", first.items[0].publication.body)
            self.assertEqual(first.items[0].publication.published, "2026-12-04T00:00:00+07:00")
            second = adapter.page(adapter.start_cursor(first.next_cursor))
            self.assertEqual(second.items[0].publication.case_ref, "eis:award:0165100003026000001:1")
            self.assertIsNone(second.next_cursor)

            retraction = dict(award, retracted=True, reason="Протокол отменён")
            (folder / "0002.json").write_text(json.dumps([retraction]), encoding="utf-8")
            third = adapter.page(adapter.start_cursor(second.success_cursor))
            self.assertTrue(third.items[0].retracted)
            self.assertEqual(third.items[0].publication.url, award["record_url"])
            self.assertEqual(adapter.page(adapter.start_cursor(third.success_cursor)).items, [])

    def test_fns_cp1251_and_invalid_record(self):
        xml = """<?xml version="1.0" encoding="windows-1251"?>
        <EGRUL ДатаВыг="2026-12-05"><СвЮЛ ИНН="7700000016" ОГРН="1207700000001">
        <СвНаимЮЛ НаимЮЛПолн="Полное наименование"><СвНаимЮЛСокр НаимСокр="ООО Север"/></СвНаимЮЛ>
        <СвЗапЕГРЮЛ ГРН="2267700000001" ДатаЗап="2026-12-04">
        <ВидЗап НаимВидЗап="Изменение сведений о юридическом лице"/></СвЗапЕГРЮЛ>
        <СвЗапЕГРЮЛ ГРН="bad" ДатаЗап="2026-12-04"/></СвЮЛ></EGRUL>"""
        with TemporaryDirectory() as directory:
            Path(directory, "0001.xml").write_bytes(xml.encode("cp1251"))
            adapter = FnsAdapter({"name": "fns", "directory": directory}, Mock())
            page = adapter.page(adapter.start_cursor())
        self.assertEqual(page.skipped, 1)
        publication = page.items[0].publication
        self.assertEqual(publication.case_ref, "fns:egrul:2267700000001")
        self.assertEqual(publication.published, "2026-12-04T00:00:00+03:00")
        self.assertIn("ООО Север", publication.body)
