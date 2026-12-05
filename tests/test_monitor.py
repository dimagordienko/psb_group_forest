import csv
import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from engine.monitor import (
    client_history,
    client_triggers,
    prospect_history,
    significance,
)
from engine.pipeline_stats import period_bounds


class StatisticsPeriodTests(unittest.TestCase):
    def test_quick_and_explicit_periods(self):
        now = datetime(2026, 12, 6, tzinfo=timezone.utc)
        self.assertEqual(period_bounds({"period": ["7d"]}, now=now), (now - timedelta(days=7), now))
        self.assertEqual(period_bounds({"period": ["all"]}, now=now), (None, now))
        start, end = period_bounds(
            {"from": ["2026-12-01T00:00:00Z"], "to": ["2026-12-02"]}, now=now
        )
        self.assertEqual(start.isoformat(), "2026-12-01T00:00:00+00:00")
        self.assertEqual(end.isoformat(), "2026-12-02T00:00:00+00:00")

    def test_invalid_periods(self):
        now = datetime(2026, 12, 6, tzinfo=timezone.utc)
        for params in (
            {"period": ["unknown"]},
            {"to": ["not-a-date"]},
            {"from": ["2026-12-07"]},
        ):
            with self.subTest(params=params), self.assertRaises(ValueError):
                period_bounds(params, now=now)


class ClientTriggersTests(unittest.TestCase):
    fields = (
        "inn",
        "company",
        "region",
        "event_type",
        "kind",
        "product",
        "rationale",
        "quote",
        "source",
        "url",
        "published",
    )

    def write_stream(self, path, rows):
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=self.fields, delimiter=";")
            writer.writeheader()
            writer.writerows(rows)

    def test_client_rows_include_event_score_and_significance(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "stream.csv"
            self.write_stream(
                path,
                [
                    {
                        "inn": "7700000016",
                        "company": "ООО Север",
                        "region": "Москва",
                        "event_type": "jobs",
                        "kind": "sale",
                        "product": "Накопительный счёт",
                        "rationale": "Проверить потребность в резерве.",
                        "quote": "Компания увеличила число вакансий.",
                        "source": "Новости",
                        "url": "https://news.example/article?tracking=1",
                        "published": "2026-12-01",
                    },
                    {
                        "inn": "7700000016",
                        "company": "ООО Север",
                        "region": "Москва",
                        "event_type": "split",
                        "kind": "risk",
                        "product": "Проверить изменение структуры капитала",
                        "rationale": "Уточнить изменения обязательств.",
                        "quote": "Произошло разделение капитала.",
                        "source": "Новости",
                        "url": "https://news.example/risk",
                        "published": "2026-12-02",
                    },
                    {
                        "inn": "7700000016",
                        "company": "ООО Север",
                        "region": "Москва",
                        "event_type": "tender",
                        "kind": "sale",
                        "product": "Банковская гарантия",
                        "rationale": "Проверить условия контракта.",
                        "quote": "ООО Север выиграло тендер за 120 млн рублей.",
                        "source": "Новости",
                        "url": "https://news.example/tender",
                        "published": "2026-12-03",
                    },
                ],
            )

            rows = client_triggers(path)

        self.assertEqual(
            [(row["score"], row["significance"]) for row in rows],
            [(35, "low"), (65, "medium"), (180, "very_high")],
        )
        self.assertEqual(rows[1]["kind"], "risk")
        self.assertEqual(rows[0]["url"], "https://news.example/article")

    def test_saved_events_merge_products_and_keep_live_precedence(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            row = dict.fromkeys(self.fields, "")
            row.update(
                source="eis-file",
                inn="123",
                event_type="contract",
                product="A",
                quote="Контракт",
                url="https://zakupki.gov.ru/epz/contract/contractCard/common-info.html?reestrNumber=123",
            )
            for folder, rows in [
                ("live", [row]),
                ("eis-week-one", [dict(row, quote="Другая формулировка")]),
                (
                    "eis-month-two",
                    [
                        row,
                        dict(row, product="B"),
                        dict(row, source="eis-gosplan-test", product="test"),
                    ],
                ),
                ("demo", [dict(row, product="demo")]),
            ]:
                (root / folder).mkdir()
                self.write_stream(root / folder / "stream.csv", rows)
            log = root / "live/notifications.jsonl"
            log.write_text(json.dumps(dict(row, inn="999")) + "\n", encoding="utf8")
            all_rows = client_history(root, "all")
            self.assertEqual(len(all_rows), 3)
            self.assertEqual(len({r["event_key"] for r in all_rows}), 2)
            self.assertEqual(all_rows[0]["origin"], "Рабочий поток")
            self.assertEqual(len(client_history(root, "live")), 1)
            self.assertEqual(len(client_history(root, "archive")), 3)
            self.assertEqual(client_history(root, "demo")[0]["product"], "demo")

    def test_archive_candidates_survive_empty_live_and_duplicate_snapshot(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "demand-history/2026-12-05"
            folder.mkdir(parents=True)
            card = {
                "status": "hypothesis",
                "inn": "123",
                "region": "77",
                "proof": {"sector": "ИТ", "channels": ["eis"]},
            }
            report = {
                "regional": {
                    "as_of": "2026-12-05",
                    "opportunities": [card, {"status": "confirmed"}],
                }
            }
            for path in [folder / "report.json", root / "demand-history.json"]:
                path.write_text(json.dumps(report), encoding="utf8")
            result = prospect_history(root)
            self.assertFalse(result["has_live"])
            self.assertEqual(len(result["regional"]["opportunities"]), 1)

    def test_significance_boundaries_and_unknown_score(self):
        for score, expected in (
            (None, "unknown"),
            (49, "low"),
            (50, "medium"),
            (74, "medium"),
            (75, "medium"),
            (99.99, "medium"),
            (100, "high"),
            (139.99, "high"),
            (140, "very_high"),
        ):
            with self.subTest(score=score):
                self.assertEqual(significance(score), expected)

    def test_stream_export_must_contain_client_fields(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "stream.csv"
            path.write_text("inn;company\n7700000016;ООО Север\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "отсутствуют поля"):
                client_triggers(path)


if __name__ == "__main__":
    unittest.main()
