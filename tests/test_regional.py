import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from engine import early, mapper, regional, scheduler
from engine.eis_month import contract, materialize, sample

NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
PRICE = {
    "symbol": "STEEL-41",
    "name": "Сталь",
    "first": 100,
    "last": 104,
    "change": 4,
    "start": "2026-11-28",
    "end": "2026-12-05",
    "fresh": True,
    "url": "https://example.org/steel",
}
POST = {
    "source": "chat:demo",
    "case_ref": "abc/1",
    "url": "https://example.org/chat",
    "published": NOW.isoformat(),
    "body": "В Москве закупаем металлопрокат для заказов на декабрь.",
}
CONTRACT = {
    "reg_num": "123",
    "eis_url": "https://zakupki.gov.ru/epz/contract/contractCard/common-info.html?reestrNumber=123",
    "sign_date": "2026-11-06",
    "currency": "RUB",
    "price": "150000.30",
    "current_contract_stage": "E",
    "supplier_counts": {"total": 1},
    "legal_entity_suppliers": [{"inn": "7700000016"}],
}


class Archive(unittest.TestCase):
    def test_exact_signed_window_and_role(self):
        end = NOW.date()
        start = end - timedelta(days=29)
        self.assertEqual(contract(CONTRACT, start, end)["price"], "150000.30")
        for change in [
            {"sign_date": "2026-11-05"},
            {"sign_date": "2026-12-06"},
            {"supplier_counts": {"total": 2}},
            {"price": None},
            {"eis_url": "other"},
            {"current_contract_stage": "cancelled"},
            {"legal_entity_suppliers": []},
        ]:
            self.assertIsNone(contract({**CONTRACT, **change}, start, end))

    def test_resume_and_conflicts(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            (folder / "cards").mkdir()
            path = folder / "cards/1.json"
            path.write_text(json.dumps([CONTRACT, CONTRACT]), encoding="utf8")
            args = folder, NOW.date() - timedelta(days=29), NOW.date()
            self.assertEqual(len(materialize(*args)), 1)
            path.write_text(
                json.dumps([CONTRACT, {**CONTRACT, "price": "999"}]), encoding="utf8"
            )
            self.assertEqual(materialize(*args), [])
        entries = [("a", "50", "1"), ("a", "50", "2"), ("b", "77", "3")]
        self.assertEqual(list(sample(entries)), list(sample(reversed(entries))))
        self.assertIn("3", list(sample(entries))[:2])


class Regional(unittest.TestCase):
    def test_geography_and_evidence(self):
        def find(rows, markets=(PRICE,)):
            return regional.observations(rows, markets, early.SECTORS, NOW)

        (signal,) = find([POST, {**POST, "url": "https://example.org/copy"}])
        self.assertEqual(
            (signal["region"], signal["threads"], signal["ready"]), ("77", 1, True)
        )
        for place in ["в регионе", "в Москве и Казани"]:
            self.assertFalse(
                find([{**POST, "body": place + " закупаем металлопрокат."}])[0]["ready"]
            )
        for body in [
            "В Москве не закупаем металлопрокат.",
            "В Москве закупаем металлопрокат?",
            "В Москве обсуждаем металлопрокат.",
        ]:
            self.assertEqual(find([{**POST, "body": body}]), [])
        for changes in [
            {"fresh": False},
            {"eligible": False},
            {"change": 2},
            {"symbol": "OTHER"},
            {"start": "2026-11-01"},
        ]:
            self.assertFalse(find([POST], [{**PRICE, **changes}])[0]["ready"])
        self.assertEqual(find([]), [])
        (weak,) = find([{**POST, "body": "В Москве заказал профнастил для дома."}])
        self.assertFalse(weak["ready"])
        self.assertFalse(weak["strong"])

    def test_registry_and_expiry(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "registry.csv"
            path.write_text(
                "inn,name,active,region,okved\n7700000016,Север,1,77,25.11.1\n7700000023,Липа,1,50,25.11\n",
                encoding="utf8",
            )
            signals = regional.observations([POST], [PRICE], early.SECTORS, NOW)
            groups = regional.candidates(path, signals)
            db = scheduler.connect(Path(folder))
            self.addCleanup(db.close)
            schema = db.execute("select current_schema() as s").fetchone()["s"]
            self.addCleanup(db.execute, f"DROP SCHEMA {schema} CASCADE")
            for _ in range(2):
                self.assertEqual(regional.publish(db, signals, groups), 1)
            mapper.run(db, path)

            def current():
                rows = db.execute(
                    "SELECT e.*,n.source,n.status AS news_status,n.url FROM events e JOIN news n ON e.news_id=n.id"
                ).fetchall()
                self.assertEqual(len(rows), 1)
                return rows[0]

            event = current()
            self.assertTrue(regional.eligible(event, NOW, []))
            cfg = scheduler.read(scheduler.ROOT / "config/settings.json")
            cfg["feeds"] = []
            scheduler.cycle(db, Path(folder), path, cfg, now=NOW)
            self.assertEqual(current()["status"], "hypothesis")
            self.assertIsNone(current()["is_valid"])
            (card,) = regional.opportunities(db, NOW, [])
            self.assertEqual(card["action"], "Проверить спрос")
            feed = Path(folder) / "opportunities.json"
            self.assertEqual(json.loads(feed.read_text(encoding="utf8")), [card])
            self.assertIn(
                "Проверить спрос",
                (Path(folder) / "opportunities.csv").read_text(encoding="utf-8-sig"),
            )
            self.assertEqual(
                json.loads((Path(folder) / "ranking.json").read_text(encoding="utf8")),
                [],
            )
            self.assertFalse((Path(folder) / "notifications.jsonl").exists())
            self.assertEqual(
                (card["status"], card["inn"], card["product"]),
                ("hypothesis", "7700000016", None),
            )
            self.assertEqual(
                db.execute("SELECT count(*) AS n FROM stream").fetchone()["n"], 0
            )
            self.assertFalse(regional.eligible(event, NOW, [POST["url"]]))
            self.assertFalse(regional.eligible(event, NOW + timedelta(days=8), []))
            regional.publish(db, [], {})
            self.assertFalse(regional.eligible(current(), NOW, []))
            scheduler.cycle(db, Path(folder), path, cfg, now=NOW)
            self.assertEqual(current()["status"], "rejected")
            self.assertEqual(json.loads(feed.read_text(encoding="utf8")), [])
            self.assertEqual(regional.opportunities(db, NOW, []), [])
