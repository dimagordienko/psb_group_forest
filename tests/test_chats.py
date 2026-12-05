import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from engine import chats, llm, mapper, parser, provider, scheduler, scoring
from engine.contracts import ModelResponse

NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
RULES = scheduler.read(scheduler.ROOT / "config/rules.yaml")
FOCUS = "ООО «Север» закупило материалы на новый объект."
DETAIL = "В Москве на декабрь."
PROFILE = {"LLM_URL": "https://example.invalid", "LLM_MODEL": "test"}


def answer(**changes):
    fact = {
        "event_type": "material_purchase",
        "subject": "ООО «Север»",
        "quote": FOCUS,
        "claimed_inn": "",
        "sector": "",
        "warning": "",
        "object": DETAIL,
    }
    return ModelResponse(events=[{**fact, **changes}])


def posts(key="123"):
    return list(
        chats.publications(
            "habr",
            key,
            "Обсуждение",
            [
                (NOW.isoformat(), FOCUS, "1"),
                ((NOW + timedelta(seconds=1)).isoformat(), DETAIL, "2"),
            ],
            NOW + timedelta(minutes=1),
        )
    )


class Profiles(unittest.TestCase):
    def test_kopecks_do_not_cross_a_score_threshold(self):
        amount, _, basis, warning = scoring.score(
            "contract", "Заключил контракт на 999999.99 руб."
        )
        self.assertEqual((amount, warning), (999999, ""))
        self.assertIn("999999.99", basis)
        self.assertEqual(
            scoring.score("contract", "Контракт на 123.456 руб.")[3], "invalid_amount"
        )

    def test_operating_scores(self):
        for kind in ("material_purchase", "revenue_growth"):
            event = {"event_type": kind, "status": "validated", "amount_rub": 50000000}
            self.assertEqual(scoring.explain_score(event)["score"], 35)
            self.assertIsNone(scoring.explain_score({**event, "status": "rejected"}))

    def test_supplier_role_is_not_a_company_name(self):
        body = "Поставщик (ИНН 7700000016) заключил контракт на 120000 руб."
        event = {
            "case_ref": "eis:contract:123",
            "event_type": "contract",
            "url": "https://zakupki.gov.ru/epz/contract/contractCard/common-info.html?reestrNumber=123",
            "claimed_inn": "7700000016",
            "subject": "Поставщик",
            "body": body,
            "quote": body,
        }
        self.assertTrue(mapper.supplier_placeholder(event))
        for change in (
            {"subject": "ООО Другая"},
            {"url": "https://example.org"},
            {"claimed_inn": "7700000023"},
        ):
            self.assertFalse(mapper.supplier_placeholder({**event, **change}))

    def test_config(self):
        env = {
            "YANDEX_CLOUD_FOLDER": "folder",
            "YANDEX_CLOUD_API_KEY": "key",
            "YANDEX_CLOUD_MODEL": "model/latest",
        }
        provider.configure(env)
        self.assertEqual(env["LLM_MODEL"], "gpt://folder/model/latest")
        self.assertEqual(env["LLM_KEY"], "key")
        env.update(PROFILE)
        provider.configure(env)
        self.assertEqual(env["LLM_URL"], PROFILE["LLM_URL"])
        with self.assertRaises(ValueError):
            provider.configure({"YANDEX_CLOUD_FOLDER": "folder"})

    def test_filter(self):
        self.assertTrue(chats.signal("Мы строим новый производственный цех.", RULES))
        self.assertFalse(
            chats.signal("Мы обсуждаем машиностроительное производство.", RULES)
        )
        self.assertFalse(chats.signal("Наше строительное производство.", RULES))
        for text in [
            FOCUS,
            "Нам привезли кучу материалов, директор делает закупы.",
            "У нас выручка выросла за месяц на 25%.",
            "Мы добавили смену.",
        ]:
            self.assertTrue(chats.signal(text, RULES), text)
        for text in [
            "У нас выручка не выросла.",
            "Мы не закупили материалы.",
            "Вы закупили материалы в этом месяце?",
            "В нашем цеху тепло.",
        ]:
            self.assertFalse(chats.signal(text, RULES), text)

    @patch.dict(os.environ, PROFILE)
    def test_grounding(self):
        row, near = posts()
        with (
            patch.object(llm, "complete", return_value=answer(quote=DETAIL)),
            self.assertRaises(llm.ModelError),
        ):
            list(chats.infer(row, [near], RULES))
        with patch.object(
            llm,
            "complete",
            return_value=answer(
                subject="Чужая фирма",
                claimed_inn="7700000016",
                object="Выдуманный адрес",
            ),
        ):
            (event,) = chats.infer(row, [near], RULES)
            self.assertFalse(
                event["subject"] or event["claimed_inn"] or event["object"]
            )
            self.assertEqual(event["warning"], "check_role")
        near["body"] = "Уточню, речь про ООО Восток."
        with patch.object(
            llm,
            "complete",
            return_value=answer(subject="ООО Восток", object=near["body"]),
        ):
            (event,) = chats.infer(row, [near], RULES)
            self.assertEqual(event["subject"], "ООО Восток")
            self.assertEqual(event["warning"], "check_role")
            self.assertFalse(event["claimed_inn"])


@patch.dict(os.environ, PROFILE)
class DiscussionPipeline(unittest.TestCase):
    def test_indexed_contract_bypasses_model_pause(self):
        from engine.database import save_publication

        item = {
            "source": "eis-gosplan",
            "case_ref": "eis:contract:123",
            "url": "https://zakupki.gov.ru/epz/contract/contractCard/common-info.html?reestrNumber=123",
            "title": "Контракт № 123",
            "published": NOW.isoformat(),
            "body": "Поставщик (ИНН 7700000016) заключил контракт на 1200000.50 руб.",
        }
        self.assertIsNone(
            parser.indexed_contract({**item, "url": "https://example.org"})
        )
        save_publication(self.db, item)
        self.db.execute(
            "UPDATE news SET parse_error='provider: timeout',parse_after=%s WHERE status='accepted'",
            (NOW + timedelta(hours=1),),
        )
        cfg = scheduler.read(scheduler.ROOT / "config/settings.json")
        cfg["feeds"] = []
        with patch.object(llm, "complete") as model:

            def stage(name):
                scheduler.cycle(
                    self.db,
                    self.folder,
                    scheduler.ROOT / "data/demo.csv",
                    cfg,
                    stage=name,
                    now=NOW,
                )

            stage("filter")
            parser.run(self.db, RULES, now=NOW)
            for name in ("map", "validate", "rules", "notify"):
                stage(name)
            model.assert_not_called()
        event = self.db.execute("SELECT status,amount_rub,quote FROM events").fetchone()
        self.assertEqual(event["status"], "validated")
        self.assertEqual(event["amount_rub"], 1200000)
        self.assertIn("1200000.50", event["quote"])
        self.assertGreater(
            self.db.execute("SELECT count(*) AS n FROM stream").fetchone()["n"], 0
        )

    def test_busy_worker_does_not_stop_collection(self):
        with (
            patch("sys.argv", ["main.py", "watch", "--out", str(self.folder)]),
            patch.object(scheduler, "start_processing") as worker,
            patch.object(scheduler.collector, "feed", return_value=None) as feed,
            patch("time.sleep", side_effect=[None, KeyboardInterrupt]),
        ):
            worker.return_value.is_alive.return_value = True
            scheduler.main()
            worker.assert_called_once()
            self.assertEqual(
                feed.call_count,
                2
                * len(scheduler.read(scheduler.ROOT / "config/settings.json")["feeds"]),
            )

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.db = scheduler.connect(self.folder)
        self.addCleanup(self.db.close)
        schema = self.db.execute("select current_schema() as s").fetchone()["s"]
        self.addCleanup(self.db.execute, f"DROP SCHEMA {schema} CASCADE")
        chats.ingest(self.db, posts(), RULES)

    def test_context_and_trigger(self):
        chats.ingest(self.db, posts("456")[1:], RULES)
        with patch.object(llm, "complete", return_value=answer()) as api:
            parser.run(self.db, RULES, now=NOW)
            data = json.loads(api.call_args.args[1]["messages"][1]["content"])
            self.assertEqual([n["text"] for n in data["neighbors"]], [DETAIL])
            chats.ingest(self.db, posts(), RULES)
            parser.run(self.db, RULES, now=NOW)
            api.assert_called_once()
        cfg = scheduler.read(scheduler.ROOT / "config/settings.json")
        cfg.update(feeds=[], trusted_sources=[], confirmed_urls=[])
        for confirmed in (False, True):
            if confirmed:
                cfg["confirmed_urls"] = [posts()[0]["url"]]
            scheduler.cycle(
                self.db,
                self.folder,
                scheduler.ROOT / "data/demo.csv",
                cfg,
                now=NOW + timedelta(minutes=1),
            )
            case = chats.report(self.db)["cases"][0]
            self.assertIn(posts()[1]["url"], case["object"])
            self.assertEqual(case["inn"], "7700000016")
            self.assertEqual(bool(case["products"]), confirmed)
            self.assertEqual(case["decision"], "validated" if confirmed else "rejected")
            counts = chats.funnel(self.db, ["eis-gosplan"])[0]
            self.assertEqual(
                (counts["total"], counts["passed"], counts["mapped"]), (3, 1, 1)
            )
            self.assertEqual(counts["products"], int(confirmed))

    def test_retry(self):
        with patch.object(
            llm, "complete", side_effect=llm.ProviderUnavailable("503")
        ) as api:
            parser.run(self.db, RULES, now=NOW)
            parser.run(self.db, RULES, now=NOW)
            api.assert_called_once()
        self.assertEqual(chats.report(self.db)["totals"][0]["waiting"], 1)
        with patch.object(llm, "complete", side_effect=llm.ModelError("bad quote")):
            for minutes in (16, 32):
                parser.run(self.db, RULES, now=NOW + timedelta(minutes=minutes))
        self.assertEqual(chats.report(self.db)["totals"][0]["failed"], 1)
