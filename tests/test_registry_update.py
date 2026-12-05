import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine import registry_update as updater

BASE = "https://file.nalog.ru/opendata/7707329152-rsmp/"
OLD = updater.Release(BASE + "old.zip", "2026-10-10", "2026-11-10")
NEW = updater.Release(BASE + "new.zip", "2026-11-10", "2026-12-10")


class RegistryUpdate(unittest.TestCase):
    def test_catalog_distinguishes_current_and_previous_releases(self):
        html = f"""<table>
        <tr><td>Гиперссылка (URL) на набор</td><td><a href="{NEW.url}">ZIP</a></td></tr>
        <tr><td>Дата последнего внесения изменений</td><td>10.11.2026</td></tr>
        <tr><td>Дата актуальности</td><td>10.12.2026</td></tr>
        <tr><td>Гиперссылки (URL) на предыдущие релизы набора данных</td>
        <td><a href="{OLD.url}">ZIP</a></td></tr></table>"""
        self.assertEqual(updater.parse_catalog(html), (NEW, (OLD.url,)))
        with self.assertRaises(ValueError):
            updater.parse_catalog(html.replace(NEW.url, "https://example.com/new.zip"))

    def test_partial_update_preserves_previous_snapshot_and_retries(self):
        def import_release(_urls, output, _cache, *, quarantine_conflicts):
            self.assertTrue(quarantine_conflicts)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text("inn,name\n7700000016,Example\n", encoding="utf-8")
            return importer.call_count == 2

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(
                updater,
                "fetch_catalog",
                side_effect=[(OLD, ()), (NEW, ()), (NEW, ()), (NEW, ()), (OLD, ())],
            ),
            patch.object(
                updater.registry_loader, "run", side_effect=import_release
            ) as importer,
        ):
            root = Path(directory)
            fallback = root / "fallback.csv"
            updater.refresh(root)
            self.assertEqual(
                updater.active_registry(root, fallback), updater.snapshot(root, OLD)
            )
            with self.assertRaisesRegex(RuntimeError, "incomplete"):
                updater.refresh(root)
            self.assertEqual(
                updater.active_registry(root, fallback), updater.snapshot(root, OLD)
            )
            updater.refresh(root)
            updater.refresh(root)
            updater.refresh(root)
            self.assertEqual(
                updater.active_registry(root, fallback), updater.snapshot(root, NEW)
            )
            self.assertEqual(importer.call_count, 3)
