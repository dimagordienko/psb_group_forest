import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from engine.database import ROOT
from engine.monitor import client_history, registry_status
from engine.outcome_charts import eis_outcomes, rbc_reviewed_outcomes
from engine.preload import install
from start import initialize_env, registry_ready


class PortableHistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.dest = self.root / "runtime"

    def test_release_works_without_local_database_or_runtime(self):
        self.assertGreater(install(ROOT / "preload", self.dest), 0)
        self.assertTrue(client_history(self.dest, "archive"))
        self.assertEqual(client_history(self.dest, "live"), [])
        self.assertTrue(eis_outcomes(self.dest)["counts"]["delivered"])
        self.assertTrue(rbc_reviewed_outcomes(self.dest)["counts"]["filtered"])
        self.assertFalse((self.dest / "early.json").exists())
        self.assertFalse((self.dest / "registry/active.json").exists())
        self.assertTrue((self.dest / "early-archive.json").is_file())

    def test_repair_missing_file_without_replacing_local_results(self):
        install(ROOT / "preload", self.dest)
        existing = self.dest / "demand-history.json"
        existing.write_text('{"local":true}')
        self.assertEqual(install(ROOT / "preload", self.dest), 0)
        (self.dest / "early-archive.json").unlink()
        self.assertEqual(install(ROOT / "preload", self.dest), 1)
        self.assertEqual(json.loads(existing.read_bytes()), {"local": True})

    def test_bad_hash_and_unsafe_destinations_are_rejected_before_any_write(self):
        for name in [
            "../outside.json",
            "live/stream.csv",
            "registry/active.json",
            "early-archive.json",
        ]:
            with self.subTest(name=name):
                files = {"demand-history.json": b"{}", name: b"{}"}
                hashes = {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}
                if name == "early-archive.json":
                    hashes[name] = "wrong"
                with ZipFile(self.root / "history.zip", "w") as z:
                    for k, v in files.items():
                        z.writestr(k, v)
                (self.root / "manifest.json").write_text(
                    json.dumps({"version": 1, "files": hashes})
                )
                with self.assertRaises(ValueError):
                    install(self.root, self.dest)
                self.assertFalse(self.dest.exists())

    def test_existing_env_is_untouched(self):
        (self.root / ".env.example").write_text("POSTGRES_PASSWORD=\n")
        self.assertTrue(initialize_env(self.root))
        env = self.root / ".env"
        self.assertGreater(len(env.read_text().splitlines()[0].split("=")[1]), 32)
        env.write_text("EXISTING=yes\n")
        self.assertFalse(initialize_env(self.root))
        self.assertEqual(env.read_text(), "EXISTING=yes\n")

    def test_header_only_is_not_a_registry(self):
        folder = self.root / "data"
        folder.mkdir()
        path = folder / "registry.csv"
        path.write_text("inn,name\n")
        self.assertFalse(registry_ready(self.root))
        path.write_text("inn,name\n123,test\n")
        self.assertTrue(registry_ready(self.root))

    def test_packaged_registry_identity_and_corruption(self):
        meta = {
            "url": "https://example.org/registry.zip",
            "changed": "2026-11-10",
            "valid_until": "2026-12-10",
        }
        key = hashlib.sha256(f"{meta['url']}\n{meta['changed']}".encode()).hexdigest()[
            :20
        ]
        runtime = self.dest / "docker"
        folder = runtime / "registry" / key
        folder.mkdir(parents=True)
        (folder.parent / "active.json").write_text(json.dumps(meta))
        csv = folder / "registry.csv"
        csv.write_bytes(b"inn,name\n123,example\n")
        receipt = {"key": key, "sha256": hashlib.sha256(csv.read_bytes()).hexdigest()}
        (self.root / "team-registry.json").write_text(json.dumps(receipt))
        self.assertTrue(registry_ready(self.root))
        self.assertEqual(
            registry_status(runtime),
            {
                "has_rows": True,
                "release": meta["changed"],
                "valid_until": meta["valid_until"],
            },
        )
        csv.write_bytes(b"inn,name\n")
        self.assertFalse(registry_status(runtime)["has_rows"])
        with self.assertRaises(ValueError):
            registry_ready(self.root)
