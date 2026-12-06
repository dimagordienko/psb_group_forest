import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import psycopg
from psycopg import sql

from engine import monitor, news_preview
from engine.database import database_url, schema_for
from engine.llm import ProviderUnavailable
from tests.browser_notices import serve

NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)
TENDER = "ООО «Север» выиграло тендер на строительство за 120 млн рублей."


class NewsPreviewTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.schema = sql.Identifier(schema_for(root / "manual-preview"))
        self.addCleanup(self.drop_schema)
        self.enterContext(patch.object(monitor, "ROOT", root))
        clock = self.enterContext(patch.object(monitor, "datetime"))
        clock.now.return_value = NOW
        self.enterContext(patch.dict("os.environ", LLM_URL=""))
        self.url = self.enterContext(serve(monitor.Handler)) + "/api/news-preview"

    def drop_schema(self):
        with psycopg.connect(database_url()) as db:
            db.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(self.schema))

    def submit(self, text, **extra):
        request = Request(
            self.url,
            json.dumps({"text": text, "demo": True, **extra}).encode(),
            {"Content-Type": "application/json"},
        )
        with urlopen(request, timeout=20) as response:
            steps = [json.loads(line) for line in response]
        self.assertEqual(steps[-1]["stage"], "done")
        for step in steps:
            if step["state"] == "running":
                self.assertNotIn("duration_ms", step)
            else:
                self.assertGreaterEqual(step["duration_ms"], 0)
        return {step["stage"]: step for step in steps}

    def test_stage_and_total_times_on_early_stop(self):
        with patch.object(
            monitor, "perf_counter", side_effect=[1, 2, 2.125, 3, 3.0005, 4]
        ):
            steps = self.submit("Прогноз погоды на завтра.")
        self.assertEqual(steps["collect"]["duration_ms"], 125)
        self.assertEqual(steps["filter"]["duration_ms"], 0.5)
        self.assertEqual(steps["done"]["duration_ms"], 3000)
        self.assertNotIn("parse", steps)

    def test_reviewed_example_reaches_output_with_original_date(self):
        sample = news_preview.EXAMPLE
        with tempfile.TemporaryDirectory() as folder:
            empty = Path(folder) / "registry.csv"
            empty.write_text("inn,name,active,okved,region\n", encoding="utf8")
            with patch("engine.registry_update.active_registry", return_value=empty):
                steps = self.submit(
                    sample.body,
                    title=sample.title,
                    demo=False,
                    published="2026-03-27T14:52:45+03:00",
                )
        self.assertEqual(steps["validate"]["state"], "ok")
        self.assertIn("4824064673", steps["output"]["lines"][0])
        self.assertIn("Кредит на исполнение контракта", steps["output"]["lines"][0])

    def test_edits_do_not_inherit_archive_confirmation(self):
        sample = news_preview.EXAMPLE
        original = {
            "text": sample.body,
            "title": sample.title,
            "published": sample.published,
        }
        for change in (
            {"text": sample.body + " Исправление."},
            {"title": "Другая новость"},
            {"published": NOW.isoformat()},
            {"demo": True},
        ):
            item = news_preview.Input(**(original | change)).publication(NOW)
            self.assertEqual(item.source, "manual-preview")
            self.assertNotEqual(item.url, sample.url)

    def test_trust_checkbox_does_not_disable_example_replay(self):
        sample = news_preview.EXAMPLE
        with patch(
            "engine.registry_update.active_registry",
            return_value=news_preview.ROOT / "data/preview-registry.csv",
        ):
            for trusted in (False, True):
                steps = self.submit(
                    sample.body,
                    title=sample.title,
                    demo=False,
                    published=sample.published,
                    trusted=trusted,
                    at_publication=True,
                )
                self.assertEqual(steps["validate"]["state"], "ok")
                self.assertIn("4824064673", steps["output"]["lines"][0])
            today = self.submit(
                sample.body,
                title=sample.title,
                demo=False,
                published=sample.published,
                trusted=True,
                at_publication=False,
            )
            self.assertNotIn("score", today)
            self.assertIn("Проверять на дату публикации", today["done"]["message"])

    def test_manual_replay_changes_clock_without_granting_trust(self):
        args = {"published": news_preview.EXAMPLE.published, "at_publication": True}
        untrusted = self.submit(TENDER, **args)
        self.assertNotIn("score", untrusted)
        self.assertIn("не подтверждён", untrusted["validate"]["lines"][0])
        trusted = self.submit(TENDER, trusted=True, **args)
        self.assertEqual(trusted["output"]["state"], "ok")
        with self.assertRaises(HTTPError) as error:
            self.submit(TENDER, at_publication=True)
        self.assertEqual(error.exception.code, 400)

    def test_full_projection_and_rollback(self):
        steps = self.submit(TENDER, trusted=True)
        self.assertEqual(
            list(steps),
            [
                "collect",
                "filter",
                "parse",
                "map",
                "validate",
                "score",
                "rules",
                "output",
                "done",
            ],
        )
        self.assertIn("7700000016", steps["map"]["lines"][0])
        self.assertIn("180", steps["score"]["lines"][0])
        self.assertIn("Кредит на исполнение контракта", steps["output"]["lines"][0])
        with psycopg.connect(database_url()) as db:
            for table in ("news", "events", "triggers"):
                query = sql.SQL("SELECT count(*) FROM {}.{}").format(
                    self.schema, sql.Identifier(table)
                )
                self.assertEqual(db.execute(query).fetchone(), (0,))

    def test_filter_and_unconfirmed_stop_at_actual_stage(self):
        rejected = self.submit("Прогноз погоды на завтра.")
        self.assertEqual(rejected["filter"]["state"], "warning")
        self.assertNotIn("parse", rejected)
        unconfirmed = self.submit(TENDER)
        self.assertEqual(unconfirmed["validate"]["state"], "warning")
        self.assertNotIn("score", unconfirmed)

    def test_parser_failure(self):
        with patch("engine.llm.infer", side_effect=ProviderUnavailable("offline")):
            steps = self.submit(TENDER)
        self.assertEqual(steps["parse"]["state"], "error")
        self.assertNotIn("map", steps)

    def test_invalid_input(self):
        for text, extra in [
            ("   ", {}),
            ("x", {"published": "bad"}),
            ("x" * 30001, {}),
        ]:
            with self.assertRaises(HTTPError) as error:
                self.submit(text, **extra)
            self.assertEqual(error.exception.code, 400)
