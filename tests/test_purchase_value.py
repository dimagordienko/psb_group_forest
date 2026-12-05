import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

from engine import demand, demand_replay, purchase_value
from engine.eis_source import EisApiAdapter
from tests.test_eis_week import ROW


class PurchaseValueTests(unittest.TestCase):
    def test_live_value_and_conflicting_revision(self):
        raw = dict(ROW, purchase_number="234", okpd2=["21.20"])
        cursor = json.dumps(
            ["2026-11-29T00:00:00+03:00", "2026-12-05T15:00:00+03:00", 0]
        )

        def read(rows):
            request = Mock(return_value=(json.dumps(rows).encode(), "utf8"))
            with patch.dict("os.environ", GOSPLAN_API_KEY="test"):
                adapter = EisApiAdapter(
                    {"name": "eis-gosplan", "region": "04"}, request
                )
            return adapter.page(cursor).items[0].publication.body

        meta = json.loads(read([raw, raw]).split(demand.META)[1])
        self.assertEqual(
            (meta["contract_id"], meta["amount"]), (ROW["reg_num"], ROW["price"])
        )
        self.assertNotIn(demand.META, read([raw, dict(raw, price="99")]))

    def test_complete_and_partial(self):
        a = {
            "notice": "1",
            "region": "04",
            "contract_id": "a",
            "amount": "10.01",
            "codes": ["21.20"],
        }
        b = dict(a, notice="2", contract_id="b", amount="15.01")
        c = dict(b, contract_id="c", amount="5.01")

        def compare(*rows):
            return purchase_value.summarize(
                rows, "04", demand.PHARMA, {"1"}, {"2"}, demand.classify
            )

        result = compare(
            a,
            b,
            c,
            c,
            dict(c, region="77", amount="99"),
            dict(c, contract_id="d", codes=["19.20"]),
        )
        self.assertEqual(
            (result["before"], result["current"], result["change"]),
            ("10.01", "20.02", 100.0),
        )
        for bad in [
            {"amount": None},
            {"amount": "NaN"},
            {"codes": ["21.20", "19.20"]},
            {"codes": ["21.20", "99"]},
            {"codes_complete": False},
            {"contract_id": None},
            {"amount": "-3"},
        ]:
            result = compare(a, b, dict(c, **bad))
            self.assertIsNone(result["current"])
            self.assertIsNone(result["change"])
        self.assertIsNone(compare(a, b, dict(b, amount="11"))["current"])
        self.assertIsNone(compare(b)["before"])

    def test_legacy_input_enriched_only_on_exact_match(self):
        end = date(2026, 12, 5)
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(demand_replay, "RUNTIME", Path(temp)),
        ):
            folder = Path(temp)
            archive = folder / "eis-month" / str(end)
            (archive / "cards").mkdir(parents=True)
            (archive / "cards" / "one.json").write_text(
                json.dumps(
                    [{"reg_num": "123", "contract_products": [{"okpd2": "21.20"}]}]
                ),
                encoding="utf8",
            )
            (archive / "contracts.json").write_text(
                json.dumps(
                    [
                        {
                            "reg_num": "123",
                            "price": "30.50",
                            "notice": "1",
                            "region": "04",
                            "suppliers": [],
                            "title": "sample",
                            "published_at": "2026-12-01",
                            "official": "https://example.org",
                        }
                    ]
                ),
                encoding="utf8",
            )
            old = {
                "notice": "1",
                "region": "04",
                "suppliers": [],
                "text": "sample",
                "date": "2026-12-01",
                "url": "https://example.org",
                "codes": ["21.20"],
            }
            changed = dict(old, text="other")
            original = json.dumps({"contracts": [old, changed]})
            target = folder / "inputs.json"
            target.write_text(original, encoding="utf8")
            first, second = demand_replay.snapshot(end, folder, False)["contracts"]
            self.assertEqual((first["contract_id"], first["amount"]), ("123", "30.50"))
            self.assertEqual(second, changed)
            self.assertEqual(target.read_text(encoding="utf8"), original)
