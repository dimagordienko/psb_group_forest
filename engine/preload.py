"""Install the reviewed, portable archive before the services start.

Only historical exports enter client_history. No DB dumps, live cursors, credentials,
contacts or registry fragments are restored into the operational pipeline.
"""

import hashlib
import json
import os
import re
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from zipfile import ZipFile

from . import client_history, demo, registry_update, scheduler
from .contracts import Settings
from .database import ROOT

# Explicit destinations exclude live, registry, config, executable files and traversal.
FOLDER = r"(?:eis-(?:month|week)|rbc-history-reviewed|fns-debt)-[a-z0-9_-]+|tender-public-replay"
ALLOWED = re.compile(
    rf"(?:(?:{FOLDER})/(?:stream\.csv|coverage\.json|sources-after\.json|"
    r"(?:monitor|timing)/[0-9]+-[a-f0-9]+\.json)|"
    r"demand-history\.json|early-archive\.json|demand-history/\d{4}-\d\d-\d\d(?:-observed)?/report\.json)"
)


def install(bundle, root):
    """Verify the whole release before writing. Restarts fill missing files only."""
    manifest = json.loads((bundle / "manifest.json").read_bytes())
    if manifest.get("version") != 1:
        raise ValueError("Неизвестная версия предзагрузки")
    with ZipFile(bundle / "history.zip") as archive:
        names = archive.namelist()
        if sorted(names) != sorted(manifest["files"]) or not names:
            raise ValueError("Состав архива не совпадает с манифестом")
        files = {}
        if sum(i.file_size for i in archive.infolist()) > 64 * 1024**2:
            raise ValueError("Слишком большой архив демонстрации")
        for name in names:
            target = root / name
            if not ALLOWED.fullmatch(name) or not target.resolve().is_relative_to(
                root.resolve()
            ):
                raise ValueError(f"Недопустимый путь {name}")
            raw = archive.read(name)
            if hashlib.sha256(raw).hexdigest() != manifest["files"][name]:
                raise ValueError(f"Контрольная сумма не совпала: {name}")
            if name.endswith(".json"):
                json.loads(raw)
            files[target] = raw

    written = 0
    for target, raw in files.items():
        if target.exists():
            if target.read_bytes() != raw:
                print("Сохранена локальная версия", target)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        # Only migrations writes during startup. A crash must not leave a partial
        # CSV that the next backfill would mistake for a complete export.
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
            path = Path(tmp.name)
            try:
                tmp.write(raw)
                tmp.close()
                path.chmod(0o644)
                if not target.exists():
                    os.replace(path, target)
                    written += 1
            finally:
                path.unlink(missing_ok=True)
    print(f"Архив {manifest['release']}. Добавлено файлов {written} из {len(files)}")
    return written


def prepare_demo(root, now):
    """Run the real demo stages in their own schema without touching live alerts."""
    folder = root / "demo"
    if (folder / "stream.csv").exists():
        return
    with closing(scheduler.connect(folder)) as db:
        cfg = Settings(feeds=[], trusted_sources=["demo"]).model_dump()
        if scheduler.cycle(
            db, folder, ROOT / "data/demo.csv", cfg, demo.items(now), now=now
        ):
            raise RuntimeError("Учебный цикл завершился с ошибками")


def main():
    root = ROOT / "runtime"
    mode = os.getenv("PRELOAD", "on")
    if mode not in {"on", "off"}:
        raise ValueError("PRELOAD должен быть on или off")
    if mode == "on":
        install(ROOT / "preload", root)
        prepare_demo(root, datetime.now(timezone.utc))
    # User-created archives still need importing when the supplied examples are disabled.
    client_history.backfill(root)
    registry = registry_update.active_registry(
        root / "registry", ROOT / "data/registry.csv"
    )
    with registry.open(encoding="utf-8-sig") as stream:
        if not stream.readline() or not stream.readline():
            print(
                "ВНИМАНИЕ: реестр МСП пуст. Архив доступен. Для новых ИНН запустите python start.py --full."
            )
        else:
            print("Файл сопоставления", registry)


if __name__ == "__main__":
    main()
