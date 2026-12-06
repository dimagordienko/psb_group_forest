import io
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

from engine import fns_debt as debt
from engine.parser import extract

DAY = date(2026, 11, 25)
NAME = "VO_OTKRDAN_6_test.xml"


def fixture():
    root = ET.Element("Файл", ИдФайл=NAME[:-4], ТипИнф="ОТКРДАННЫЕ6", КолДок="2")
    for i, amount in enumerate(("0.00", "15.50")):
        d = ET.SubElement(
            root,
            "Документ",
            ИдДок=f"doc-{i}",
            ДатаСост="01.11.2026",
            ДатаДок="25.11.2026",
        )
        ET.SubElement(d, "СведНП", ИННЮЛ="7700000016", НаимОрг='ООО "Север"')
        ET.SubElement(
            d,
            "СведНедоим",
            СумНедНалог="0.00",
            СумПени=amount,
            СумШтраф="0.00",
            ОбщСумНедоим=amount,
        )
    return ET.tostring(root, encoding="utf-8")


class FnsDebt(unittest.TestCase):
    def test_replay_preserves_registry_and_checks_origin(self):
        from engine import registry_update

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            saved = root / "run"
            saved.mkdir()
            meta = {
                "changed": "2026-11-10",
                "valid_until": "2026-12-10",
                "url": "https://file.nalog.ru/opendata/7707329152-rsmp/data-10112026-structure-12052026.zip",
            }
            debt.write(root / "active.json", meta)
            snapshot = registry_update.snapshot(root, registry_update.Release(**meta))
            snapshot.parent.mkdir()
            snapshot.touch()
            self.assertEqual(debt.registry_for(saved, DAY, root), snapshot)
            debt.write(root / "active.json", dict(meta, changed="2026-12-10"))
            self.assertEqual(debt.registry_for(saved, DAY, root), snapshot)
            debt.write(
                saved / "registry-release.json",
                dict(
                    meta,
                    url="https://other.invalid/file.zip",
                    evaluation_date=DAY.isoformat(),
                ),
            )
            with self.assertRaises(ValueError):
                debt.registry_for(saved, DAY, root)

    def test_limit_zero_amount_date_and_role(self):
        self.assertEqual(debt.publications(fixture(), NAME, DAY, 1), ([], ["doc-0"]))
        (pub,), skipped = debt.publications(fixture(), NAME, DAY, 2)
        self.assertEqual(skipped, ["doc-0"])
        self.assertTrue(pub["url"].endswith(".zip#doc-1"))
        self.assertIn("01.11.2026", pub["body"])
        self.assertIn("основной долг 0.00, пени 15.50", pub["body"])
        self.assertTrue(pub["published"].startswith("2026-11-25"))
        rules = json.loads(
            (debt.ROOT / "config/rules.yaml").read_text(encoding="utf-8")
        )
        (event,) = extract(pub["body"], rules)
        self.assertEqual(
            (event["event_type"], event["claimed_inn"], event["warning"]),
            ("tax", "7700000016", ""),
        )
        self.assertNotIn("sale", rules[event["event_type"]])

    def test_malformed_data_never_produces_publications(self):
        for field, value in (
            ("ИННЮЛ", "123"),
            ("ОбщСумНедоим", "333.00"),
            ("СумПени", "-1.00"),
            ("ДатаСост", "28.12.2026"),
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                root = ET.fromstring(fixture())
                next(e for e in root.iter() if field in e.attrib).set(field, value)
                debt.publications(ET.tostring(root, encoding="utf-8"), NAME, DAY, 2)

    def test_range_extraction_crc_and_origin(self):
        dest = io.BytesIO()
        with ZipFile(dest, "w", compression=ZIP_DEFLATED) as z:
            z.writestr(NAME, fixture())
        url = debt.release_url(DAY)

        def verify(data, location):
            def receive(request, **kwargs):
                lo, hi = map(int, request.headers["Range"][6:].split("-"))
                r = io.BytesIO(data[lo : hi + 1])
                r.status, r.geturl = 206, lambda: location
                r.headers = {"Content-Range": f"bytes {lo}-{hi}/{len(data)}"}
                return r

            with patch.object(debt, "urlopen", side_effect=receive):
                return debt.fetch_first(url)

        original = dest.getvalue()
        self.assertEqual(verify(original, url), (NAME, fixture()))
        with self.assertRaises(ValueError):
            verify(original, "https://other.invalid/file.zip")
        damaged = bytearray(original)
        damaged[14] ^= 1
        with self.assertRaises(ValueError):
            verify(damaged, url)
