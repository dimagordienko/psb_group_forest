import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from engine import llm
from engine.contracts import Fact, ModelResponse

RULES = {"contract": {"pattern": "договор"}}
QUOTE = "ООО «Липа» подписало договор на 2 млн рублей."
FACT = {
    "event_type": "contract",
    "subject": "ООО «Липа»",
    "object": "договор",
    "quote": QUOTE,
    "claimed_inn": "",
    "sector": "",
    "warning": "",
}


def response(content):
    return io.BytesIO(
        json.dumps(
            {
                "choices": [
                    {
                        "message": {"content": json.dumps(content)},
                        "finish_reason": "stop",
                    }
                ],
            }
        ).encode()
    )


class LLMTests(unittest.TestCase):
    def test_checks_evidence_and_calculates_amount(self):
        with (
            patch.dict(
                "os.environ",
                LLM_URL="https://example.invalid/chat",
                LLM_MODEL="example",
            ),
            patch.object(
                llm, "open_request", return_value=response({"events": [FACT]})
            ),
        ):
            events = list(llm.infer(QUOTE.replace("2 млн", "2\u00a0млн"), RULES))
        self.assertEqual(events[0]["amount_rub"], 2_000_000)
        self.assertEqual(events[0]["quote"], QUOTE)

    def test_drops_unsupported_identity_and_rejects_fabricated_quote(self):
        fact = Fact.model_validate(
            dict(FACT, subject="ООО «Дуб»", claimed_inn="1234567890")
        )
        event = llm.grounded_fact(fact, QUOTE, RULES)
        self.assertEqual(
            (event["subject"], event["claimed_inn"], event["warning"]),
            ("", "", "check_role"),
        )
        with self.assertRaisesRegex(llm.ModelError, "unsupported quote"):
            llm.grounded_fact(fact, "Другая новость", RULES)

    def test_retries_short_rate_limit(self):
        failure = HTTPError(
            "https://example.invalid", 429, "", {"Retry-After": "1"}, None
        )
        with (
            patch.object(
                llm, "open_request", side_effect=[failure, response({"events": []})]
            ),
            patch.object(llm.time, "sleep") as sleep,
        ):
            result = llm.complete("https://example.invalid", {}, {})
        sleep.assert_called_once_with(1)
        self.assertEqual(result.events, [])

    def test_excessive_retry_after_defers_to_next_cycle(self):
        failure = HTTPError(
            "https://example.invalid", 429, "", {"Retry-After": "90"}, None
        )
        with (
            patch.object(llm, "open_request", side_effect=failure) as request,
            patch.object(llm.time, "sleep") as sleep,
            self.assertRaisesRegex(llm.ProviderUnavailable, "HTTP 429"),
        ):
            llm.complete("https://example.invalid", {}, {})
        request.assert_called_once()
        sleep.assert_not_called()

    def test_long_publication_checks_all_chunks_and_deduplicates(self):
        full_text = ("Вступление. " * 1500) + QUOTE
        with (
            patch.dict(
                "os.environ",
                LLM_URL="https://example.invalid/chat",
                LLM_MODEL="example",
            ),
            patch.object(
                llm,
                "complete",
                side_effect=lambda url, p, headers: ModelResponse.model_validate(
                    {
                        "events": [FACT, FACT]
                        if QUOTE in p["messages"][1]["content"]
                        else []
                    }
                ),
            ) as complete,
        ):
            events = list(llm.infer(full_text, RULES))
        self.assertGreater(complete.call_count, 1)
        self.assertEqual(len(events), 1)
