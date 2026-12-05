"""Check the FNS catalogue and activate complete registry snapshots."""

import argparse
import hashlib
import json
import logging
import re
import shutil
import ssl
import subprocess
from dataclasses import asdict, dataclass
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import urlopen

from . import registry_loader

CATALOG = "https://www.nalog.gov.ru/opendata/7707329152-rsmp/"
ROOT = Path(__file__).resolve().parents[1] / "runtime" / "registry"
logger = logging.getLogger(__name__)


class TableRows(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.text = []
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.text, self.links = [], []
        elif tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)

    def handle_data(self, data):
        self.text.append(data)

    def handle_endtag(self, tag):
        if tag == "tr":
            self.rows.append((" ".join(" ".join(self.text).split()), self.links))


@dataclass(frozen=True)
class Release:
    url: str
    changed: str
    valid_until: str

    @property
    def key(self):
        return hashlib.sha256(f"{self.url}\n{self.changed}".encode()).hexdigest()[:20]


def archive_links(links):
    for link in links:
        url = urljoin(CATALOG, link)
        parsed = urlsplit(url)
        if (
            parsed.scheme == "https"
            and parsed.netloc == "file.nalog.ru"
            and parsed.path.startswith("/opendata/7707329152-rsmp/")
            and parsed.path.endswith(".zip")
        ):
            yield url


def parse_catalog(html):
    parser = TableRows()
    parser.feed(html)
    archive, changed, valid_until = [], None, None
    history = ()
    for label, links in parser.rows:
        label = label.casefold()
        if "гиперссылка (url) на набор" in label:
            archive = list(archive_links(links))
        elif "предыдущие релизы набора" in label:
            history = tuple(archive_links(links))
        elif (
            "дата последнего внесения изменений" in label
            or "дата актуальности" in label
        ):
            match = re.search(r"\b\d{2}\.\d{2}\.\d{4}\b", label)
            if match:
                day, month, year = map(int, match[0].split("."))
                value = date(year, month, day).isoformat()
                if "дата актуальности" in label:
                    valid_until = value
                else:
                    changed = value
    if len(archive) != 1 or not changed or not valid_until:
        raise ValueError("Current URL or dates missing from FNS catalogue")
    return Release(archive[0], changed, valid_until), history


def fetch_catalog():
    try:
        with urlopen(CATALOG, timeout=30) as response:
            payload = response.read(4_000_001)
            encoding = response.headers.get_content_charset() or "utf-8-sig"
    except URLError as exc:
        curl = shutil.which("curl")
        if not isinstance(exc.reason, ssl.SSLCertVerificationError) or not curl:
            raise
        # Windows curl can use the platform TLS backend and trust store.
        payload = subprocess.check_output(
            [
                curl,
                "--fail",
                "--silent",
                "--show-error",
                "--max-time",
                "30",
                "--max-filesize",
                "4000000",
                CATALOG,
            ],
            timeout=35,
        )
        encoding = "utf-8-sig"
    if len(payload) > 4_000_000:
        raise ValueError("FNS catalogue larger than 4 MB")
    return parse_catalog(payload.decode(encoding))


def read_active(root):
    path = root / "active.json"
    if not path.exists():
        return None
    return Release(**json.loads(path.read_text(encoding="utf-8")))


def snapshot(root, release):
    return root / release.key / "registry.csv"


def active_registry(root, fallback):
    try:
        active = read_active(root)
        if active and snapshot(root, active).is_file():
            return snapshot(root, active)
    except (OSError, ValueError, TypeError):
        logger.exception("Could not read the active FNS registry")
    return fallback


def refresh(root):
    release, history = fetch_catalog()
    logger.info(
        "FNS release %s, valid through %s, %d historical links",
        release.changed,
        release.valid_until,
        len(history),
    )
    active = read_active(root)
    if active and release.changed < active.changed:
        logger.warning(
            "Ignoring older FNS release %s; active release is %s",
            release.changed,
            active.changed,
        )
        return
    output = snapshot(root, release)
    if active and release.key == active.key and output.is_file():
        logger.info("FNS registry is up to date")
        return
    result = registry_loader.run(
        [release.url], output, output.parent / "cache", quarantine_conflicts=True
    )
    if result or not output.is_file():
        raise RuntimeError("FNS import incomplete; active registry unchanged")
    with output.open(encoding="utf-8") as stream:
        if not stream.readline() or not stream.readline():
            raise ValueError("FNS registry is empty")
    temp = root / "active.tmp"
    temp.write_text(json.dumps(asdict(release), indent=2) + "\n", encoding="utf-8")
    temp.replace(root / "active.json")
    logger.info("Activated FNS registry %s at %s", release.changed, output)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "--check",
        action="store_true",
        help="Read the catalogue without downloading the archive",
    )
    cli.add_argument("--root", type=Path, default=ROOT)
    args = cli.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if args.check:
        release, history = fetch_catalog()
        print(
            json.dumps(
                {**asdict(release), "previous_releases": list(history)}, indent=2
            )
        )
    else:
        refresh(args.root)


if __name__ == "__main__":
    main()
