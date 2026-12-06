import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from engine import client_history
from engine.database import schema_for
from engine.pipeline_stats import stats_payload
from engine.processing_time import (
    breakdown,
    decision_window,
    distribution,
    mean_first_decision,
    mean_full_cycle,
    timing_stats,
)
from engine.scheduler import connect


class DatabaseTimingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "live"
        self.db = connect(self.folder)
        self.addCleanup(self.db.close)
        self.addCleanup(
            self.db.execute, f"DROP SCHEMA {schema_for(self.folder)} CASCADE"
        )
        self.now = datetime(2026, 12, 6, tzinfo=timezone.utc)
        self.db.execute("""INSERT INTO news(source,url,title,body,published)
            VALUES ('news','https://example.org/item','Title','Body','1999-01-01')""")

    def test_filter_and_revision(self):
        self.db.execute(
            "UPDATE news SET status='parsed',keywords='Отсеяно · нет действия'"
        )
        first = self.db.execute("SELECT received_at,finished_at FROM news").fetchone()
        self.assertGreaterEqual(first["finished_at"], first["received_at"])
        self.db.execute("UPDATE news SET status='parsed'")
        self.assertEqual(
            self.db.execute("SELECT received_at,finished_at FROM news").fetchone(),
            first,
        )
        self.db.execute("UPDATE news SET body='Changed',status='new'")
        revised = self.db.execute("SELECT received_at,finished_at FROM news").fetchone()
        self.assertIsNone(revised["finished_at"])
        self.assertGreaterEqual(revised["received_at"], first["received_at"])

    def test_client_mean_counts_each_publication_once_and_omits_missing_stamps(self):
        self.assertIsNone(mean_first_decision(self.db, self.now)["mean_seconds"])
        self.db.execute("""INSERT INTO news(source,url,title,body) VALUES
            ('news','filtered','Filtered','Filtered'), ('news','pending','Pending','Pending'),
            ('news','old','Old','Old')""")
        self.db.execute("UPDATE news SET received_at=%s", (self.now - timedelta(seconds=20),))
        self.db.execute("UPDATE news SET received_at=%s WHERE url='old'", (self.now - timedelta(days=31),))
        self.db.execute("UPDATE news SET finished_at=%s WHERE url='filtered'", (self.now,))
        self.db.execute("""INSERT INTO events(news_id,event_type,quote,first_decision_at)
            SELECT n.id,'contract',x.q,x.stamp FROM news n CROSS JOIN
            (VALUES ('first',%s::timestamptz),('later',%s::timestamptz)) AS x(q,stamp)
            WHERE n.url='https://example.org/item'""",
            (self.now - timedelta(seconds=16), self.now - timedelta(seconds=12)))
        self.assertEqual(mean_first_decision(self.db, self.now),
                         {"mean_seconds": 12.0, "measured": 2, "tracked": 3})

    def test_full_cycle_mean_uses_only_successful_complete_runs_in_window(self):
        self.assertEqual(mean_full_cycle(self.db, self.now), {"cycles": 0, "cycle_seconds": None})
        for stage, status, ms, age in [
            ("all", "ok", 2000, 3), ("all", "ok", 8000, 1),
            ("collect", "ok", 100, 1), ("all", "partial", 100, 1),
            ("all", "ok", 200, 31), ("all", "running", None, 0),
        ]:
            self.db.execute("""INSERT INTO pipeline_runs(stage,status,duration_ms,ended_at)
                               VALUES (%s,%s,%s,%s)""",
                            (stage, status, ms, self.now - timedelta(days=age)))
        self.assertEqual(mean_full_cycle(self.db, self.now), {"cycles": 2, "cycle_seconds": 5.0})

    def test_review_survives_pending_and_delivery_is_recorded_once(self):
        self.db.execute("""INSERT INTO events(news_id,event_type,quote,status)
            SELECT id,'contract','Fact','needs_manual_review' FROM news""")
        self.db.execute(
            "UPDATE news SET received_at=%s,status='parsed'",
            (self.now - timedelta(seconds=15),),
        )
        self.db.execute(
            "UPDATE events SET first_decision_at=%s,review_started_at=%s",
            (self.now - timedelta(seconds=10),) * 2,
        )
        for status in ("pending", "needs_manual_review"):
            self.db.execute("UPDATE events SET status=%s", (status,))
        report = timing_stats(self.db, None, None, self.now)
        self.assertEqual(report["groups"]["event"]["median"], 5)
        self.assertEqual(report["groups"]["waiting"]["median"], 10)
        self.assertIsNone(report["records"][0]["delivery"])
        stats = stats_payload(self.db, {"period": ["all"]}, now=self.now)
        self.assertEqual(stats["timing"], report)
        self.db.execute(
            "UPDATE events SET review_started_at=clock_timestamp() - interval '2 seconds'"
        )
        self.db.execute("UPDATE events SET status='validated',is_valid=1")
        self.db.execute("""INSERT INTO triggers(event_id,inn,company,event_type,kind,product)
            SELECT id,'123','Company','contract','sale','Product' FROM events""")
        with patch.object(client_history, "RUNTIME", self.root):
            client_history.publish(self.db, self.folder, [])
            first = self.db.execute(
                "SELECT first_decision_at,validated_at,available_at,review_wait FROM events"
            ).fetchone()
            self.assertGreaterEqual(first["available_at"], first["validated_at"])
            self.assertGreaterEqual(first["review_wait"].total_seconds(), 2)
            self.assertEqual(
                first["first_decision_at"], self.now - timedelta(seconds=10)
            )
            self.db.execute("UPDATE events SET status='pending'")
            self.db.execute("UPDATE events SET status='validated'")
            client_history.publish(self.db, self.folder, [])
            self.assertEqual(
                self.db.execute(
                    "SELECT first_decision_at,validated_at,available_at,review_wait FROM events"
                ).fetchone(),
                first,
            )

    def test_percentiles_exclude_missing_values(self):
        self.assertEqual(
            distribution([None]), {"count": 0, "median": None, "p95": None}
        )
        self.assertEqual(
            distribution([0, 10, None]), {"count": 2, "median": 5, "p95": 9.5}
        )

    def test_direct_events_and_hypotheses_have_separate_denominators(self):
        self.db.execute("""INSERT INTO news(source,url,title,body,status) VALUES
            ('regional-demand','matched','Candidate','Body','parsed'),
            ('regional-demand','withdrawn','Retired','Body','retracted')""")
        self.db.execute("""INSERT INTO events(news_id,event_type,quote,status,inn)
            SELECT id,'demand_hypothesis','regional signal','hypothesis','123' FROM news
            WHERE source='regional-demand'""")
        self.db.execute("""INSERT INTO events(news_id,event_type,quote,map_status)
            SELECT id,'contract','direct event','not_found' FROM news WHERE source='news'""")
        self.db.execute("UPDATE news SET collected=%s", ((self.now-timedelta(hours=1)).isoformat(),))
        def result(scope):
            return stats_payload(self.db, {"period": ["all"], "scope": [scope]}, now=self.now)
        direct, combined = result("direct"), result("all")
        self.assertEqual(direct["demand_hypotheses"], {
            "records": 2, "events": 2, "eligible_events": 1, "eligible_companies": 1,
        })
        self.assertEqual(direct["demand_hypotheses"], combined["demand_hypotheses"])
        self.assertEqual(next(x["value"] for x in direct["summary"] if x["key"]=="collected"), 1)
        self.assertEqual(next(x["value"] for x in combined["summary"] if x["key"]=="collected"), 3)
        self.assertEqual(direct["coverage"]["publications_with_unresolved_mapping"], 1)
        with self.assertRaises(ValueError):
            result("unrecognised")

    def test_full_positive_latency_requires_a_real_delivery_timestamp(self):
        self.db.execute("UPDATE news SET received_at=%s", (self.now-timedelta(seconds=11),))
        self.db.execute("""INSERT INTO events(news_id,event_type,quote,status)
            SELECT id,'contract','Fact','validated' FROM news""")
        self.assertNotIn("received_to_cabinet", timing_stats(self.db,None,None,self.now)["groups"])
        self.db.execute("UPDATE events SET validated_at=%s, available_at=%s",
                        (self.now-timedelta(seconds=4), self.now))
        groups = timing_stats(self.db,None,None,self.now)["groups"]
        self.assertEqual(groups["received_to_cabinet"], {"count": 1, "median": 11, "p95": 11})
        self.assertEqual(groups["delivery"]["median"], 4)


class ProcessingTimeTests(unittest.TestCase):
    def test_decision_follows_the_stage_that_finished_the_record(self):
        steps = {
            name: {"start": start, "end": start + 1, "state": "ok"}
            for name, start in [("filter", 11), ("parse", 13), ("validate", 20)]
        }
        item = {"status": "parsed", "events": [], "keywords": "Отсеяно · нет действия"}
        self.assertEqual(
            decision_window(item, steps, 10),
            {"stage": "filter", "min_seconds": 1, "max_seconds": 2},
        )
        item.update(passed=True, keywords="совпадение")
        self.assertEqual(decision_window(item, steps, 10)["stage"], "parse")
        item["events"] = [{"reason": "Требуется проверка"}]
        self.assertEqual(
            decision_window(item, steps, 10),
            {"stage": "validate", "min_seconds": 10, "max_seconds": 11},
        )
        self.assertIsNone(decision_window(item, steps, 22))
        item["status"] = "accepted"
        self.assertIsNone(decision_window(item, steps, 10))

    def test_uses_run_clock_and_keeps_time_outside_stages(self):
        report = breakdown(
            {
                "start": 100,
                "end": 110,
                "state": "ok",
                "news": [{"published": "1990-01-01T00:00:00Z"}],
                "steps": [
                    {"name": "collect", "start": 100, "end": 101, "state": "ok"},
                    {"name": "map", "start": 102, "end": 109, "state": "ok"},
                ],
            }
        )
        self.assertEqual(report["seconds"], 10)
        self.assertEqual(report["outside_stages_seconds"], 2)
        self.assertEqual(report["longest_stage"], "map")
        self.assertEqual(report["stages"][1]["percent"], 70)

    def test_unfinished_and_invalid_intervals_stay_unknown(self):
        report = breakdown(
            {
                "start": 100,
                "state": "running",
                "steps": [
                    {"name": "collect", "start": 100, "end": 99, "state": "error"},
                    {"name": "parse", "start": 101, "state": "running"},
                ],
            }
        )
        self.assertIsNone(report["seconds"])
        self.assertIsNone(report["outside_stages_seconds"])
        self.assertIsNone(report["longest_stage"])
        self.assertTrue(
            all(s["seconds"] is None and s["percent"] is None for s in report["stages"])
        )
