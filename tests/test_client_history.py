import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from engine import client_history as history
from engine import scheduler
from engine import contact_store
from engine.database import schema_for


class DurableHistory(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = scheduler.connect(self.root / "live")
        self.addCleanup(self.db.close)
        self.addCleanup(
            self.db.execute,
            "DROP SCHEMA " + schema_for(self.root / "live") + " CASCADE",
        )
        self.row = {
            "origin": history.LIVE,
            "event_key": "key",
            "kind": "sale",
            "product": "A",
            "company": "Север",
            "inn": "123",
            "source": "news",
            "quote": "Заказ",
        }

    def test_publish_to_shared_schema_and_read_from_another_connection(self):
        # Shadow only this session's stream, leaving the actual view intact.
        self.db.execute("""CREATE TEMP VIEW stream AS SELECT 1 AS id,'123' AS inn,
            'Север' AS company,'77' AS region,'contract' AS event_type,
            'sale' AS kind,'Оборотный кредит' AS product,'Проверить' AS rationale,
            'Заказ' AS quote,'news' AS source,'2026-12-05' AS published,
            'https://example.org/1' AS url""")
        with patch.object(history, "RUNTIME", self.root):
            history.publish(self.db, self.root / "live", [])
            history.publish(self.db, self.root / "live", [])
        with history.connection(self.root) as reader:
            (row,) = history.feed(reader, "live")
            (notice,) = history.notices(reader, 0)["items"]
            self.assertEqual(row["event_key"], notice["event_key"])
            self.assertEqual(notice["company"], "Север")
            self.assertEqual(
                reader.execute("SHOW transaction_read_only").fetchone()[
                    "transaction_read_only"
                ],
                "on",
            )

    def test_policy_projection_does_not_modify_archived_offer_or_send_alert(self):
        base = dict(self.row, origin="Архив ЕИС", event_type="contract",
                    quote="Компания заключила контракт.", rationale="Ранее выданное основание")
        history.save(self.db, [dict(base, product=p) for p in ("Оборотный кредит", "Накопительный счёт")])
        (current,) = history.feed(self.db, "archive")
        self.assertEqual((current["product"], current["recorded_rationale"]),
                         ("Оборотный кредит", base["rationale"]))
        archived = history.feed(self.db, "archive", policy_view="recorded")
        self.assertEqual({r["product"] for r in archived}, {"Оборотный кредит", "Накопительный счёт"})
        self.assertTrue(all(r["rationale"] == base["rationale"] for r in archived))
        self.assertEqual(history.notices(self.db, 0)["items"], [])
        self.assertEqual(self.db.execute("SELECT COUNT(*) AS n FROM client_history").fetchone()["n"], 2)

    def test_live_changes_keep_archive_and_contacts_separate(self):
        now = datetime(2026, 12, 6, tzinfo=timezone.utc)
        inn = "7700000016"
        other = "7700000023"
        card = dict(self.row, inn=inn, region="77", status="hypothesis",
                    proof={"sector": "A", "channels": ["news"]})
        archive = dict(card, inn=other, origin="Архив")
        history.save(self.db, prospects=[archive])
        history.save(self.db, [dict(self.row, inn=inn)], [card], refresh=True)
        live = lambda: history.candidates(self.db, "live")["regional"]["opportunities"]
        self.assertEqual([r["inn"] for r in live()], [inn])
        self.assertEqual(contact_store.due(self.db, now), [inn, other])
        contact_store.record(self.db, inn, "found", "INFO@example.org", now)
        contact_store.record(self.db, other, "missing", None, now)
        cards = live() + history.feed(self.db, "live")
        contact_store.attach(self.db, cards, now)
        self.assertEqual([r["contacts"][0]["value"] for r in cards], ["info@example.org"] * 2)
        self.assertEqual(contact_store.due(self.db, now), [])
        self.assertEqual(contact_store.due(self.db, now + timedelta(days=1)), [other])
        history.save(self.db, prospects=[dict(card, inn=other)], refresh=True)
        self.assertEqual(history.feed(self.db, "live"), [])
        self.assertEqual([r["inn"] for r in live()], [other])
        self.assertEqual(len(history.candidates(self.db)["regional"]["opportunities"]), 2)
        rows = live()
        contact_store.attach(self.db, rows, now)
        self.assertEqual((rows[0]["contact_status"], rows[0]["contacts"]), ("missing", []))
        contact_store.attach(self.db, cards, now + timedelta(days=30))
        self.assertTrue(all(not r["contacts"] for r in cards))

    def test_import_is_idempotent_and_never_overrides_newer_result(self):
        now = datetime(2026, 12, 6, tzinfo=timezone.utc)
        inn = "7700000016"
        old = dict(status="found", email="office@example.org", checked=now.isoformat(), format=3)
        (self.root / "company-contacts.json").write_text(json.dumps({
            inn: old, "7700000023": dict(old, format=1)
        }), encoding="utf8")
        contact_store.import_verified(self.db, self.root, now)
        self.assertEqual(self.db.execute("SELECT inn FROM company_contacts").fetchall(), [{"inn": inn}])
        contact_store.record(self.db, inn, "error", None, now + timedelta(hours=1))
        contact_store.import_verified(self.db, self.root, now + timedelta(hours=2))
        row = self.db.execute("SELECT * FROM company_contacts").fetchone()
        self.assertIsNone(row["email"])
        self.assertEqual(row["retry_at"], now + timedelta(hours=3))

    def test_one_alert_per_new_event_and_retention(self):
        save = lambda rows: history.save(self.db, rows, refresh=True, alerts=True)
        save([self.row, dict(self.row, product="B")])
        initial = history.notices(self.db, None)
        self.assertEqual(initial["items"], [])
        self.assertEqual(len(history.notices(self.db, 0)["items"]), 1)
        save([])
        self.assertEqual(history.feed(self.db, "live"), [])
        self.assertEqual(len(history.feed(self.db, "archive")), 2)
        save([self.row, dict(self.row, product="C")])
        self.assertEqual(history.notices(self.db, initial["cursor"])["items"], [])
        save([dict(self.row, event_key="new")])
        self.assertEqual(
            [
                r["event_key"]
                for r in history.notices(self.db, initial["cursor"])["items"]
            ],
            ["new"],
        )
        self.assertEqual(len(history.feed(self.db, "all")), 4)

    def test_browser_alert_cursor_skips_retired_and_keeps_remaining_product(self):
        primary = dict(self.row, event_key="two-products")
        sibling = dict(primary, product="second")
        retired = [dict(self.row,event_key=f"old-{i}") for i in range(60)]
        active = [dict(self.row,event_key=f"active-{i}") for i in range(54)]
        history.save(self.db,[*retired,primary,sibling,*active],alerts=True)
        history.save(self.db,[sibling,*active],alerts=True,refresh=True)
        page = history.notices(self.db,0,active_only=True)
        self.assertEqual(len(page["items"]),50)
        more = history.notices(self.db,page["cursor"],active_only=True)
        self.assertEqual([r["event_key"] for r in page["items"]+more["items"]],
                         ["two-products",*(r["event_key"] for r in active)])
        history.save(self.db,[dict(self.row,event_key="retired-last")],alerts=True)
        history.save(self.db,[],refresh=True)
        end=history.notices(self.db,more["cursor"],active_only=True)
        self.assertEqual(end["items"],[])
        self.assertGreater(end["cursor"],more["cursor"])
        self.assertEqual(end["cursor"],history.notices(self.db,None)["cursor"])
        self.assertEqual(history.notices(self.db,more["cursor"])["items"][0]["event_key"],"retired-last")

    def test_worker_continues_after_failure_and_reuses_contact_by_inn(self):
        from engine import contact_worker

        now = datetime(2026, 12, 6, tzinfo=timezone.utc)
        history.save(self.db, [
            dict(self.row, inn="7700000016"),
            dict(self.row, inn="7700000023", event_key="second"),
            dict(self.row, inn="7700000023", event_key="third"),
        ])
        with patch.object(history, "RUNTIME", self.root), patch.object(
            contact_worker, "datetime"
        ) as clock, patch.object(contact_worker.time, "sleep"), patch.object(
            contact_worker, "lookup", side_effect=[TimeoutError(), "office@example.org"]
        ) as lookup:
            clock.now.return_value = now
            contact_worker.batch(20)
            contact_worker.batch(20)
            self.assertEqual(lookup.call_count, 2)
        rows = history.feed(self.db, "live")
        contact_store.attach(self.db, rows, now)
        self.assertEqual(sorted(r["contact_status"] for r in rows), ["error", "found", "found"])
        self.assertEqual(contact_store.due(self.db, now + timedelta(hours=2)), ["7700000016"])

    def test_reconciliation_retires_stale_cards_without_alerts(self):
        from engine import contact_worker

        now = datetime(2026, 12, 6, tzinfo=timezone.utc)
        history.save(self.db, [self.row], alerts=True)
        with patch.object(history, "RUNTIME", self.root):
            contact_worker.reconcile(now)
            contact_worker.reconcile(now)
        self.assertEqual(history.feed(self.db, "live"), [])
        self.assertEqual(len(history.feed(self.db, "archive")), 1)
        self.assertEqual(len(history.notices(self.db, 0)["items"]), 1)

    def test_import_survives_missing_files_and_stays_silent(self):
        row = dict(
            self.row,
            product="Оборотный кредит",
            event_type="contract",
            region="77",
            rationale="",
            published="2026-12-05",
            url="https://example.org/item",
        )
        log = self.root / "live/notifications.jsonl"
        log.write_text(json.dumps(row) + "\n", encoding="utf8")
        report = self.root / "demand-history.json"
        card = {
            "inn": "123",
            "region": "77",
            "status": "hypothesis",
            "proof": {"sector": "ИТ"},
        }
        report.write_text(
            json.dumps({"regional": {"as_of": "2026-12-05", "opportunities": [card]}}),
            encoding="utf8",
        )
        # Migration imports and counts the original decisions on each run.
        # The migrations container has no product policy mounted.
        with patch.object(history, "current_policy", side_effect=AssertionError("unexpected policy lookup")):
            history.backfill(self.root)
            history.backfill(self.root)
        log.unlink()
        report.unlink()
        self.assertEqual(len(history.feed(self.db, "all")), 1)
        self.assertEqual(
            len(history.candidates(self.db)["regional"]["opportunities"]), 1
        )
        self.assertEqual(history.notices(self.db, 0)["items"], [])
        self.assertEqual(
            self.db.execute("SELECT count(*) AS n FROM client_history").fetchone()["n"],
            2,
        )
