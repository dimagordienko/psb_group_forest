import unittest

from engine.monitor import client_rating
from engine.rules import current_policy, eligible, historical_product, rationale
from engine.scoring import tax_materiality


class ProductPolicy(unittest.TestCase):
    def setUp(self):
        self.policy = current_policy()
        self.tender = self.policy["tender"]
        self.guarantee = "Банковская гарантия"
        self.base = {
            "event_type": "tender",
            "kind": "sale",
            "product": self.guarantee,
            "quote": "Компания выиграла тендер.",
            "rationale": "Прежняя запись",
        }

    def test_execution_guarantee_needs_confirmed_requirement(self):
        for text, expected in (
            ("Требуется банковская гарантия исполнения контракта.", True),
            ("Независимая гарантия исполнения договора обязательна.", True),
            ("Банковская гарантия не требуется.", False),
            ("Не требуется банковская гарантия исполнения контракта.", False),
            ("Требуется обеспечение исполнения контракта.", False),
            ("Требуется банковская гарантия заявки.", False),
            (
                "Если требуется банковская гарантия исполнения контракта, уточните срок.",
                False,
            ),
            (
                "По другому договору требуется банковская гарантия исполнения контракта.",
                False,
            ),
            ("", False),
        ):
            with self.subTest(text=text):
                row = dict(self.base, quote=self.base["quote"] + " " + text)
                self.assertEqual(eligible(self.tender, self.guarantee, row), expected)
                self.assertEqual(
                    historical_product(row, self.policy) is not None, expected
                )

    def test_cash_must_be_an_independently_validated_event(self):
        for kind in ("contract", "jobs", "material_purchase", "tender"):
            self.assertNotIn("Накопительный счёт", self.policy[kind]["sale"])
            self.assertNotIn("Депозит", self.policy[kind]["sale"])
        cash = self.policy["cash"]
        self.assertEqual(set(cash["sale"]), {"Депозит", "Накопительный счёт"})
        self.assertNotEqual(
            rationale(cash, "Депозит"), rationale(cash, "Накопительный счёт")
        )
        self.assertEqual(self.policy["jobs"]["sale"], [])

    def test_archive_modes_preserve_prior_rationale_and_do_not_create_products(self):
        self.assertIsNone(historical_product(self.base, self.policy))
        old = historical_product(self.base, self.policy, recorded=True)
        self.assertEqual(
            (old["product"], old["rationale"], old["policy_view"]),
            (self.guarantee, "Прежняя запись", "recorded"),
        )
        approved = dict(self.base, product="Кредит на исполнение контракта")
        result = historical_product(approved, self.policy)
        self.assertEqual(result["recorded_rationale"], approved["rationale"])
        self.assertNotEqual(result["rationale"], approved["rationale"])
        self.assertEqual(approved["rationale"], "Прежняя запись")
        self.assertEqual(
            historical_product(dict(self.base, quote=""), self.policy)["policy_view"],
            "unassessed",
        )
        retail = dict(self.base, product="Эквайринг", event_type="branch")
        self.assertEqual(
            historical_product(retail, self.policy)["policy_view"], "unassessed"
        )
        self.assertEqual(
            historical_product(dict(retail, okved="47.11"), self.policy)["policy_view"],
            "current",
        )
        self.assertIsNone(historical_product(dict(retail, okved="41.20"), self.policy))

    def test_source_checked_tax_total_is_not_a_measure_of_relative_burden(self):
        source = "archive-fns-debt"
        quote = (
            "По данным ФНС на 01.11.2026 «Компания» (ИНН 7700000016) имеет задолженность перед ФНС "
            "в сумме 3.82 ₽ (основной долг 3.00, пени 0.82, штрафы 0.00)."
        )
        event = {
            "source": source,
            "inn": "7700000016",
            "quote": quote,
            "event_type": "tax",
        }
        ref = client_rating(event)
        self.assertEqual(
            ref["tax_materiality"],
            {
                "status": "unknown",
                "total_rub": "3.82",
                "as_of": "2026-11-01",
                "revenue_rub": None,
                "debt_to_revenue": None,
            },
        )
        for change in (
            {"source": "news"},
            {"inn": "7700000023"},
            {"quote": quote.replace("3.82", "3.83")},
            {"quote": quote.replace("01.11", "31.11")},
        ):
            with self.subTest(change=change):
                self.assertIsNone(tax_materiality({**event, **change})["total_rub"])
        other = client_rating(
            dict(
                event,
                quote=quote.replace("3.82", "100003.82").replace("3.00", "100003.00"),
            )
        )
        self.assertEqual(other["tax_materiality"]["total_rub"], "100003.82")
        self.assertEqual(other["score"], ref["score"])
        self.assertIsNone(other["tax_materiality"]["debt_to_revenue"])
