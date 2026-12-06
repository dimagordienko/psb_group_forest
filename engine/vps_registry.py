"""Bootstrap the official SME snapshot before allowing production workers to start."""

import argparse
import csv
import logging
from pathlib import Path

from . import registry_loader, registry_update
from .mapper import valid_inn


def installed(root):
    """Trust the importer's atomic release marker; a CSV in the cache is unfinished."""
    release = registry_update.read_active(root)
    if release is None:
        return None
    if list(registry_update.archive_links([release.url])) != [release.url]:
        raise ValueError("Unexpected source in registry/active.json")
    snapshot = registry_update.snapshot(root, release)
    if not snapshot.is_file():
        return None
    with snapshot.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream)
        first = next(rows, None)
        if (
            not first
            or not set(registry_loader.FIELDS).issubset(rows.fieldnames or ())
            or not valid_inn(first.get("inn", ""))
            or not first.get("name")
        ):
            raise ValueError(f"Invalid active registry at {snapshot}")
    return release


def ensure(root, *, check=False, refresh=False):
    """Recover missing data using the standard resumable importer; never use demo rows."""
    release = installed(root)
    if not check and (refresh or release is None):
        registry_update.refresh(root)
        release = installed(root)
    if release is None:
        raise RuntimeError("No completed FNS registry in " + str(root))
    print(f"FNS: {release.changed}, valid through {release.valid_until}, "
          f"CSV {registry_update.snapshot(root, release)}", flush=True)
    return release


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=registry_update.ROOT)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="Check the installed snapshot offline")
    modes.add_argument("--refresh", action="store_true", help="Check current FNS release and install updates")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ensure(args.root, check=args.check, refresh=args.refresh)


if __name__ == "__main__":
    main()
