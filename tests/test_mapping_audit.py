import json
import tempfile
import unittest
from pathlib import Path

from engine import mapping_audit as audit


class MappingAuditTest(unittest.TestCase):
    def test_eis_keeps_missing_evidence_and_checks_supplier_role(self):
        events = [{"map_status": "mapped", "inn": "01"}]
        with tempfile.TemporaryDirectory() as work:
            path = Path(work)
            cards = path / "cards"
            cards.mkdir()
            journal = path / "snapshot.json"
            journal.write_text(
                json.dumps(
                    {"news": [{"url": u, "events": events} for u in ("a", "b", "c")]}
                )
            )
            source = [
                {"eis_url": "a", "legal_entity_suppliers": [{"inn": "01"}]},
                {
                    "eis_url": "b",
                    "legal_entity_suppliers": [{"inn": "02"}],
                    "customer": {"inn": "01"},
                },
            ]
            (cards / "a.json").write_text(json.dumps(source))
            reg = path / "registry.csv"
            reg.write_text("inn,name\n01,A\n02,B\n")
            metrics = audit.evaluate_eis(journal, cards, reg)["metrics"]
            self.assertEqual(
                (
                    metrics["correct_pairs"],
                    metrics["wrong_pairs"],
                    metrics["unverified_pairs"],
                ),
                (1, 1, 1),
            )
            self.assertEqual(metrics["missing_eligible_pairs"], 1)
            (cards / "b.json").write_text(
                json.dumps([{"eis_url": "a", "legal_entity_suppliers": []}])
            )
            with self.assertRaises(ValueError):
                audit.evaluate_eis(journal, cards, reg)

    def test_blind_index_does_not_remove_homonyms_or_use_expected_inn(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            registry = path / "registry.csv"
            registry.write_text(
                "inn,name,okved,active,region\n"
                "7700000016,ООО Север,41.20,1,77\n"
                "7700000023,ООО Север,41.20,1,50\n"
                "7700000048,ООО Запад,41.20,1,77\n",
                encoding="utf-8",
            )
            # Second company with the same name as a registered SME is outside the registry.
            xml = path / "input.xml"
            xml.write_text(
                '<Файл ТипИнф="ОТКРДАННЫЕ6">'
                '<Документ ИдДок="1"><СведНП ИННЮЛ="7700000016" НаимОрг="ООО Север"/></Документ>'
                '<Документ ИдДок="2"><СведНП ИННЮЛ="7700000030" НаимОрг="ООО Запад"/></Документ>'
                "</Файл>",
                encoding="utf-8",
            )
            result = audit.evaluate_fns(xml, registry, offset=0, limit=2)
            with self.assertRaises(ValueError):
                audit.evaluate_fns(xml, registry, offset=1, limit=2)
        explicit = result["metrics"]["explicit"]
        self.assertEqual((explicit["correct"], explicit["correct_abstentions"]), (1, 1))
        hidden = result["metrics"]["legal_name_only"]
        self.assertEqual(
            (hidden["eligible"], hidden["misses"], hidden["false_links"]), (1, 1, 1)
        )
        self.assertEqual(hidden["precision"], 0)
        self.assertEqual(hidden["status"], {"ambiguous": 1, "mapped": 1})
        self.assertIsNone(audit.metrics([])["precision"])
        self.assertIsNone(audit.metrics([])["recall_eligible"])

    def test_sample_is_deterministic_and_unknown_identity_is_excluded(self):
        def row(n, events=None, passed=False):
            return {
                "url": f"https://example.org/{n}",
                "passed": passed,
                "events": events or [],
            }

        mixed = [{"map_status": "ambiguous"}, {"map_status": "mapped", "inn": "01"}]
        rows = [row(i) for i in range(14)] + [
            row(100, mixed, True),
            row(101, mixed, True),
            row(102, mixed, True),
        ]
        snapshot = {"news": rows}
        sample = audit.news_sample(snapshot)
        self.assertEqual(sample, audit.news_sample({"news": list(reversed(rows))}))
        self.assertEqual(len(sample), 15)
        with self.assertRaises(ValueError):
            audit.news_sample({"news": [*rows, rows[0]]})
        annotations = [{"url": r["url"], "relevance": "none"} for r in sample]
        # A reference without a source cannot be used to score system precision.
        proofs = {
            "100": {"reference_inn": "01", "reference_url": "https://example.org/a"},
            "101": {"reference_inn": "09", "reference_url": "https://example.org/b"},
            "102": {"reference_inn": "01"},
        }
        for a in annotations:
            a.update(proofs.get(a["url"].split("/")[-1], {}))
        with self.assertRaises(ValueError):
            audit.evaluate_news(snapshot, annotations[:-1])
        with self.assertRaises(ValueError):
            audit.evaluate_news(snapshot, annotations, {})
        result = audit.evaluate_news(
            snapshot, annotations, {r["url"]: False for r in sample}
        )
        self.assertEqual(result["baseline"]["rejected"], {"none": 12})
        self.assertEqual(
            result["current_filter_by_baseline_group"]["mapped"]["rejected"],
            {"none": 3},
        )
        summary = result["identity"]
        self.assertEqual(
            (summary["verified"], summary["unverified"], summary["precision_verified"]),
            (2, 1, 0.5),
        )
