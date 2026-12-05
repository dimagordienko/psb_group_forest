import json
import unittest
from datetime import datetime, timedelta, timezone

from engine.scoring import explain_score, rank_companies, score
from engine.validator import evaluate


NOW = datetime(2026, 12, 4, tzinfo=timezone.utc)
CFG = {
    "max_age_days": 30,
    "trusted_sources": ["demo", "news", "primary"],
    "confirmed_urls": [],
    "blocked_urls": [],
}
def event(
    event_id=1,
    *,
    event_type="tender",
    quote="ООО Север выиграло тендер за 12 млн рублей.",
    amount=12_000_000,
    case_ref="lot-1",
    published=NOW,
    event_date=None,
    source="demo",
    url=None,
    active="1",
    warning="",
    map_status="mapped",
):
    return {
        "id": event_id,
        "news_id": event_id,
        "event_type": event_type,
        "subject": "ООО Север",
        "object": "",
        "quote": quote,
        "claimed_inn": "7700000016",
        "sector": "",
        "amount_rub": amount,
        "weight": amount,
        "basis": "",
        "warning": warning,
        "map_status": map_status,
        "inn": "7700000016",
        "matches": json.dumps(
            [{"inn": "7700000016", "name": "ООО Север", "active": active}]
        ),
        "status": "pending",
        "is_valid": None,
        "reason": None,
        "approved": "[]",
        "source": source,
        "url": url or f"https://news.example/{event_id}",
        "published": published.isoformat() if published else None,
        "event_date": event_date.isoformat() if event_date else None,
        "case_ref": case_ref,
    }


def reason_code(decision):
    return json.loads(decision["reason"])["reason_code"]


class ValidatorTests(unittest.TestCase):
    def test_conflicting_amounts_block_both_reports(self):
        first = event(1)
        second = event(
            2,
            quote="ООО Север выиграло тендер за 13 млн рублей.",
            amount=13_000_000,
        )
        decisions = evaluate([first, second], CFG, NOW)

        self.assertEqual(
            {decision["status"] for decision in decisions.values()}, {"rejected"}
        )
        self.assertEqual(
            {reason_code(decision) for decision in decisions.values()},
            {"conflicting_amounts"},
        )

    def test_result_cancellation_rejects_original_and_correction(self):
        original = event(1)
        correction = event(
            2,
            quote="Победа отменена: ООО Север не выиграло закупку.",
            amount=None,
            warning="uncertain",
        )
        decisions = evaluate([original, correction], CFG, NOW)

        self.assertEqual(
            {decision["status"] for decision in decisions.values()}, {"rejected"}
        )
        self.assertEqual(
            {reason_code(decision) for decision in decisions.values()},
            {"result_cancelled"},
        )

    def test_stale_publication_is_rejected(self):
        stale = event(1, published=NOW - timedelta(days=31))
        decision = evaluate([stale], CFG, NOW)[1]

        self.assertEqual(decision["status"], "rejected")
        self.assertEqual(reason_code(decision), "invalid_date")

    def test_event_date_takes_precedence_over_publication_date(self):
        old_publication = event(
            1,
            published=NOW - timedelta(days=60),
            event_date=NOW - timedelta(days=2),
        )
        decision = evaluate([old_publication], CFG, NOW)[1]

        self.assertEqual(decision["status"], "validated")
        self.assertEqual(reason_code(decision), "validated")

    def test_inactive_company_is_rejected(self):
        inactive = event(1, active="0")
        decision = evaluate([inactive], CFG, NOW)[1]

        self.assertEqual(decision["status"], "rejected")
        self.assertEqual(reason_code(decision), "inactive")

    def test_primary_document_supersedes_conflicting_reprint(self):
        news = event(
            1,
            quote="ООО Север выиграло тендер за 12 млн рублей.",
            amount=12_000_000,
            source="news",
        )
        primary = event(
            2,
            quote="ООО Север выиграло тендер за 15 млн рублей.",
            amount=15_000_000,
            source="primary",
            url="https://zakupki.gov.ru/notice/lot-1",
        )
        decisions = evaluate([news, primary], CFG, NOW)

        self.assertEqual(decisions[2]["status"], "validated")
        self.assertEqual(reason_code(decisions[2]), "validated")
        self.assertEqual(decisions[1]["status"], "rejected")
        self.assertEqual(reason_code(decisions[1]), "superseded_by_primary")

    def test_blocked_primary_does_not_supersede_trusted_news(self):
        news = event(1, source="news")
        primary = event(
            2,
            quote="ООО Север выиграло тендер за 15 млн рублей.",
            amount=15_000_000,
            source="primary",
            url="https://zakupki.gov.ru/notice/lot-1",
        )
        cfg = dict(CFG, blocked_urls=[primary["url"]])

        decisions = evaluate([news, primary], cfg, NOW)

        self.assertEqual(decisions[1]["status"], "validated")
        self.assertEqual(decisions[2]["status"], "rejected")
        self.assertEqual(reason_code(decisions[2]), "blocked")

    def test_untrusted_cancellation_does_not_withdraw_validated_fact(self):
        original = event(1)
        correction = event(
            2,
            quote="Победа отменена: ООО Север не выиграло закупку.",
            amount=None,
            source="untrusted",
            warning="uncertain",
        )

        decisions = evaluate([original, correction], CFG, NOW)

        self.assertEqual(decisions[1]["status"], "validated")
        self.assertEqual(reason_code(decisions[2]), "unconfirmed")

    def test_multiple_primary_amounts_require_resolution(self):
        first = event(
            1,
            source="primary",
            url="https://zakupki.gov.ru/notice/lot-1",
        )
        second = event(
            2,
            quote="ООО Север выиграло тендер за 13 млн рублей.",
            amount=13_000_000,
            source="primary",
            url="https://zakupki.gov.ru/notice/lot-2",
        )
        decisions = evaluate([first, second], CFG, NOW)

        self.assertEqual(
            {reason_code(decision) for decision in decisions.values()},
            {"conflicting_amounts"},
        )

    def test_reprint_is_not_a_second_validated_fact(self):
        first = event(1)
        reprint = event(2, source="news", url="https://copy.example/1")
        decisions = evaluate([first, reprint], CFG, NOW)

        self.assertEqual(
            sum(decision["status"] == "validated" for decision in decisions.values()),
            1,
        )
        self.assertEqual(reason_code(decisions[2]), "duplicate")

    def test_ambiguous_mapping_needs_manual_review(self):
        ambiguous = event(1, map_status="ambiguous")
        decision = evaluate([ambiguous], CFG, NOW)[1]

        self.assertEqual(decision["status"], "needs_manual_review")
        self.assertIsNone(decision["is_valid"])

    def test_repeat_evaluation_is_idempotent(self):
        items = [event(1), event(2, url="https://copy.example/1")]

        self.assertEqual(evaluate(items, CFG, NOW), evaluate(items, CFG, NOW))

    def test_decision_persists_code_text_and_evidence(self):
        decision = evaluate([event(1)], CFG, NOW)[1]
        reason = json.loads(decision["reason"])

        self.assertEqual(reason["reason_code"], "validated")
        self.assertTrue(reason["reason_text"])
        self.assertEqual(reason["evidence"]["url"], "https://news.example/1")
        self.assertEqual(reason["evidence"]["amount_rub"], 12_000_000)


class ScoringTests(unittest.TestCase):
    def test_legacy_amount_extraction_api_is_preserved(self):
        self.assertEqual(
            score("tender", "ООО Север выиграло тендер за 1,2 млрд рублей.")[1],
            1_200_000_000,
        )

    def test_known_final_tender_price_adjusts_base_score(self):
        details = explain_score(
            {
                "status": "validated",
                "event_type": "tender",
                "quote": "ООО Север выиграло тендер за 120 млн рублей.",
                "amount_rub": 120_000_000,
            }
        )

        self.assertEqual(details["base_weight"], 90)
        self.assertEqual(details["amount_adjustment"], 2.0)
        self.assertEqual(details["score"], 180)
        self.assertEqual(details["scoring_version"], "1.0")

    def test_initial_procurement_price_is_not_used(self):
        details = explain_score(
            {
                "status": "validated",
                "event_type": "tender",
                "quote": "ООО Север выиграло тендер; начальная цена закупки 120 млн рублей.",
                "amount_rub": 120_000_000,
            }
        )

        self.assertIsNone(details["amount_rub"])
        self.assertEqual(details["amount_adjustment"], 1.0)
        self.assertEqual(details["score"], 90)

    def test_court_amount_only_affects_risk_base_weight(self):
        details = explain_score(
            {
                "status": "validated",
                "event_type": "court",
                "quote": "Суд взыскал с ООО Север 120 млн рублей.",
                "amount_rub": 120_000_000,
            }
        )

        self.assertEqual(details["score"], 90)
        self.assertIsNone(details["amount_rub"])

    def test_unknown_amount_is_not_zero_and_revenue_ratio_is_unknown(self):
        details = explain_score(
            {
                "status": "validated",
                "event_type": "tender",
                "quote": "ООО Север выиграло тендер.",
                "amount_rub": None,
            }
        )

        self.assertIsNone(details["amount_rub"])
        self.assertIsNone(details["scale_ratio"])
        self.assertEqual(details["score"], details["base_weight"])

    def test_non_validated_events_receive_no_score(self):
        for status in ("rejected", "needs_manual_review"):
            with self.subTest(status=status):
                self.assertIsNone(
                    explain_score(
                        {
                            "status": status,
                            "event_type": "tender",
                            "quote": "ООО Север выиграло тендер за 12 млн рублей.",
                            "amount_rub": 12_000_000,
                        }
                    )
                )

    def test_duplicate_products_and_reprints_count_once(self):
        first = {
            "id": 1,
            "inn": "7700000016",
            "event_type": "tender",
            "status": "validated",
            "quote": "ООО Север выиграло тендер за 12 млн рублей.",
            "amount_rub": 12_000_000,
            "published": NOW.isoformat(),
            "case_ref": "lot-1",
            "product": "Кредит",
        }
        product_copy = dict(first, id=2, product="Гарантия", url="https://copy.example/1")
        ranked = rank_companies(
            [first, product_copy], top_n=5, now=NOW
        )

        self.assertEqual(len(ranked), 1)
        self.assertEqual(ranked[0]["event_count"], 1)
        self.assertEqual(ranked[0]["score"], 135)

    def test_same_event_without_case_ref_deduplicates_by_quote(self):
        first = {
            "id": 1,
            "inn": "7700000016",
            "event_type": "tender",
            "status": "validated",
            "quote": "ООО Север выиграло тендер за 12 млн рублей.",
            "amount_rub": 12_000_000,
            "published": NOW.isoformat(),
        }
        copy = dict(first, id=2, url="https://copy.example/1")

        self.assertEqual(
            rank_companies([first, copy], now=NOW)[0]["event_count"], 1
        )

    def test_industry_fact_ranks_each_approved_company(self):
        industry = {
            "id": 1,
            "event_type": "industry",
            "status": "validated",
            "quote": "Запущена программа поддержки ОКВЭД 41.",
            "amount_rub": None,
            "published": NOW.isoformat(),
            "approved": json.dumps(
                [
                    {"inn": "7700000016", "name": "ООО Север"},
                    {"inn": "7700000023", "name": "ООО Липа"},
                ]
            ),
        }

        ranked = rank_companies([industry], now=NOW)

        self.assertEqual(
            {company["inn"] for company in ranked},
            {"7700000016", "7700000023"},
        )
        self.assertEqual({company["score"] for company in ranked}, {45})

    def test_ranking_is_stable_for_same_snapshot(self):
        events = [
            {
                "id": 1,
                "inn": "7700000016",
                "event_type": "tender",
                "status": "validated",
                "quote": "ООО Север выиграло тендер за 12 млн рублей.",
                "amount_rub": 12_000_000,
                "published": (NOW - timedelta(days=90)).isoformat(),
                "case_ref": "lot-1",
            }
        ]

        self.assertEqual(
            rank_companies(events, now=NOW),
            rank_companies(events, now=NOW),
        )
        self.assertEqual(
            rank_companies(events, now=NOW)[0]["events"][0]["decay_factor"], 0.5
        )

    def test_unknown_event_date_has_no_decay_input(self):
        details = explain_score(
            {
                "status": "validated",
                "event_type": "branch",
                "quote": "ООО Север открыло магазин.",
                "amount_rub": None,
            }
        )

        self.assertIsNone(details["evidence"]["event_date"])


if __name__ == "__main__":
    unittest.main()
