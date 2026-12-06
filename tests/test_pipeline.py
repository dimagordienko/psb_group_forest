import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from engine import demo, mapper, parser, scheduler, scoring
from engine.llm import ModelError, ProviderUnavailable
from engine.pipeline_stats import stats_payload
from engine.scheduler import ROOT, connect, cycle, read


class Pipeline(unittest.TestCase):
    def setUp(self):
        environment = patch.dict("os.environ", LLM_URL="")
        environment.start()
        self.addCleanup(environment.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.db = connect(self.folder)
        self.addCleanup(self.db.close)
        schema = self.rows("select current_schema()")[0][0]
        self.addCleanup(self.db.execute, f"DROP SCHEMA {schema} CASCADE")
        self.now = datetime(2026, 12, 4, tzinfo=timezone.utc)
        self.cfg = read(ROOT / "config/settings.json")
        self.cfg.update(feeds=[], trusted_sources=["demo"])
        self.registry = ROOT / "data/demo.csv"
        self.items = list(demo.items(self.now))

    def tick(self, items=(), stage="all"):
        with redirect_stdout(io.StringIO()):
            return cycle(
                self.db, self.folder, self.registry, self.cfg, items, stage, self.now
            )

    def rows(self, query):
        return [tuple(r.values()) for r in self.db.execute(query)]

    def test_brand_replay_keeps_evidence_and_blocks_unverified_sales(self):
        self.tick([
            dict(self.items[0], title="«Луч» выиграл торги на 12 млн рублей.",
                 body="Бренд «Луч» принадлежит ООО «Север»."),
            dict(self.items[1], title="Форвард подписал контракт на сезон."),
            dict(self.items[2], title="«Волна» выиграла торги на 12 млн рублей."),
        ])
        rows = self.rows("select subject,inn,map_status,status,matches from events order by subject")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][:3], ("Волна", None, "ambiguous"))
        self.assertEqual(len(json.loads(rows[0][4])), 2)
        self.assertEqual(rows[1][:4], ("Луч", "7700000016", "mapped", "needs_manual_review"))
        self.assertIn("принадлежит", json.loads(rows[1][4])[0]["link_quote"])
        self.assertEqual(self.rows("select count(*) from triggers where active=1"), [(0,)])

    def test_risks_reach_only_the_defendant_and_require_confirmation(self):
        self.tick([
            dict(self.items[0], title="ООО «Липа» подало иск к ООО «Север»."),
            dict(self.items[1], title="Суд признал ООО «Липа» банкротом."),
            dict(self.items[2], title="Суд признал ООО «Север» банкротом. Решение отменено."),
            dict(self.items[3], title="ООО «Север» задолжало ФНС.", source="unknown"),
        ])
        self.assertEqual(self.rows(
            "select event_type,kind,inn from triggers where active=1 order by event_type"
        ), [("bankruptcy", "risk", "7700000023"),
            ("lawsuit", "risk", "7700000016")])
        self.assertEqual(self.rows("select count(*) from events where status='validated'"), [(2,)])

    def test_risk_recheck_only_requeues_filtered_matches_once(self):
        from engine.recheck_risks import recheck

        self.tick([dict(self.items[0], title="Суд признал ООО «Липа» банкротом."),
                   self.items[-1]])
        policy = read(ROOT / "config/rules.yaml")
        self.assertEqual(recheck(self.db, policy, True), {})
        self.db.execute("UPDATE news SET title='Банк подал иск к ООО «Север».' WHERE url=%s",
                        (self.items[-1]["url"],))
        self.assertEqual(recheck(self.db, policy), {"demo": 1})
        self.assertEqual(recheck(self.db, policy, True), {"demo": 1})
        self.assertEqual(recheck(self.db, policy, True), {})
        self.tick()
        self.assertEqual(self.rows("select count(*) from triggers where kind='risk' and active=1"), [(2,)])

    def test_monitor_snapshot(self):
        self.tick(self.items)
        ranking = json.loads((self.folder / "ranking.json").read_text(encoding="utf8"))
        self.assertEqual(len(ranking), 2)
        self.assertGreaterEqual(ranking[0]["score"], ranking[1]["score"])
        self.assertEqual(sum(row["event_count"] for row in ranking), 5)
        path = next((self.folder / "monitor").glob("*.json"))
        run = json.loads(path.read_text(encoding="utf8"))
        self.assertEqual(run["state"], "ok")
        self.assertEqual(len(run["steps"]), 7)
        self.assertEqual(len(run["news"]), 11)
        self.assertEqual(sum(n["passed"] for n in run["news"]), 10)
        self.assertEqual(
            sum(len(e["products"]) for n in run["news"] for e in n["events"]), 6
        )

    def test_statistics_counts_a_publication_cohort_and_records_the_run(self):
        self.tick(self.items)
        self.db.execute("UPDATE news SET collected=%s", ("2026-12-04T00:00:00Z",))
        params = {"from": ["2026-12-04"], "to": ["2026-12-05"]}
        stats = stats_payload(self.db, params, now=self.now)
        outcomes = stats["news_outcomes"]
        self.assertEqual(sum(outcomes.values()), 11)
        self.assertEqual(outcomes["filtered"], 1)
        self.assertEqual(outcomes["delivered"], self.rows(
            """SELECT count(DISTINCT news_id) FROM events e JOIN triggers t ON t.event_id=e.id
               WHERE e.status='validated' AND t.active=1 AND t.notified_at IS NOT NULL"""
        )[0][0])
        self.assertLess(outcomes["delivered"], 6)  # Multiple products can share a publication.
        self.db.execute("UPDATE triggers SET notified_at=NULL")
        awaiting = stats_payload(self.db, params, now=self.now)["news_outcomes"]
        self.assertNotIn("delivered", awaiting)
        self.assertEqual(awaiting["pending"], outcomes.get("pending", 0) + outcomes["delivered"])
        self.assertEqual(json.loads(json.dumps(stats))["quality"]["duplicates"], 0)
        counts = {row["key"]: row["value"] for row in stats["summary"]}
        self.assertEqual((counts["collected"], counts["filtered"], counts["validated"]), (11, 10, 5))
        self.assertEqual(counts["triggers"] + counts["risk_signals"], 6)
        self.assertEqual(stats["coverage"]["companies_with_signals"], 2)
        self.assertIsNone(stats["quality"]["llm_calls"])
        later = stats_payload(
            self.db,
            {"from": ["2026-12-05"], "to": ["2026-12-06"]},
            now=self.now,
        )
        collected = later["summary"][0]
        self.assertEqual(later["news_outcomes"], {})
        self.assertEqual((collected["value"], collected["change"]), (0, -100))
        self.assertEqual(
            self.rows("SELECT status, errors, collected, triggers FROM pipeline_runs"),
            [("ok", 0, 11, 6)],
        )

    def test_statistics_records_collection_failure_without_stopping_cycle(self):
        self.cfg["feeds"] = [{"name": "source under test"}]
        with patch.object(scheduler.collector, "feed", side_effect=ValueError("test")):
            self.assertEqual(self.tick(stage="collect"), 1)
        self.assertEqual(self.rows("SELECT status, errors FROM pipeline_runs"), [("partial", 1)])
        self.assertEqual(
            self.rows("SELECT stage, source FROM pipeline_errors"),
            [("collect", "source under test")],
        )

    def test_early_ranking_is_separate_and_does_not_stack_products(self):
        from engine.early import ranking

        self.tick(self.items)
        original = (self.folder / "ranking.json").read_bytes()
        base = ranking(self.db, [], self.now)
        boosted = ranking(self.db, [{"codes": ["41.20"], "bonus": 6}], self.now)
        self.assertEqual(len(base), 2)
        self.assertEqual({r["inn"]: r["bonus"] for r in boosted},
                         {"7700000016": 6, "7700000023": 0})
        self.assertEqual((self.folder / "ranking.json").read_bytes(), original)
        self.assertEqual(self.rows("select count(*) from stream"), [(6,)])

    def test_demo_and_repeat(self):
        self.tick(self.items)
        self.tick(self.items)
        self.assertEqual(
            self.rows(
                """SELECT table_name FROM information_schema.tables
                   WHERE table_schema=current_schema() AND table_type='BASE TABLE'
                     AND table_name <> 'alembic_version' ORDER BY table_name"""
            ),
            [
                ("client_history",), ("collection_state",), ("company_contacts",), ("events",), ("news",),
                ("pipeline_errors",), ("pipeline_runs",), ("publication_origins",),
                ("publication_revisions",), ("triggers",),
            ],
        )
        self.assertEqual(self.rows("select count(*) from news"), [(11,)])
        self.assertEqual(self.rows("select count(*) from stream"), [(6,)])
        self.assertEqual(
            self.rows("select potential_rub,opportunities from companies order by inn"),
            [(120000000, 2), (2500000, 2)],
        )
        self.assertEqual(
            len(
                (self.folder / "notifications.jsonl")
                .read_text(encoding="utf8")
                .splitlines()
            ),
            6,
        )
        self.assertEqual(
            {
                json.loads(r[0])["reason_code"]
                for r in self.rows(
                    "select reason from events where status in ('rejected','needs_manual_review')"
                )
            },
            {"ambiguous", "not_found", "inactive", "uncertain", "invalid_date"},
        )

    def test_stages(self):
        self.tick(self.items[:1], "collect")
        self.assertEqual(self.rows("select status from news"), [("new",)])
        for stage in ["filter", "parse", "map", "validate", "rules", "notify"]:
            self.tick(stage=stage)
        self.assertEqual(
            self.rows("select inn,status from events"), [("7700000016", "validated")]
        )

    def test_expiry_withdraws(self):
        self.tick(self.items)
        self.now += timedelta(days=31)
        self.tick()
        self.assertFalse(self.rows("select * from stream"))
        self.assertEqual(self.rows("select count(*) from triggers"), [(6,)])

    def test_trust_and_block(self):
        self.cfg["trusted_sources"] = []
        self.tick(self.items[:1])
        reason = json.loads(self.rows("select reason from events")[0][0])
        self.assertEqual(reason["reason_code"], "unconfirmed")
        self.cfg["confirmed_urls"] = [self.items[0]["url"]]
        self.tick()
        self.assertTrue(self.rows("select * from companies"))
        self.cfg["blocked_urls"] = self.cfg["confirmed_urls"]
        self.tick()
        self.assertFalse(self.rows("select * from companies"))

    def test_conflicting_reports(self):
        a = dict(self.items[0], case_ref="lot1")
        b = dict(a, url="other", title=a["title"].replace("120", "130"))
        self.tick([a])
        self.tick([b])
        self.assertFalse(self.rows("select * from stream"))
        self.assertEqual(
            {
                json.loads(r[0])["reason_code"]
                for r in self.rows("select distinct reason from events")
            },
            {"conflicting_amounts"},
        )

    def test_result_cancellation_withdraws_signals(self):
        original = dict(self.items[0], case_ref="lot-cancel")
        self.tick([original])
        self.assertTrue(self.rows("select * from stream"))

        cancellation = dict(
            original,
            url="https://example.invalid/cancelled",
            title="ООО «Север» выиграло тендер, но результат отменён.",
        )
        self.tick([cancellation])

        self.assertFalse(self.rows("select * from stream"))
        self.assertEqual(
            {
                json.loads(r[0])["reason_code"]
                for r in self.rows("select reason from events")
            },
            {"result_cancelled"},
        )
        self.assertFalse(self.rows("select * from triggers where active=1"))

    def test_registry_retry(self):
        self.registry = ROOT / "data/registry.csv"
        self.tick(self.items[:1])
        self.assertFalse(self.rows("select * from stream"))
        self.registry = ROOT / "data/demo.csv"
        self.tick()
        self.assertTrue(self.rows("select * from stream"))

    def test_identity(self):
        self.assertTrue(mapper.valid_inn("500100732259"))
        self.assertFalse(mapper.valid_inn("7700000017"))
        self.tick(
            [dict(self.items[0], title="ООО «Липа» ИНН 7700000016 выиграло тендер.")]
        )
        self.assertEqual(self.rows("select map_status from events"), [("conflict",)])

    def test_duplicate_sources(self):
        self.tick([self.items[0], dict(self.items[0], url="copy")])
        self.assertEqual(
            self.rows("select count(*) from events where status='validated'"), [(1,)]
        )
        self.assertEqual(self.rows("select count(*) from stream"), [(1,)])

    def test_money(self):
        self.assertEqual(scoring.score("tender", "за 1,2 млрд руб.")[1], 1200000000)
        self.assertEqual(scoring.score("contract", "на 12 500 000 ₽")[1], 12500000)
        self.assertIsNone(scoring.score("tender", "выручка 12 млн рублей")[1])
        self.assertIsNone(scoring.score("tender", "нет цены")[1])
        self.assertTrue(scoring.score("tender", "1 млн рублей и 2 млн рублей")[3])

    def test_feed(self):
        xml = """<rss xmlns:r="urn:r"><channel><item><title>Новости</title>
        <link>https://example.invalid/test</link><pubDate>Thu, 03 Dec 2026 12:00:00 +0300</pubDate>
        <r:full-text><![CDATA[<p>ООО «Север» выиграло тендер за 15 млн рублей.</p>]]></r:full-text>
        </item></channel></rss>"""
        self.cfg["feeds"] = [{"name": "demo", "url": "https://example.invalid/rss"}]
        with patch("engine.collector.download", return_value=(xml.encode(), "utf8")):
            self.tick()
            self.tick()
        runs = sorted((self.folder / "monitor").glob("*.json"))
        first, second = [json.loads(p.read_text(encoding="utf-8")) for p in runs]
        self.assertEqual(first["feeds"][0]["received"], 1)
        self.assertEqual(first["feeds"][0]["duplicates"], 0)
        self.assertEqual(second["feeds"][0]["duplicates"], 1)
        self.assertEqual(second["news"], [])
        self.assertEqual(
            self.rows("select potential_rub from companies"), [(15000000,)]
        )

    def test_multiple_events_and_unknown_price(self):
        self.tick(
            [
                dict(
                    self.items[0],
                    title="ООО «Север» выиграло тендер. ООО «Север» начало экспорт.",
                )
            ]
        )
        self.assertEqual(
            self.rows("select potential_rub,opportunities from companies"), [(None, 2)]
        )

    def test_all_rule_types(self):
        extra = [
            "Банк подал иск к ООО «Север».",
            "Банк подал заявление о банкротстве ООО «Север».",
            "Суд ввёл наблюдение в отношении ООО «Север».",
            "Суд признал ООО «Север» банкротом.",
            "ООО «Север» увеличило выручку за последний месяц.",
            "ООО «Север» закупило материалы для производства.",
            "ООО «Север» увеличило число вакансий.",
            "ООО «Север» получило требование ФНС.",
            "Произошло разделение капитала ООО «Север».",
            "ООО «Север» открыло новый канал сбыта.",
            "ООО «Север» начало экспорт.",
            "Зарегистрирована дочерняя компания ООО «Север».",
            "ООО «Север» имеет временно свободные средства.",
        ]
        self.tick(
            self.items
            + [
                dict(self.items[0], url=f"extra/{i}", title=t)
                for i, t in enumerate(extra)
            ]
        )
        actual = {r[0] for r in self.rows("select distinct event_type from stream")}
        types = set(read(ROOT / "config/rules.yaml"))
        validated = {r[0] for r in self.rows("select distinct event_type from events where status='validated'")}
        self.assertEqual(validated, types)
        self.assertEqual(actual, types - {"jobs"})  # Hiring alone does not establish a cash surplus.

    def test_watch_repeats_every_five_minutes(self):
        args = ["main.py", "watch", "--out", str(self.folder / "watch")]
        with (
            patch("sys.argv", args),
            patch("engine.scheduler.cycle", return_value=0) as job,
            patch("time.monotonic", side_effect=[0, 2, 300, 303]),
            patch("time.sleep", side_effect=[None, KeyboardInterrupt]) as sleep,
        ):
            self.assertEqual(scheduler.main(), 0)
        self.assertEqual(job.call_count, 2)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [298, 297])

    def test_terminal_and_retry(self):
        with (
            patch("engine.llm.infer", side_effect=TimeoutError),
            self.assertLogs("engine.parser", level="ERROR"),
        ):
            self.assertEqual(self.tick([self.items[0], self.items[-1]]), 1)
        self.assertEqual(
            self.rows("select status from news order by id"),
            [("accepted",), ("parsed",)],
        )
        with patch("engine.llm.infer", return_value=[]) as model:
            self.tick()
            self.tick(self.items[:1])
            model.assert_called_once()
        self.assertEqual(self.rows("select distinct status from news"), [("parsed",)])

    def test_parser_stops_retrying_failed_article_until_revision(self):
        rules = read(ROOT / "config/rules.yaml")
        first = self.items[0]
        self.tick([first], stage="collect")
        self.tick(stage="filter")
        with (
            patch(
                "engine.llm.infer", side_effect=ModelError("unsupported quote")
            ) as model,
            self.assertLogs("engine.parser", level="WARNING"),
        ):
            self.assertEqual(parser.run(self.db, rules, now=self.now), 1)
            self.assertEqual(
                parser.run(self.db, rules, now=self.now + timedelta(minutes=5)), 0
            )
            self.assertEqual(
                parser.run(self.db, rules, now=self.now + timedelta(minutes=15)), 1
            )
            self.assertEqual(
                parser.run(self.db, rules, now=self.now + timedelta(days=1)), 0
            )
        self.assertEqual(model.call_count, 2)
        self.assertEqual(
            self.rows("select status,parse_attempts from news"), [("parse_failed", 2)]
        )
        self.assertEqual(self.rows("select count(*) from events"), [(0,)])
        self.tick(
            [dict(first, body=first.get("body", "") + " Уточнение.")], stage="collect"
        )
        self.assertEqual(
            self.rows("select status,parse_attempts,parse_error from news"),
            [("new", 0, None)],
        )

    def test_parser_defers_queue_on_rate_limit_without_consuming_attempt(self):
        rules = read(ROOT / "config/rules.yaml")
        self.tick(self.items[:2], stage="collect")
        self.tick(stage="filter")
        with (
            patch(
                "engine.llm.infer",
                side_effect=ProviderUnavailable("LLM HTTP 429", 1800),
            ) as model,
            self.assertLogs("engine.parser", level="INFO"),
        ):
            self.assertEqual(parser.run(self.db, rules, now=self.now), 1)
            self.assertEqual(
                parser.run(self.db, rules, now=self.now + timedelta(minutes=29)), 0
            )
        model.assert_called_once()
        self.assertEqual(
            self.rows("select status,parse_attempts from news order by id"),
            [("accepted", 0), ("accepted", 0)],
        )
        with patch("engine.llm.infer", return_value=[]) as model:
            self.assertEqual(
                parser.run(self.db, rules, now=self.now + timedelta(minutes=30)), 0
            )
        self.assertEqual(model.call_count, 2)
        self.assertEqual(
            self.rows("select distinct status,parse_after from news"),
            [("parsed", None)],
        )
