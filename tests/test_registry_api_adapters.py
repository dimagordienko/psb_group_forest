import json
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from engine.registry_api_adapters import ArbitrationAdapter, FsspAdapter


INN = "7707083893"
OTHER_INN = "7710140679"
KEY_ENV = "COLLECTOR_TEST_APICLICK_TOKEN"


def adapter_config(adapter, inns):
    return {"name": "test", "url": adapter.endpoint, "token_env": KEY_ENV, "inns": inns}


def api_page(records, page=1, pages=1):
    response = {
        "success": True,
        "found": bool(records),
        "data": records,
        "meta": {"page": page, "pages": pages},
    }
    return json.dumps(response).encode("utf-8"), "utf-8"


@patch.dict("os.environ", {KEY_ENV: "example-authorization-key"})
class RegistryApiAdaptersTests(unittest.TestCase):
    def test_arbitration_resumes_pages_and_advances_the_inn(self):
        record = {
            "case_number": "А40-83724/2022",
            "case_id": "9237a135-07a9-4efd-929e-a3d4f6d94bdc",
            "reg_date": "2022-04-20",
            "court": "АС города Москвы",
            "type_name": "Гражданское",
            "role": "respondent",
            "plaintiffs": [{"name": "ООО «Истец»", "inn": OTHER_INN}],
            "respondents": [{"name": "ООО «Ответчик»", "inn": INN}],
        }
        download = Mock(side_effect=[
            api_page([record], pages=2),
            api_page([{}], page=2, pages=2),
            api_page([{**record, "role": "plaintiff"}]),
        ])
        cfg = adapter_config(ArbitrationAdapter, [INN, OTHER_INN])
        adapter = ArbitrationAdapter(cfg, download)
        first = adapter.page(adapter.start_cursor())
        self.assertEqual(first.next_cursor, f"{INN}:2")
        publication = first.items[0].publication
        self.assertEqual(publication.published, "2022-04-20T00:00:00+03:00")
        self.assertEqual(publication.url, f"https://kad.arbitr.ru/Card/{record['case_id']}")
        self.assertEqual(publication.case_ref, "arbitration-А40-83724/2022")
        self.assertIn(f"Ответчики — ООО «Ответчик» (ИНН {INN})", publication.body)
        self.assertIn(f"Истцы — ООО «Истец» (ИНН {OTHER_INN})", publication.body)

        resumed = ArbitrationAdapter(cfg, download)
        second = resumed.page(resumed.start_cursor(first.next_cursor))
        self.assertEqual(second.skipped, 1)
        self.assertEqual(second.next_cursor, f"{OTHER_INN}:1")
        third = resumed.page(second.next_cursor)
        self.assertEqual(third.items[0].publication, publication)
        self.assertIsNone(third.next_cursor)
        requests = [json.loads(call.kwargs["data"]) for call in download.call_args_list]
        self.assertEqual(requests, [
            {"inn": INN, "page": 1}, {"inn": INN, "page": 2}, {"inn": OTHER_INN, "page": 1},
        ])
        self.assertEqual(download.call_args.kwargs["headers"]["Authorization"], "Bearer example-authorization-key")

    def test_fssp_requires_matching_company_and_preserves_identity_after_closure(self):
        record = {
            "debtor": {"name": "ООО «Север»", "inn": INN},
            "proceeding": {"number": "43971/22/77009-ИП", "date": "2022-04-22"},
            "subject": "Имущественное взыскание",
            "amount": 386160.79,
        }
        download = Mock(side_effect=[
            api_page([record, {**record, "debtor": {"name": "ООО «Север»", "inn": OTHER_INN}}]),
            api_page([{**record, "ended": {"date": "2024-08-29", "grounds": "ст. 47, ч. 1, п. 7"}}]),
        ])
        adapter = FsspAdapter(adapter_config(FsspAdapter, [INN]), download)
        first = adapter.page(adapter.start_cursor())
        self.assertEqual(first.skipped, 1)
        original = first.items[0].publication
        self.assertEqual(original.case_ref, "fssp-43971/22/77009-ИП")
        self.assertEqual(original.published, "2022-04-22T00:00:00+03:00")
        self.assertIn("386160.79 руб.", original.body)
        self.assertEqual(parse_qs(urlsplit(original.url).query)["is[ip_number]"], ["43971/22/77009-ИП"])

        collected = adapter.page(adapter.start_cursor()).items[0]
        self.assertEqual(collected.publication.url, original.url)
        self.assertEqual(collected.publication.case_ref, original.case_ref)
        self.assertEqual(collected.publication.published, "2024-08-29T00:00:00+03:00")
        self.assertIn("Основание — ст. 47, ч. 1, п. 7", collected.publication.body)
        self.assertFalse(collected.retracted)

    def test_invalid_provider_and_fssp_entrepreneur_are_rejected_before_sending_key(self):
        download = Mock()
        with self.assertRaises(ValueError):
            ArbitrationAdapter({**adapter_config(ArbitrationAdapter, [INN]), "url": "https://example.org"}, download)
        with self.assertRaises(ValueError):
            FsspAdapter(adapter_config(FsspAdapter, ["123456789012"]), download)
        download.assert_not_called()

    def test_api_failure_is_not_reported_as_empty_results(self):
        adapter = ArbitrationAdapter(
            adapter_config(ArbitrationAdapter, [INN]),
            Mock(return_value=(b'{"success":false,"data":[]}', "utf-8")),
        )
        with self.assertRaises(ValueError):
            adapter.page(adapter.start_cursor())
