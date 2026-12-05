import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from engine.mapper import Registry
from engine.registry_loader import download, run

XML = """<Файл><Документ ИдДок="1">
<ОргВклМСП НаимОрг="Общество Север" НаимОргСокр="ООО Север" ИННЮЛ="7700000016" ОГРН="123"/>
<СведМН КодРегион="77"/>
<СвОКВЭД><СвОКВЭДОсн КодОКВЭД="41.20"/><СвОКВЭДДоп КодОКВЭД="62.01"/></СвОКВЭД>
</Документ><Документ ИдДок="2">
<ИПВклМСП ИННФЛ="500100732259"><ФИОИП Фамилия="Иванов" Имя="Иван"/></ИПВклМСП>
</Документ></Файл>"""


class Loader(unittest.TestCase):
    def test_official_snapshot_quarantines_conflicts_and_preserves_other_rows(self):
        conflicting = XML.replace('ОГРН="123"', 'ОГРН="456"')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "batch.zip"
            with ZipFile(archive, "w") as out:
                out.writestr("first.xml", XML)
                out.writestr("second.xml", conflicting)
            output = root / "registry.csv"
            cache = root / "cache"
            with self.assertRaisesRegex(ValueError, "Conflicting rows"):
                run([str(archive)], output, cache)
            self.assertFalse(output.exists())
            with self.assertLogs(level="WARNING"):
                self.assertEqual(
                    run([str(archive)], output, cache, quarantine_conflicts=True), 0
                )
            self.assertEqual(set(Registry(output).by_id), {"500100732259"})
            self.assertEqual(
                (root / "conflicting-inn.txt").read_text().splitlines(), ["7700000016"]
            )

    def test_interrupted_download_resumes(self):
        class Response(io.BytesIO):
            def __init__(self, value, status, headers):
                super().__init__(value)
                self.status, self.headers = status, headers

        payload = io.BytesIO()
        with ZipFile(payload, "w") as archive:
            archive.writestr("registry.xml", XML)
        body = payload.getvalue()
        size = len(body)
        etag = '"snapshot"'
        first = Response(body[:80], 200, {"ETag": etag, "Content-Length": str(size)})
        second = Response(
            body[80:],
            206,
            {"ETag": etag, "Content-Range": f"bytes 80-{size - 1}/{size}"},
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.zip"
            with patch(
                "engine.registry_loader.urlopen", side_effect=[first, second]
            ) as network:
                with self.assertRaisesRegex(OSError, "Incomplete download"):
                    download("https://example.invalid/snapshot.zip", path)
                self.assertEqual(path.with_suffix(".part").stat().st_size, 80)
                download("https://example.invalid/snapshot.zip", path)
                request = network.call_args.args[0]
                self.assertEqual(request.get_header("Range"), "bytes=80-")
                self.assertEqual(request.get_header("If-range"), etag)
            self.assertEqual(path.read_bytes(), body)

    def test_partial_zip_and_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "batch.zip"
            with ZipFile(archive, "w") as out:
                out.writestr("valid.xml", XML)
                out.writestr("broken.xml", "<broken")
            output = root / "registry.csv"
            cache = root / "cache"
            with self.assertLogs(level="ERROR"):
                self.assertEqual(run([str(archive)], output, cache), 1)
            part = next(cache.glob("*.csv"))
            timestamp = part.stat().st_mtime_ns
            with ZipFile(archive, "w") as out:
                out.writestr("valid.xml", XML)
            self.assertEqual(run([str(archive)], output, cache), 0)
            self.assertEqual(part.stat().st_mtime_ns, timestamp)
            registry = Registry(output)
            self.assertEqual(registry.by_id["500100732259"]["name"], "ИП Иванов Иван")
            event = {
                "claimed_inn": "",
                "subject": "ООО Север",
                "sector": "",
                "event_type": "tender",
            }
            self.assertEqual(registry.match(event)[1][0]["region"], "77")
            event.update(subject="", event_type="industry", sector="62")
            self.assertEqual(registry.match(event)[1][0]["inn"], "7700000016")
