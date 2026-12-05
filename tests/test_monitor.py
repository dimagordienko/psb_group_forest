import csv
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from engine.monitor import client_triggers, period_bounds, significance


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
            [(35, "low"), (65, "medium"), (180, "high")],
        )
        self.assertEqual(rows[1]["kind"], "risk")
        self.assertEqual(rows[0]["url"], "https://news.example/article")

    def test_significance_boundaries_and_unknown_score(self):
        for score, expected in (
            (None, "unknown"),
            (49, "low"),
            (50, "medium"),
            (74, "medium"),
            (75, "high"),
        ):
            with self.subTest(score=score):
                self.assertEqual(significance(score), expected)

    def test_stream_export_must_contain_client_fields(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "stream.csv"
            path.write_text("inn;company\n7700000016;ООО Север\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "отсутствуют поля"):
                client_triggers(path)

    def test_stats_period_supports_quick_ranges_and_explicit_dates(self):
        start, end = period_bounds({"period": ["7d"]})
        self.assertLess(start, end)
        self.assertAlmostEqual((end - start).total_seconds(), 7 * 86400, delta=2)
        start, end = period_bounds({
            "from": ["2026-12-01T00:00:00Z"],
            "to": ["2026-12-02T00:00:00Z"],
        })
        self.assertEqual(start.isoformat(), "2026-12-01T00:00:00+00:00")
        self.assertEqual(end.isoformat(), "2026-12-02T00:00:00+00:00")


if __name__ == "__main__":
    unittest.main()
