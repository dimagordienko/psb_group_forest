import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from engine.outcome_charts import channel_links, eis_outcomes, rbc_reviewed_outcomes


class ChartSnapshots(unittest.TestCase):
    def test_reviewed_rbc_replays_keep_one_denominator_and_one_case_per_url(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(rbc_reviewed_outcomes(root))
            for name in ("10", "20"):
                folder = root / ("rbc-history-reviewed-" + name)
                (folder / "monitor").mkdir(parents=True)
                (folder / "sources-after.json").write_text('[{"source":"rbc","publications":2}]')
                (folder / "stream.csv").write_text("url;active;notified_at\na;1;stamp\na;1;stamp\n")
                (folder / "monitor" / (name + ".json")).write_text(json.dumps({
                    "stage": "all", "state": "ok", "news": [
                        {"url":"a", "events":[{}, {}]},
                        {"url":"b", "events":[], "status":"parsed", "passed":False},
                    ]
                }))
            self.assertEqual(rbc_reviewed_outcomes(root),
                             {"counts": {"delivered": 1, "filtered": 1}, "run": "20.json"})

    def test_channels_count_ready_signals_once(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            signals = [
                {"ready": True, "channels": ["news", "news"]},
                {"ready": True, "channels": ["news", "market"]},
                {"ready": True},
                {"ready": False, "channels": ["news", "market"]},
            ]
            (root / "early.json").write_text(json.dumps({"regional": {"signals": signals}}))
            snap, = channel_links(root, "all")
            self.assertEqual(snap["counts"], {"single": 1, "linked": 1, "unknown": 1})
            self.assertEqual(snap["channels"], {"news": 2, "market": 1})
            self.assertEqual(channel_links(root, "archive"), [])
            self.assertEqual(channel_links(root, "demo"), [])

    def test_only_complete_archive_counts_contracts_once(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "eis-month-sample"
            monitor = folder / "monitor"
            monitor.mkdir(parents=True)
            coverage = folder / "coverage.json"
            period = dict(start="2026-11-06", end="2026-12-05", imported=2)
            coverage.write_text(json.dumps(period))
            (folder / "stream.csv").write_text(
                "url;active;notified_at\na;1;2026-12-05\na;1;2026-12-05\nb;0;2026-12-01\n"
            )
            (monitor / "1.json").write_text(json.dumps({
                "stage": "all", "state": "ok",
                "news": [
                    {"url": "a", "status": "parsed", "passed": True, "events": []},
                    {"url": "b", "status": "parsed", "passed": True, "events": [
                        {"is_valid": 0, "products": []}
                    ]},
                ],
            }))
            self.assertEqual(eis_outcomes(root)["counts"], {"later": 1, "delivered": 1})
            coverage.write_text(json.dumps(dict(period, imported=3)))
            self.assertIsNone(eis_outcomes(root))
