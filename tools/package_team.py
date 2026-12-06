"""Create a local handoff from this working tree, never copying .env, logs or DB files."""

import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "runtime/docker"
TOP = [
    ".dockerignore",
    ".env.example",
    ".gitignore",
    "Dockerfile",
    "compose.yaml",
    "alembic.ini",
    "requirements.txt",
    "main.py",
    "start.py",
    "README.md",
]


def sources():
    """Allow only application inputs, tests and public documentation."""
    yield from (ROOT / name for name in TOP)
    for sub, suffixes in {
        "engine": {".py", ".html", ".js", ".css"},
        "tests": {".py", ".sql"},
        "migrations": {".py", ".mako"},
        "tools": {".py"},
        "docs": {".md"},
    }.items():
        for f in sorted((ROOT / sub).rglob("*")):
            if (
                f.is_file()
                and f.suffix in suffixes
                and not any(s.startswith(".") for s in f.relative_to(ROOT).parts)
            ):
                yield f
    yield from (ROOT / "docs/evaluation").glob("p1-*.json")
    for name in (
        "config/brands.json",
        "config/rules.yaml",
        "config/settings.json",
        "data/demo.csv",
        "data/input.example.json",
        "data/registry.csv",
        "preload/history.zip",
        "preload/manifest.json",
    ):
        yield ROOT / name


def add_full(z):
    """Include only the active complete registry and selected original replay inputs."""
    pointer = DATA / "registry/active.json"
    meta = json.loads(pointer.read_bytes())
    key = hashlib.sha256(f"{meta['url']}\n{meta['changed']}".encode()).hexdigest()[:20]
    registry = pointer.parent / key / "registry.csv"
    with registry.open("rb") as f:
        if not f.readline() or not f.readline():
            raise ValueError("Empty registry")
        f.seek(0)
        checksum = hashlib.file_digest(f, "sha256").hexdigest()
    for path in (registry, pointer):
        z.write(path, path.relative_to(ROOT))
    z.writestr(
        "team-registry.json",
        json.dumps({"key": key, "sha256": checksum, "release": meta}),
    )
    # Only this private handoff includes the source material for the P1 audits.
    for pattern in (
        "eis-month/2026-12-05/*.json",
        "eis-month/2026-12-05/cards/*.json",
        "eis-month-2026-11-06_2026-12-05-5c496f7a52/settings.json",
        "fns-debt-2026-11-25-d5bc647e9752-10/*.xml",
        "fns-debt-2026-11-25-d5bc647e9752-10/provenance.json",
        "fns-debt-2026-11-25-d5bc647e9752-10/publications.json",
        "rbc-history/publications.json",
        "rbc-history-2025-12-06_2026-12-05-1c3e7b4deb-20261205230712686681/monitor/*.json",
    ):
        files = list(DATA.glob(pattern))
        if not files:
            raise FileNotFoundError(pattern)
        for path in files:
            z.write(path, path.relative_to(ROOT))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--compact", action="store_true")
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=args.out.parent, delete=False) as staged:
        tmp = Path(staged.name)
    try:
        with ZipFile(tmp, "w", compression=ZIP_DEFLATED, compresslevel=3) as z:
            for f in sources():
                z.write(f, f.relative_to(ROOT))
            if not args.compact:
                add_full(z)
        os.replace(tmp, args.out)
    finally:
        tmp.unlink(missing_ok=True)
    print(args.out, args.out.stat().st_size)


if __name__ == "__main__":
    main()
