import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from engine import registry_update
from engine import vps_registry

RELEASE = registry_update.Release(
    "https://file.nalog.ru/opendata/7707329152-rsmp/fixture.zip", "2026-11-10", "2026-12-10"
)
HEADER = "inn,name,active,okved,region,ogrn,aliases,extra_okved\n"
COMPANY = "7700000016,Fixture,1,41.20,77,,,\n"


class VpsRegistryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def install(self, root):
        path = registry_update.snapshot(root, RELEASE)
        path.parent.mkdir(exist_ok=True)
        path.write_text(HEADER + COMPANY, encoding="utf-8")
        (root / "active.json").write_text(json.dumps(asdict(RELEASE)), encoding="utf-8")

    def test_bootstrap_and_reuse_offline(self):
        with patch.object(registry_update, "refresh", side_effect=self.install) as load:
            self.assertEqual(vps_registry.ensure(self.root), RELEASE)
            self.assertEqual(vps_registry.ensure(self.root), RELEASE)
            self.assertEqual(vps_registry.ensure(self.root, check=True), RELEASE)
            load.assert_called_once_with(self.root)
            vps_registry.ensure(self.root, refresh=True)
            self.assertEqual(load.call_count, 2)

    def test_partial_file_and_header_do_not_count(self):
        self.install(self.root)
        (self.root / "active.json").unlink()
        with patch.object(registry_update, "refresh") as load:
            with self.assertRaises(RuntimeError):
                vps_registry.ensure(self.root, check=True)
            load.assert_not_called()
            with self.assertRaises(RuntimeError):
                vps_registry.ensure(self.root)
        self.install(self.root)
        registry_update.snapshot(self.root, RELEASE).write_text(HEADER)
        with self.assertRaises(ValueError):
            vps_registry.ensure(self.root, check=True)

    def test_missing_active_csv_recovered(self):
        self.install(self.root)
        registry_update.snapshot(self.root, RELEASE).unlink()
        with patch.object(registry_update, "refresh", side_effect=self.install) as load:
            self.assertEqual(vps_registry.ensure(self.root), RELEASE)
            load.assert_called_once()

    def test_download_failure_propagates(self):
        with patch.object(registry_update, "refresh", side_effect=OSError("network")):
            with self.assertRaisesRegex(OSError, "network"):
                vps_registry.ensure(self.root)
