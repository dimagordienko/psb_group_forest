import os
import unittest
from unittest.mock import patch

from engine import llm, parser
from engine.contracts import Fact, ModelResponse
from engine.monitor import client_rating
from engine.scheduler import ROOT, read

RULES = read(ROOT / "config/rules.yaml")


class Risk(unittest.TestCase):
    def test_stages_and_roles(self):
        for kind, text, level in [
            ("lawsuit", "ООО «Исток» подало иск к ООО «Берег».", "medium"),
            ("court", "Арбитражный суд постановил взыскать с ООО «Берег» долг.", "medium"),
            ("court", "ООО «Берег» стало должником по решению суда.", "medium"),
            ("tax", "ООО «Берег» накопило налоговую задолженность.", "medium"),
            ("bankruptcy_petition", "Банк подал заявление о банкротстве ООО «Берег».", "medium"),
            ("observation", "В отношении ООО «Берег» введена процедура наблюдения.", "high"),
            ("observation", "Суд ввёл наблюдение в отношении ООО «Берег».", "high"),
            ("bankruptcy", "Суд признал ООО «Берег» банкротом.", "very_high"),
            ("bankruptcy", "Суд признал банкротом ООО «Берег».", "very_high"),
            ("bankruptcy", "ООО «Берег» признано банкротом.", "very_high"),
        ]:
            with self.subTest(text=text):
                event, = parser.extract(text, RULES)
                self.assertEqual((event["event_type"], event["subject"], event["warning"]),
                                 (kind, "ООО Берег", ""))
                self.assertEqual(client_rating(event)["significance"], level)

    def test_uncertain_or_wrong_role_never_automatic(self):
        for text in [
            "Суд не признал ООО «Берег» банкротом.",
            "Банк намерен подать заявление о банкротстве ООО «Берег».",
            "ООО «Берег» подало иск к неизвестному ответчику.",
            "Суд взыскал с ООО «Берег» и ООО «Море» долг.",
            "Взыскание с ООО «Берег» отменено.",
            "ООО «Исток» требует обанкротить ООО «Берег».",
            "Иск против ООО «Берег» отклонён.",
            "С ООО «Берег» пытаются взыскать долг.",
            "ООО «Берег» погасило налоговую задолженность.",
            "В отношении ООО «Берег» возможно будет введено наблюдение.",
            "Суд признал ООО «Берег» кредитором по делу о признании фирмы банкротом.",
        ]:
            with self.subTest(text=text):
                self.assertFalse(any(not e["warning"] for e in parser.extract(text, RULES)))

    def test_model_cannot_swap_parties_or_crop_negation(self):
        quote = "ООО «Исток» подало иск к ООО «Берег»"
        fact = Fact(event_type="lawsuit", subject="ООО Исток", object="", quote=quote,
                    claimed_inn="", sector="", warning="")
        self.assertEqual(llm.grounded_fact(fact, quote, RULES)["warning"], "check_role")
        fact.subject = "ООО Берег"
        self.assertTrue(llm.grounded_fact(fact, "Опровергли, что " + quote, RULES)["warning"])

    @patch.dict(os.environ, LLM_URL="https://example.invalid", LLM_MODEL="test")
    def test_missing_model_risk_and_duplicate(self):
        quote = "Суд признал ООО «Берег» банкротом."
        fact = Fact(event_type="bankruptcy", subject="ООО Берег", object="", quote=quote,
                    claimed_inn="", sector="", warning="uncertain")
        for facts, warning in [([], ""), ([fact], "uncertain")]:
            with patch.object(llm, "complete", return_value=ModelResponse(events=facts)):
                event, = llm.infer(quote, RULES)
                self.assertEqual(event["warning"], warning)
