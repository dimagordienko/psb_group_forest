import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from engine import publication_review as review
from engine import rules, validator
from engine.database import save_publication
from engine.scheduler import connect

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
URL = "https://bulletin.example/issue"
OTHER = "https://notice.example/record"
CFG = {
    "trusted_sources": ["register"],
    "confirmed_urls": [],
    "blocked_urls": [],
    "max_age_days": 30,
}


class PublicationReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.db = connect(self.folder)
        self.addCleanup(self.db.close)
        schema = self.db.execute("SELECT current_schema() AS name").fetchone()["name"]
        self.addCleanup(self.db.execute, f"DROP SCHEMA {schema} CASCADE")

    def publication(self, url=URL, source="bulletin", title="Сообщение", ref=""):
        save_publication(
            self.db,
            {
                "source": source,
                "url": url,
                "title": title,
                "body": title,
                "case_ref": ref,
                "published": NOW.isoformat(),
            },
        )
        return self.db.execute(
            "UPDATE news SET status='parsed' WHERE url=%s RETURNING id", (url,)
        ).fetchone()["id"]

    def test_source_report_counts_publications_once_and_preserves_zero_sources(self):
        news = self.publication()
        good = self.event(news)
        self.event(news, quote="Другая запись.")
        rejected = self.publication(OTHER, "bulletin", "Без события")
        no_pass = self.publication(OTHER + "/other", "journal", "Прогноз погоды")
        self.db.execute(
            "UPDATE news SET keywords='Отсеяно · нет действия' WHERE id=ANY(%s)",
            ([rejected, no_pass],),
        )
        validator.run(self.db, dict(CFG, confirmed_urls=[URL]), NOW)
        rules.run(self.db, {"expansion": {"sale": ["А", "Б"], "why": "Основание"}})
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) AS n FROM triggers WHERE event_id=%s", (good,)
            ).fetchone()["n"],
            2,
        )
        bulletin, journal = review.source_report(self.db)
        self.assertEqual(
            bulletin,
            {
                "source": "bulletin",
                "publications": 2,
                "passed_filter": 1,
                "with_facts": 1,
                "mapped": 1,
                "unconfirmed": 0,
                "manual_review": 0,
                "validated": 1,
                "with_active_triggers": 1,
                "validated_pct": 50.0,
            },
        )
        self.assertEqual(
            (journal["source"], journal["validated_pct"], journal["passed_filter"]),
            ("journal", 0.0, 0),
        )
        self.assertEqual(review.source_report(self.db, ["journal"]), [journal])

    def event(
        self,
        news,
        method="inn",
        quote="Производство расширено.",
        warning="",
        inn="7700000016",
    ):
        return self.db.execute(
            """
            INSERT INTO events(news_id,event_type,quote,inn,map_status,matches,warning)
            VALUES (%s,'expansion',%s,%s,'mapped',%s,%s) RETURNING id
        """,
            (
                news,
                quote,
                inn,
                json.dumps(
                    [
                        {
                            "inn": inn,
                            "method": method,
                            "name": "Фирма",
                            "active": "1",
                            "region": "50",
                            "okved": "28",
                        }
                    ]
                ),
                warning,
            ),
        ).fetchone()["id"]

    def test_one_review_covers_all_facts_but_does_not_authorize_a_brand_or_role(self):
        news = self.publication()
        good = self.event(news)
        brand = self.event(news, "brand", "Начал работу филиал.")
        role = self.event(news, quote="Упомянут партнёр.", warning="check_role")
        separate = self.event(
            self.publication(OTHER, title="Другое сообщение"), quote="Открыт склад."
        )
        validator.run(self.db, CFG, NOW)
        self.assertEqual(
            [r["unconfirmed_events"] for r in review.queue(self.db)], [3, 1]
        )
        self.assertEqual(
            review.summary(self.db, CFG, NOW),
            {
                "publications": 2,
                "unconfirmed_events": 4,
                "if_each_url_confirmed_separately": {
                    "validated": 2,
                    "brand_review": 1,
                    "check_role": 1,
                },
            },
        )
        report = review.preview(self.db, URL, CFG, NOW)
        results = {r["id"]: r["if_url_confirmed"] for r in report["events"]}
        self.assertEqual(
            results,
            {
                good: {"status": "validated", "reason_code": "validated"},
                brand: {"status": "needs_manual_review", "reason_code": "brand_review"},
                role: {"status": "needs_manual_review", "reason_code": "check_role"},
            },
        )
        self.assertIsNone(report["events"][0]["amount_rub"])
        self.assertFalse(report["related_events"])
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) AS n FROM events WHERE is_valid=1"
            ).fetchone()["n"],
            0,
        )
        path = self.folder / "reviewed.json"
        review.save_reviewed_settings(path, CFG, URL)
        reviewed = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(reviewed, dict(CFG, confirmed_urls=[URL]))
        validator.run(self.db, reviewed, NOW)
        rules.run(self.db, {"expansion": {"sale": ["Продукт"], "why": "Основание"}})
        self.assertEqual(
            self.db.execute("SELECT event_id FROM triggers WHERE active=1").fetchall(),
            [{"event_id": good}],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT status FROM events WHERE id=%s", (separate,)
            ).fetchone()["status"],
            "rejected",
        )

    def test_preview_includes_other_publication_affected_by_reviewed_cancellation(self):
        original = self.event(self.publication(OTHER, "register", "Решение", "doc-5"))
        correction = self.event(
            self.publication(ref="doc-5"), quote="Результаты отменены."
        )
        report = review.preview(self.db, URL, CFG, NOW)
        (linked,) = report["related_events"]
        self.assertEqual(
            (linked["id"], linked["current"]["status"]), (original, "validated")
        )
        self.assertEqual(report["events"][0]["id"], correction)
        for item in [linked, *report["events"]]:
            self.assertEqual(
                item["if_url_confirmed"]["reason_code"], "result_cancelled"
            )

    def test_summary_simulates_each_url_separately_even_for_duplicate_facts(self):
        self.assertEqual(review.summary(self.db, CFG, NOW)["unconfirmed_events"], 0)
        self.event(self.publication(ref="doc-8"))
        self.event(self.publication(OTHER, "journal", "Выдержка", "doc-8"))
        validator.run(self.db, CFG, NOW)
        self.assertEqual(
            review.summary(self.db, CFG, NOW)["if_each_url_confirmed_separately"],
            {"validated": 2},
        )
        validator.run(self.db, dict(CFG, confirmed_urls=[URL, OTHER]), NOW)
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) AS n FROM events WHERE is_valid=1"
            ).fetchone()["n"],
            1,
        )

    def test_current_alias_is_only_a_lead_and_withdrawn_alias_disappears(self):
        self.event(self.publication())
        alias = {
            "source": "register",
            "url": OTHER,
            "title": "Сообщение",
            "body": "Сообщение",
            "published": NOW.isoformat(),
        }
        self.assertEqual(save_publication(self.db, alias), "duplicate")
        report = review.preview(self.db, URL, CFG, NOW)
        self.assertEqual([r["url"] for r in report["other_origins"]], [OTHER])
        self.assertEqual(report["events"][0]["current"]["reason_code"], "unconfirmed")
        save_publication(self.db, alias, retracted=True)
        self.assertFalse(review.preview(self.db, URL, CFG, NOW)["other_origins"])

    def test_find_document_without_shared_reference_without_transferring_trust(self):
        self.event(self.publication(ref="article-6"))
        self.event(self.publication(OTHER, "register", "Решение", "doc-5"))
        self.event(self.publication(OTHER + "/extra", "journal", "Перепечатка"))
        self.event(
            self.publication(OTHER + "/other-inn", "register", "Другое лицо"),
            inn="7700000023",
        )
        (event,) = review.preview(self.db, URL, CFG, NOW)["events"]
        self.assertEqual(
            [(c["url"], c["same_reference"]) for c in event["document_candidates"]],
            [(OTHER, False)],
        )
        self.assertEqual(event["current"]["reason_code"], "unconfirmed")
        blocked = dict(CFG, blocked_urls=[OTHER])
        self.assertFalse(
            review.preview(self.db, URL, blocked, NOW)["events"][0][
                "document_candidates"
            ]
        )

    def test_blocked_unparsed_missing_and_existing_output(self):
        self.event(self.publication())
        cfg = dict(CFG, blocked_urls=[URL])
        report = review.preview(self.db, URL, cfg, NOW)
        self.assertEqual(
            report["events"][0]["if_url_confirmed"]["reason_code"], "blocked"
        )
        path = self.folder / "settings.json"
        with self.assertRaises(ValueError):
            review.save_reviewed_settings(path, cfg, URL)
        self.assertFalse(path.exists())
        path.write_text("unchanged", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            review.save_reviewed_settings(path, CFG, URL)
        self.assertEqual(path.read_text(encoding="utf-8"), "unchanged")
        self.db.execute("UPDATE news SET status='retracted'")
        for url in (URL, OTHER):
            with self.assertRaises(ValueError):
                review.preview(self.db, url, CFG, NOW)
