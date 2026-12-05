import copy
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from engine import demand, early, mapper, regional, scheduler, validator
from tests.test_demand import article
from tests.test_regional import NOW, PRICE

CASES = (
    (
        "В Москве заводу нужна помощь электротехников",
        demand.ELECTRIC,
        "electrical-copper-v1",
        "CU-M1",
        "STEEL-41",
    ),
    (
        "В Москве комбинат закупает стальные конструкции",
        demand.STEEL,
        "steelwork-steel-v1",
        "STEEL-41",
        "AL-AD1N",
    ),
    (
        "В Москве перевозчик ищет поставщика дизтоплива",
        demand.FUEL,
        "diesel-supply-v1",
        "FUEL-DT",
        "FUEL-AI92",
    ),
)


def signals(stories, markets):
    return regional.analyze(stories, markets, early.SECTORS, [], NOW, [])["signals"]


class DirectDemandTests(unittest.TestCase):
    def test_published_pair_survives_repeat_and_withdraws_without_corroboration(self):
        story = article(CASES[0][0])
        price = dict(PRICE, symbol="CU-M1")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "registry.csv"
            path.write_text(
                "inn,name,active,region,okved\n7700000016,Север,1,77,43.21\n",
                encoding="utf8",
            )
            db = scheduler.connect(Path(folder))
            self.addCleanup(db.close)
            schema = db.execute("SELECT current_schema() AS s").fetchone()["s"]
            self.addCleanup(db.execute, f"DROP SCHEMA {schema} CASCADE")
            cfg = scheduler.read(scheduler.ROOT / "config/settings.json")
            for markets in ([price], [price], []):
                matches = signals([story], markets)
                regional.publish(db, matches, regional.candidates(path, matches))
                mapper.run(db, path)
                validator.run(db, cfg, NOW)
                cards = regional.opportunities(db, NOW, [])
                if markets:
                    (card,) = cards
                    self.assertEqual(
                        (card["status"], card["product"]), ("hypothesis", None)
                    )
                    self.assertEqual(
                        card["proof"]["markets"][0]["request_links"][0]["rule"],
                        CASES[0][2],
                    )
                else:
                    self.assertEqual(cards, [])
                self.assertEqual(
                    db.execute("SELECT count(*) AS n FROM events").fetchone()["n"], 1
                )

    def test_request_material_pairs(self):
        for title, sector, rule, symbol, unrelated in CASES:
            with self.subTest(rule=rule):
                story = article(title)
                market = dict(PRICE, symbol=symbol)
                (s,) = signals([story, story], [market])
                self.assertEqual(
                    (s["sector"], s["region"], s["ready"]), (sector, "77", True)
                )
                self.assertEqual(s["priority"], [2, 0, 1])
                (q,) = s["evidence"]
                self.assertEqual((q["request_quote"], q["request_rule"]), (title, rule))
                self.assertEqual(
                    s["markets"][0]["request_links"],
                    [{"rule": rule, "news_url": story["url"], "measures": ["price"]}],
                )
                for bad in (
                    dict(market, symbol=unrelated),
                    dict(market, region="50"),
                    dict(market, eligible=False),
                    dict(market, fresh=False),
                    dict(market, change=None),
                    dict(market, url=story["url"]),
                ):
                    (watch,) = signals([story], [bad])
                    self.assertFalse(watch["ready"])
                    self.assertEqual(watch["channels"], ["news"])
                self.assertEqual(signals([], [market]), [])

    def test_strength_is_rechecked_and_expires(self):
        title, _, _, symbol, _ = CASES[0]
        story = article("Новости предприятия в Москве", title)
        market = dict(PRICE, symbol=symbol)
        (s,) = signals([story], [market])
        self.assertTrue(demand.valid(s, NOW, [], regional.moving))
        for url in (story["url"], market["url"]):
            self.assertFalse(demand.valid(s, NOW, [url], regional.moving))
        self.assertFalse(demand.valid(s, NOW + timedelta(days=11), [], regional.moving))
        for mutate in (
            lambda t: t["evidence"][0].update(request_rule="missing"),
            lambda t: t["evidence"][0].update(request_quote="Другой текст"),
            lambda t: t["markets"][0]["request_links"][0].update(measures=["volume"]),
        ):
            altered = copy.deepcopy(s)
            mutate(altered)
            self.assertFalse(demand.valid(altered, NOW, [], regional.moving))

    def test_price_near_another_story_does_not_confirm_an_old_request(self):
        title, _, _, symbol, _ = CASES[0]
        old = dict(article(title), published=(NOW - timedelta(days=20)).isoformat())
        plan = dict(article("В Москве построят завод"), url="https://example.org/plan")
        group = next(
            s
            for s in signals([old, plan], [dict(PRICE, symbol=symbol)])
            if s["sector"] == demand.ELECTRIC
        )
        self.assertEqual(group["markets"][0]["linked_urls"], [plan["url"]])
        self.assertNotIn("request_links", group["markets"][0])
        self.assertFalse(group["ready"])

    def test_volume_is_a_separate_measure_on_the_same_channel(self):
        title, _, _, _, _ = CASES[2]
        market = dict(
            PRICE,
            symbol="MOEX-DTL-X",
            fresh=False,
            turnover={
                "eligible": True,
                "pairs": 3,
                "first": 300,
                "last": 350,
                "start": "2026-11-25",
                "end": "2026-12-04",
            },
        )
        for fresh, expected in ((False, ["volume"]), (True, ["price", "volume"])):
            (s,) = signals([article(title)], [dict(market, fresh=fresh)])
            self.assertTrue(s["ready"])
            self.assertEqual(s["channels"], ["news", "market"])
            self.assertEqual(s["markets"][0]["request_links"][0]["measures"], expected)
            self.assertTrue(demand.valid(s, NOW, [], regional.moving))
        market["turnover"]["eligible"] = False
        self.assertFalse(signals([article(title)], [market])[0]["ready"])

    def test_rejects_ambiguous_cancelled_and_unrelated_mentions(self):
        market = dict(PRICE, symbol="CU-M1")
        for title in (
            "Заводу нужны электромонтажники",
            "В Москве и Казани заводу нужны электромонтажники",
            "В Москве заводу больше не нужны электромонтажники",
            "В Москве заводу нужны электромонтажники?",
            "В Москве заводу нужны электромонтажники, но поиск прекращён",
            "В Москве компания предлагает услуги электромонтажников",
            "В Москве заводу нужны юристы. Электрики обсуждают новый проект",
            "В Москве завод закрыл выставку, дачникам нужны электрики",
            "Дайджест дня в Москве. Заводу нужны электрики",
        ):
            with self.subTest(title=title):
                self.assertEqual(signals([article(title)], [market]), [])
