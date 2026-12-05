import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from engine import ru_sources as ru
from engine.early import boost, signals, thread

NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
TEXT = "Мы нанимаем 12 сотрудников для производства металлоконструкций по новым договорам с заказчиками нашего завода."
MOVE = {"symbol": "STEEL-41", "fresh": True, "change": 3}


def discussion(text=TEXT, ages=(1,) * 6 + (3,) * 4):
    rows = [
        ((NOW - timedelta(days=age)).isoformat(), text, str(i))
        for i, age in enumerate(ages)
    ]
    return thread("habr", "123", "Металлоконструкции", rows, NOW)


class EarlyTests(unittest.TestCase):
    def test_joint_signal_and_code_boundary(self):
        sectors = signals([MOVE], [discussion(), discussion()])
        self.assertEqual(boost("25.11.1", sectors), 6)
        self.assertEqual(boost("25.110", sectors), 0)
        self.assertEqual(boost("25.11", signals([], [discussion()])), 0)
        self.assertEqual(boost("25.11", signals([MOVE], [])), 0)
        for m in [
            dict(MOVE, fresh=False),
            dict(MOVE, change=2.99),
            dict(MOVE, change=-8),
        ]:
            self.assertEqual(boost("25.11", signals([m], [discussion()])), 0)

    def test_inactive_negative_and_short(self):
        self.assertIsNone(discussion(ages=(1,) * 9))
        self.assertIsNone(discussion(ages=(1,) * 5 + (3,) * 5))
        self.assertIsNone(discussion(ages=(8,) * 20))
        self.assertEqual(
            discussion(TEXT.replace("нанимаем", "не нанимаем"))["hints"], []
        )
        self.assertEqual(discussion("We are hiring for a data center")["hints"], [])

    def test_series_separation_and_freshness(self):
        history = {}

        def sample(code, price, day):
            item = ru.point(code, code, price, "руб", "РФ", "https://example.org", day)
            ru.compare([item], history, day)
            return item

        day = NOW.date()
        sample("W1", 100, day - timedelta(days=7))
        self.assertIsNone(sample("W2", 150, day)["change"])
        self.assertEqual(sample("W1", 105, day)["change"], 5)
        self.assertIsNone(sample("W1", 110, day + timedelta(days=15))["change"])
        self.assertEqual(signals([dict(MOVE, eligible=False)], []), [])

    def test_precious_excludes_future_and_stale(self):
        raw = b'<Metall><Record Code="1" Date="28.11.2026"><Buy>100,0</Buy></Record><Record Code="1" Date="05.12.2026"><Buy>105</Buy></Record><Record Code="1" Date="06.12.2026"><Buy>999</Buy></Record></Metall>'
        self.assertEqual(
            next(iter(ru.precious(lambda _: raw, NOW.date())))["change"], 5
        )
        self.assertFalse(
            next(iter(ru.precious(lambda _: raw, NOW.date() + timedelta(days=20))))[
                "fresh"
            ]
        )

    def test_nested_forum_and_quotes(self):
        html = '<div data-commentID="7"><time datetime="2026-12-04T12:00:00Z"></time><div data-role="commentContent"><blockquote>чужая цитата</blockquote><div>свой текст</div></div></div>'
        self.assertEqual(
            ru.posts("https://example.org/", lambda _: html.encode()),
            [("2026-12-04T12:00:00Z", "свой текст", "7")],
        )
        with self.assertRaises(ValueError):
            ru.posts("https://example.org/", lambda _: b"<html/>")

    def test_exchange_contract_and_volume(self):
        def row(code, volume, expiry):
            cells = [
                "1",
                "WHEAT-12.26",
                code,
                "",
                "",
                "12345",
                "1%",
                volume,
                "",
                "",
                "",
                "",
                expiry,
            ]
            return (
                "<tr>"
                + "".join(
                    f'<td symbol="MOEX.{code}">{c}</td>' if i == 2 else f"<td>{c}</td>"
                    for i, c in enumerate(cells)
                )
                + "</tr>"
            )

        html = (
            row("old", "9", "2026-12-01")
            + row("zero", "0", "2026-12-10")
            + row("near", "10", "2026-12-18")
            + row("far", "30", "2027-01-01")
        )
        self.assertEqual(
            [m["symbol"] for m in ru.futures(html, NOW.date())], ["MOEX-WHEAT-near"]
        )

    def test_plastic_post_and_external_link(self):
        raw = "<feed><entry><id>https://forum.e-plastic.ru/viewtopic.php?p=5</id><title>Полимеры</title><published>2026-12-04T12:00:00Z</published><content>текст</content></entry></feed>"
        self.assertEqual(len(ru.plastic_threads(lambda _: raw.encode())["Полимеры"]), 1)
        with self.assertRaises(ValueError):
            ru.plastic_threads(
                lambda _: raw.replace("forum.e-plastic.ru", "example.org").encode()
            )

    def test_new_sectors(self):
        cases = [
            ("сельхозтехники", "MOEX-WHEAT-X", "28.30"),
            ("ремонта грузовиков", "FUEL-DT", "45.20"),
            ("котельных", "FUEL-DT", "43.22"),
            ("ювелирных изделий", "CBR-1", "32.12"),
            ("кондитерских изделий", "MOEX-SUGAR-X", "10.72"),
        ]
        for term, symbol, code in cases:
            with self.subTest(term=term):
                t = discussion(TEXT.replace("металлоконструкций", term))
                m = dict(MOVE, symbol=symbol)
                self.assertEqual(boost(code, signals([m], [t])), 6)
                self.assertEqual(boost(code, signals([dict(m, fresh=False)], [t])), 0)
        for term, symbol in [
            ("композитов", "COMP-X"),
            ("полимеров", "POLY-X"),
            ("кабеля", "CU-M1"),
        ]:
            t = discussion(TEXT.replace("металлоконструкций", term))
            sector = signals([dict(MOVE, symbol=symbol, eligible=False)], [t])[0]
            self.assertEqual(sector["bonus"], 0)
            self.assertTrue(sector["context"])


class NetworkTests(unittest.TestCase):
    def test_retry_timeout_only_once_and_respect_denial(self):
        from urllib.error import HTTPError

        from engine.early import read

        url = "https://example.org"
        with (
            patch("engine.early.time.sleep"),
            patch(
                "engine.early.read_response", side_effect=[TimeoutError(), b"ok"]
            ) as get,
        ):
            self.assertEqual(read(url), b"ok")
            self.assertEqual(get.call_count, 2)
        with patch(
            "engine.early.read_response",
            side_effect=HTTPError(url, 403, "denied", {}, None),
        ) as get:
            with self.assertRaises(HTTPError):
                read(url)
            self.assertEqual(get.call_count, 1)


class RussianPriceTests(unittest.TestCase):
    def test_public_tables_and_missing_values(self):
        day = NOW.date()
        steel = '<h4 class="price-date">30 ноября 2026 года</h4><tr><td><a href="/statistics#asrt41">Арматура</a></td><td>52,650.0</td><td>-2%</td></tr>'
        self.assertEqual(next(ru.steel(steel, day))["last"], 52650)
        fuel = 'Актуальные данные на 5 декабря 2026 <div class="fuelindex-card__title">АИ-92</div><span itemprop="price">69,97</span>'
        self.assertEqual(next(ru.fuel(fuel, day))["last"], 69.97)
        self.assertEqual(list(ru.aluminium("Цена по запросу", day)), [])
        self.assertFalse(next(ru.aluminium("Цена: от 260 р/кг", day))["eligible"])
        self.assertFalse(next(ru.copper("Цена: 570 р/кг", day))["eligible"])
        self.assertEqual(
            list(
                ru.composites("<tr><td>Стеклоткань</td><td>договорная</td></tr>", day)
            ),
            [],
        )
        item = next(
            ru.composites("<tr><td>Стеклоткань Т-23</td><td>58 руб/м2</td></tr>", day)
        )
        self.assertFalse(item["eligible"])
        self.assertEqual(item["last"], 58)
        table = '<tr><td>Полимер</td><td>Ноя</td></tr><tr><td><a href="/ppi/pp/">ПП</a></td><td>177.73</td><td>3.93</td><td>+2.26</td></tr>'
        self.assertFalse(next(ru.polymers(table, day))["eligible"])

    def test_klerk_excludes_deleted_and_quoted_messages(self):
        import json

        row = {
            "created_at": NOW.isoformat(),
            "post_number": 3,
            "post_type": 1,
            "cooked": "<aside>чужое</aside>своё",
        }
        raw = json.dumps(
            {"post_stream": {"posts": [row, dict(row, deleted_at=NOW.isoformat())]}}
        )
        self.assertEqual(
            ru.klerk_posts("https://club.klerk.ru/t/1", lambda _: raw),
            [(NOW.isoformat(), " своё", "3")],
        )
