import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine import history_loader, llm, mapper, parser
from engine.contracts import Fact
from engine.validator import evaluate
from tests.test_validator_scoring import CFG, NOW, event

ROOT = Path(__file__).resolve().parents[1]
RULES = json.loads((ROOT / "config/rules.yaml").read_text(encoding="utf8"))


class Brands(unittest.TestCase):
    def setUp(self):
        self.reg = mapper.Registry(ROOT / "data/demo.csv")

    def match(self, name, **kw):
        return self.reg.match(
            {"subject": name, "claimed_inn": "", "sector": "", "event_type": "contract"}
            | kw
        )

    def test_unique_or_ambiguous(self):
        status, rows = self.match("СЕВЁР")
        self.assertEqual((status, rows[0]["inn"]), ("mapped", "7700000016"))
        self.assertEqual(self.match("АО Север")[0], "not_found")
        status, rows = self.match("Волна")
        self.assertEqual((status, len(rows)), ("ambiguous", 2))
        self.assertEqual(self.match("Север", claimed_inn="7700000023")[0], "conflict")

    def test_long_name_and_alias_filtered_registry(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "r.csv"
            p.write_text(
                "inn,name,active,okved,region,aliases\n7700000016,Общество с ограниченной ответственностью Север,1,41,77,ООО Альфа\n",
                encoding="utf8",
            )
            self.reg = mapper.Registry(p, (set(), {"альфа"}, set()))
            for name in ("ООО Север", "Альфа"):
                self.assertEqual(self.match(name)[0], "mapped")

    def test_explicit_owner_only(self):
        text = "Бренд «Мост» принадлежит ООО «Север»"
        status, rows = self.match("Мост", body=text)
        self.assertEqual((status, rows[0]["link_quote"]), ("mapped", text))
        self.assertEqual(
            self.match("Мост", body="«Мост» подписал договор с ООО «Север»")[0],
            "not_found",
        )
        self.assertEqual(
            self.match("Мост", body=text + ". Бренд «Мост» принадлежит ООО «Липа»")[0],
            "ambiguous",
        )

    def test_catalog(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "brands.json"
            item = {
                "brand": "Мост",
                "inn": "7700000016",
                "source_url": "https://example.org/legal",
            }
            p.write_text(json.dumps([item]), encoding="utf8")
            operators = mapper.directory(p)["мост"]
            self.assertEqual(
                self.match("Мост", operators=operators)[1][0]["method"], "directory"
            )
            self.assertEqual(
                self.match("Мост", operators=operators, claimed_inn="7700000023")[0],
                "conflict",
            )
            p.write_text(json.dumps([dict(item, inn="0000000000")]), encoding="utf8")
            with self.assertRaises(ValueError):
                mapper.directory(p)

    def test_manual_even_for_trusted(self):
        for method in ("brand", "directory", "article", "legal"):
            row = event()
            row["matches"] = json.dumps([{"active": "1", "method": method}])
            self.assertEqual(
                evaluate([row], CFG, NOW)[1]["status"],
                "validated" if method == "legal" else "needs_manual_review",
            )

    def test_winner_not_customer(self):
        quote = "«Север» выиграл торги для ООО «Липа» ИНН 7700000023."
        fact = next(parser.extract(quote, RULES))
        self.assertEqual((fact["subject"], fact["claimed_inn"]), ("Север", ""))
        model = Fact(
            event_type="tender",
            subject="ООО Липа",
            claimed_inn="7700000023",
            quote=quote,
            object="",
            warning="",
            sector="",
        )
        corrected = llm.grounded_fact(model, quote, RULES)
        self.assertEqual(
            (corrected["subject"], corrected["claimed_inn"], corrected["warning"]),
            ("Север", "", "check_role"),
        )

    def test_word_order(self):
        for text, name in [
            ("Победителем аукциона стало липецкое ООО «СК «Север».", "ООО СК Север"),
            ("Агентство Arena (группа АДВ) выиграло тендер.", "Arena"),
            ("Выручка компании «Волна» выросла.", "Волна"),
            ("Компания Луч выиграла торги.", "Луч"),
        ]:
            self.assertEqual(next(parser.extract(text, RULES))["subject"], name)

    def test_exclusions(self):
        for text in (
            "Форвард подписал контракт с клубом.",
            "Внешнеторговый оборот региона вырос.",
        ):
            self.assertFalse(list(parser.extract(text, RULES)))
        self.assertTrue(
            list(
                parser.extract(
                    "«Север» подписал контракт на поставку экипировки хоккеистам.",
                    RULES,
                )
            )
        )

    def test_reprocess_does_not_download(self):
        with (
            patch(
                "sys.argv",
                [
                    "history_loader",
                    "--year",
                    "2024",
                    "--reprocess",
                    "--out",
                    str(ROOT / "config/brands.json"),
                ],
            ),
            patch.object(history_loader, "refresh") as download,
            patch.object(history_loader, "replay", return_value=0) as replay,
        ):
            self.assertEqual(history_loader.main(), 0)
            download.assert_not_called()
            self.assertTrue(replay.call_args.kwargs["fresh"])
