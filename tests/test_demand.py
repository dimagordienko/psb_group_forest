import json
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from engine import demand, early, parser, regional
from engine.eis_source import EisApiAdapter
from engine.monitor import demand_snapshot
from tests.test_eis_week import ROW
from tests.test_regional import NOW, POST, PRICE


def award(key, age, code="43.21.10"):
    return {
        "notice": str(key),
        "region": "77",
        "date": (NOW - timedelta(days=age)).isoformat(),
        "codes": [code],
        "suppliers": ["7700000016"],
        "url": f"https://example.org/{key}",
        "text": "Закупка",
    }


def article(title, body=""):
    return {
        "title": title,
        "body": body,
        "url": "https://example.org/project",
        "published": NOW.isoformat(),
        "source": "news",
    }


class DemandTests(unittest.TestCase):
    def test_reinforcement_appears_and_expires_on_same_company(self):
        from engine import mapper, scheduler, validator

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "registry.csv"
            path.write_text(
                "inn,name,active,region,okved\n7700000016,Север,1,77,43.21\n",
                encoding="utf8",
            )
            db = scheduler.connect(root)
            self.addCleanup(db.close)
            schema = db.execute("select current_schema() as s").fetchone()["s"]
            self.addCleanup(db.execute, f"DROP SCHEMA {schema} CASCADE")
            cfg = scheduler.read(scheduler.ROOT / "config/settings.json")
            for markets, n in [([], 1), ([dict(PRICE, symbol="CU-M1")], 2), ([], 1)]:
                signals = regional.analyze(
                    [article("В Москве строят завод")],
                    markets,
                    early.SECTORS,
                    [],
                    NOW,
                    [],
                )["signals"]
                regional.publish(db, signals, regional.candidates(path, signals))
                mapper.run(db, path)
                validator.run(db, cfg, NOW)
                (card,) = regional.opportunities(db, NOW, [])
                self.assertEqual(card["priority"][0], n)
                self.assertEqual(card["reinforced"], n > 1)
                self.assertIsNone(card["product"])
                self.assertEqual(
                    db.execute("SELECT count(*) AS n FROM events").fetchone()["n"], 1
                )

    def test_arrival_during_registry_scan(self):
        from engine.validator import evaluate

        event = {
            "id": 1,
            "source": regional.SOURCE,
            "event_type": regional.KIND,
            "news_status": "parsed",
            "map_status": "pending",
            "url": "urn:test",
        }
        cfg = {"blocked_urls": []}
        result = evaluate([event], cfg, NOW)[1]
        self.assertEqual(result["status"], "pending")
        self.assertIsNone(result["is_valid"])
        event["news_status"] = "retracted"
        self.assertEqual(evaluate([event], cfg, NOW)[1]["status"], "rejected")

    def test_monitor_waits_for_matching_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "live").mkdir()
            proof = {"region": "77", "sector": "ИТ", "ready": True}
            card = {"status": "hypothesis", "region": "77", "proof": proof}
            old = dict(card, proof=dict(proof, ready=False))
            snapshot = root / "early.json"
            snapshot.write_text(
                json.dumps({"regional": {"signals": [proof], "opportunities": []}})
            )
            os.utime(snapshot, (100, 100))
            export = root / "live/opportunities.json"
            export.write_text(json.dumps([old, card]))
            os.utime(export, (200, 200))
            self.assertEqual(
                json.loads(demand_snapshot(root))["regional"]["opportunities"], [card]
            )
            os.utime(export, (50, 50))
            self.assertEqual(
                json.loads(demand_snapshot(root))["regional"]["opportunities"], []
            )

    def test_windows_and_sensitivity(self):
        rows = [
            award(1, 29, "99"),
            award(2, 14),
            award(3, 1),
            award(3, 0),
            award(4, 30),
            award(5, -1),
        ]
        groups, n = demand.procurement(rows, NOW, [])
        e = groups["77", demand.ELECTRIC]
        self.assertEqual(
            (n, e["before"], e["total_before"], e["current"], e["days"], e["delta_pp"]),
            (3, 0, 1, 2, 2, 100),
        )
        self.assertTrue(e["rising"])
        self.assertFalse(e["stable"])
        groups, _ = demand.procurement(rows + [award(6, 0)], NOW, [])
        self.assertTrue(groups["77", demand.ELECTRIC]["stable"])
        for items in [
            [award(1, 1), award(2, 2)],
            [award(0, 15, "99"), award(1, 1), award(2, 1)],
            [award(0, 15), award(1, 1), award(2, 2)],
        ]:
            groups, _ = demand.procurement(items, NOW, [])
            self.assertFalse(groups["77", demand.ELECTRIC]["rising"])

    def test_remove_all_regional_notices_of_one_day(self):
        baseline = [award(10, 21), award(11, 24, "99")]
        # 1/2 -> 3/5. Removing either mixed day leaves 2/3. Removing the
        # sector-only day leaves 2/4, exactly the baseline share.
        rows = [
            *baseline,
            award(1, 1),
            award(2, 1, "99"),
            award(3, 2),
            award(4, 2, "99"),
            award(5, 3),
            award(5, 3),
        ]

        def result(items):
            return next(
                s
                for s in regional.analyze([], [], early.SECTORS, items, NOW, [])[
                    "signals"
                ]
                if s["sector"] == demand.ELECTRIC
            )

        s = result(rows)
        day = (NOW - timedelta(days=3)).date().isoformat()
        self.assertEqual(s["eis"]["day_check"], {"tested": 3, "sensitive_dates": [day]})
        self.assertIn(day, s["question"])
        self.assertEqual((s["ready"], s["channels"]), (True, ["eis"]))

        robust = result(rows + [award(6, 4)])
        self.assertEqual(
            robust["eis"]["day_check"], {"tested": 4, "sensitive_dates": []}
        )
        self.assertIn("любой один день", robust["question"])
        self.assertEqual(robust["score"], 1)
        two_days = result([*baseline, award(1, 1), award(2, 2)])
        self.assertEqual(len(two_days["eis"]["day_check"]["sensitive_dates"]), 2)
        flat = result([*baseline, award(1, 1)])
        self.assertIsNone(flat["eis"]["day_check"])
        self.assertFalse(flat["ready"])

    def test_news(self):
        for title, stage in [
            ("В Москве построят завод", "plan"),
            ("В Москве строят завод", "work"),
            ("В Москве выдали разрешение на строительство завода", "permit"),
            ("В Москве запустили завод", "launch"),
        ]:
            _, targets, q = demand.project(article(title), regional.GEO)
            self.assertEqual(q["stage"], stage)
            self.assertEqual(demand.SERVICE in targets, stage == "launch")
            self.assertEqual(demand.decision(None, [q], [], [])[1], stage != "plan")
        for title in [
            "В Москве и Казани строят завод",
            "Отменено строительство завода в Москве",
            "В Москве открыли офис",
            "Строят завод",
            "В Москве не строят завод",
        ]:
            self.assertIsNone(demand.project(article(title), regional.GEO))
        self.assertFalse(demand.decision(None, [], [], [PRICE])[1])

    def test_news_market_link_requires_sector_place_and_time(self):
        news = article("В Москве строят завод")
        price = dict(PRICE, symbol="CU-M1")

        def signal(item, story=news):
            result = regional.analyze([story], [item], early.SECTORS, [], NOW, [])
            return next(s for s in result["signals"] if s["sector"] == demand.ELECTRIC)

        linked = signal(price)
        self.assertEqual(linked["priority"], [2, 0, 0])
        self.assertEqual(linked["markets"][0]["linked_urls"], [news["url"]])
        self.assertTrue(demand.valid(linked, NOW, [], regional.moving))
        for other in [PRICE, dict(price, region="50"), dict(price, eligible=False)]:
            self.assertEqual(signal(other)["channels"], ["news"])
        old = dict(news, published=(NOW - timedelta(days=20)).isoformat())
        self.assertEqual(signal(price, old)["channels"], ["news"])

    def test_two_market_measures_count_once(self):
        story = article("В Москве строят завод")
        item = dict(
            PRICE,
            symbol="CU-M1",
            turnover={"start": PRICE["start"], "end": PRICE["end"]},
        )
        with patch("engine.demand.turnover.rising", return_value=True):
            result = regional.analyze([story], [item], early.SECTORS, [], NOW, [])
            group = next(s for s in result["signals"] if s["sector"] == demand.ELECTRIC)
            self.assertEqual(group["channels"], ["news", "market"])
            self.assertEqual(group["priority"], [2, 0, 1])
            self.assertTrue(demand.valid(group, NOW, [], regional.moving))
        self.assertFalse(demand.valid(group, NOW, [], regional.moving))
        self.assertFalse(
            demand.decision(
                None, [], [POST], [{"price_signal": False, "volume_signal": True}]
            )[1]
        )

    def test_four_channels_one_group(self):
        news = article("В Москве строят завод")
        post = dict(POST, body="В Москве закупаем кабель.")
        price = dict(PRICE, symbol="CU-M1")
        rows = [award(0, 15, "99"), award(1, 1), award(2, 2)]
        result = regional.analyze(
            [news, news, post, post], [price], early.SECTORS, rows, NOW, []
        )
        (s,) = [s for s in result["signals"] if s["sector"] == demand.ELECTRIC]
        self.assertEqual(s["channels"], ["eis", "news", "chat", "market"])
        self.assertEqual((s["score"], len(s["evidence"])), (4, 4))
        self.assertTrue(demand.valid(s, NOW, [], regional.moving))
        for url in (news["url"], post["url"], price["url"], rows[1]["url"]):
            self.assertFalse(demand.valid(s, NOW, [url], regional.moving))
        self.assertFalse(demand.valid(s, NOW + timedelta(days=1), [], regional.moving))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "registry.csv"
            path.write_text(
                "inn,name,active,region,okved\n7700000016,A,1,77,43.21\n7700000023,B,1,77,43.21\n",
                encoding="utf8",
            )
            group = regional.candidates(path, [s])[demand.ELECTRIC, "77"]
            self.assertEqual([c["inn"] for c in group], ["7700000023"])

    def test_live_metadata_keeps_direct_contract(self):
        raw = dict(ROW, purchase_number="123", okpd2=["43.21"])
        request = Mock(return_value=(json.dumps([raw]).encode(), "utf8"))
        with patch.dict("os.environ", GOSPLAN_API_KEY="test"):
            adapter = EisApiAdapter({"name": "eis-gosplan", "region": "50"}, request)
        item = (
            adapter.page(
                json.dumps(
                    ["2026-11-29T00:00:00+03:00", "2026-12-05T15:00:00+03:00", 0]
                )
            )
            .items[0]
            .publication
        )
        row = {
            "body": item.body,
            "url": item.url,
            "case_ref": item.case_ref,
            "published": NOW.isoformat(),
        }
        self.assertEqual(demand.live_contract(row)["notice"], "123")
        original = dict(row, body=row["body"].split(demand.META)[0])
        self.assertIsNone(demand.live_contract(original))
        self.assertEqual(
            parser.indexed_contract(row), parser.indexed_contract(original)
        )
        self.assertIsNotNone(parser.indexed_contract(row))
