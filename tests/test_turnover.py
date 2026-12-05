import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from engine import ru_sources, turnover

NOW = datetime(2026, 12, 5, 11, tzinfo=turnover.MSK)
TODAY = NOW.date()


def card(age, contracts, cash="1,5"):
    return f"<div>Дата торгов</div> {TODAY - timedelta(days=age)} Объем контрактов, сегодня {contracts} Объем сегодня, млн руб {cash}"


def sample(recent):
    market = {"symbol": "MOEX-WHEAT-W4Z6", "name": "Пшеница"}
    history = {}
    for age, count in [
        (10, 100),
        (9, 100),
        (8, 100),
        *zip((3, 2, 1), recent, strict=True),
    ]:
        turnover.record(market, card(age, count), TODAY, history)
    return market, history


class TurnoverTests(unittest.TestCase):
    def test_weekend_price_and_volume_history_are_separate(self):
        def prices(html, day):
            yield ru_sources.point("MOEX-WHEAT-X", "W", 9, "RUB", "test", "card", day)

        history = {"MOEX-WHEAT-X|W|RUB": {"2026-11-28": 999}}

        def attempt(label, fn, *args):
            return fn(*args)

        with (
            patch.object(ru_sources, "SOURCES", [("test", "list", prices)]),
            patch.object(ru_sources, "precious", return_value=[]),
        ):
            for age, price in [(8, 10), (1, 11)]:

                def read(url, age=age, price=price):
                    return (card(age, 123) + f" Последняя цена {price}").encode()

                (market,) = ru_sources.load_prices(read, TODAY, history, attempt)
        self.assertEqual(
            (market["start"], market["end"], market["change"]),
            ("2026-11-27", "2026-12-04", 10),
        )
        self.assertEqual(market["turnover"]["pairs"], 1)
        self.assertEqual(market["turnover"]["last"], 123)

    def test_two_week_comparison_and_expiry(self):
        m, history = sample([110, 120, 130])
        t = turnover.record(m, card(1, 130), TODAY, history)
        self.assertEqual(
            (t["first"], t["last"], t["change"], t["pairs"]), (300, 360, 20, 3)
        )
        self.assertEqual(t["last_mln_rub"], 4.5)
        self.assertTrue(turnover.rising(m, NOW))
        self.assertFalse(turnover.rising(m, NOW + timedelta(days=8)))
        self.assertFalse(turnover.rising(m, NOW - timedelta(days=1)))
        self.assertFalse(turnover.rising(dict(m, eligible=False), NOW))
        self.assertFalse(turnover.rising({}, NOW))

    def test_single_spike_is_not_sustained_growth(self):
        for recent in ([100, 100, 300], [90, 90, 90], [100, 100, 100]):
            m, _ = sample(recent)
            self.assertFalse(turnover.rising(m, NOW))

    def test_no_cross_expiry_or_intraday_comparison(self):
        m, history = sample([110, 120, 130])
        other = dict(m, symbol="MOEX-WHEAT-W4H7")
        t = turnover.record(other, card(1, "5 647", "—"), TODAY, history)
        self.assertEqual(t["latest"], 5647)
        self.assertIsNone(t["latest_mln_rub"])
        self.assertIsNone(t["change"])
        self.assertFalse(turnover.rising(other, NOW))
        turnover.record(m, card(0, 9999), TODAY, history)
        t = turnover.record(m, card(0, 8888), TODAY + timedelta(days=1), history)
        self.assertEqual(t["last"], 360)
        with self.assertRaises(ValueError):
            turnover.record(m, card(-1, 100), TODAY, history)
        with self.assertRaises(ValueError):
            turnover.observation("Объем контрактов, сегодня 500")
