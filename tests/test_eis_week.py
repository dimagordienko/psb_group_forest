import json
import unittest
from datetime import date
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from engine.eis_week import fetch, publications
from engine.monitor import public_url

START, END = date(2026, 11, 29), date(2026, 12, 5)
ROW = {
    "reg_num": "123456789",
    "published_at": "2026-12-01T10:00:00+03:00",
    "suppliers": ["7700000016"],
    "stage": "E",
    "price": "1200000.50",
    "currency_code": "643",
}


class EisWeekTests(unittest.TestCase):
    def test_contract_link_retains_only_public_number(self):
        url = "https://zakupki.gov.ru/epz/contract/contractCard/common-info.html"
        self.assertEqual(
            public_url(url + "?reestrNumber=123&token=secret"),
            url + "?reestrNumber=123",
        )

    def test_selects_unique_eligible_contracts(self):
        items, skipped = publications(
            [
                ROW,
                ROW,
                dict(ROW, reg_num="2", stage="IN"),
                dict(ROW, reg_num="3", suppliers=[]),
                dict(ROW, reg_num="4", published_at="2026-11-28T00:00:00+03:00"),
            ],
            START,
            END,
            "eis-file",
        )
        self.assertEqual((len(items), skipped), (1, 3))
        self.assertEqual(items[0]["case_ref"], "eis:contract:123456789")
        self.assertIn("7700000016", items[0]["body"])
        self.assertIn("1200000.50", items[0]["body"])

    def test_week_query_and_pagination(self):
        with (
            patch("engine.eis_week.os.environ.get", return_value=None),
            patch(
                "engine.eis_week.download",
                side_effect=[
                    (b"[" + b",".join([b"{}"] * 100) + b"]", "utf8"),
                    (json.dumps([ROW]).encode(), "utf8"),
                ],
            ) as request,
        ):
            rows, capped = fetch(START, END, "50", 3)
        self.assertEqual((len(rows), capped), (101, False))
        query = parse_qs(urlsplit(request.call_args.args[0]).query)
        self.assertEqual(query["skip"], ["100"])
        self.assertEqual(query["region"], ["50"])
        self.assertTrue(query["published_after"][0].startswith("2026-11-29T"))
