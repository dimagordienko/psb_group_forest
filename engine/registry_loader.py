"""Import local FNS XML parts and ZIPs into a mapper-compatible snapshot."""

import argparse
import csv
import hashlib
import logging
import re
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from .mapper import valid_inn

logger = logging.getLogger(__name__)

FIELDS = ("inn", "name", "active", "okved", "region", "ogrn", "aliases", "extra_okved")


def rows(stream):
    stack = []
    for action, node in ET.iterparse(stream, events=("start", "end")):
        if action == "start":
            stack.append(node)
            if len(stack) == 1 and node.tag != "Файл":
                raise ValueError("Expected FNS Файл root")
            continue
        if node.tag == "Документ":
            org = node.find("ОргВклМСП")
            ip = node.find("ИПВклМСП")
            if (org is None) == (ip is None):
                raise ValueError("Expected one legal entity or entrepreneur")
            if org is not None:
                inn, name, ogrn = (org.get(k, "") for k in ("ИННЮЛ", "НаимОрг", "ОГРН"))
                alias = org.get("НаимОргСокр", "")
            else:
                person = ip.find("ФИОИП")
                inn, ogrn = ip.get("ИННФЛ", ""), ip.get("ОГРНИП", "")
                name = (
                    "ИП "
                    + " ".join(
                        person.get(k, "") for k in ("Фамилия", "Имя", "Отчество")
                    )
                    if person is not None
                    else ""
                )
                alias = ""
            if not valid_inn(inn) or not name.strip():
                raise ValueError(f"Invalid record {node.get('ИдДок')}")
            location = node.find("СведМН")
            region = location.get("КодРегион", "") if location is not None else ""
            yield {
                "inn": inn,
                "name": name.strip(),
                "active": "1",
                "region": region,
                "ogrn": ogrn,
                "aliases": alias,
                "okved": next(
                    (x.get("КодОКВЭД", "") for x in node.iter("СвОКВЭДОсн")), ""
                ),
                "extra_okved": "|".join(
                    x.get("КодОКВЭД", "") for x in node.iter("СвОКВЭДДоп")
                ),
            }
            stack[-2].remove(node)
        stack.pop()


def save_csv(path, records):
    temp = path.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, FIELDS)
        writer.writeheader()
        writer.writerows(records)
    temp.replace(path)


def checkpoint(cache, identity, stream):
    part = cache / (hashlib.sha256(identity.encode()).hexdigest() + ".csv")
    if not part.exists():
        save_csv(part, rows(stream))
        logger.info("Saved XML checkpoint %s", part.name)
    return part


def download(url, target):
    if target.exists():
        return
    partial = target.with_suffix(".part")
    marker = target.with_suffix(".etag")
    offset = partial.stat().st_size if partial.exists() and marker.exists() else 0
    validator = marker.read_text(encoding="ascii").strip() if offset else ""
    headers = {"Accept-Encoding": "identity"}
    if validator:
        headers.update(Range=f"bytes={offset}-", **{"If-Range": validator})
    else:
        offset = 0
    try:
        with urlopen(Request(url, headers=headers), timeout=30) as response:
            etag = response.headers.get("ETag", "")
            if response.status == 206:
                match = re.fullmatch(
                    r"bytes (\d+)-(\d+)/(\d+)",
                    response.headers.get("Content-Range", ""),
                )
                if not match or not validator or etag != validator:
                    raise OSError("Unverified HTTP range response")
                start, end, total = map(int, match.groups())
                if start != offset or end != total - 1:
                    raise OSError("Unexpected HTTP range bounds")
            elif response.status == 200:
                offset = 0
                total = int(response.headers.get("Content-Length", "0"))
            else:
                raise OSError(f"Unexpected HTTP status {response.status}")
            with partial.open("ab" if offset else "wb") as file:
                if not offset:
                    marker.write_text(
                        etag if etag and not etag.startswith("W/") else "",
                        encoding="ascii",
                    )
                logger.info("Downloading ZIP from byte %d", offset)
                while chunk := response.read1(1024 * 1024):
                    file.write(chunk)
                if total and file.tell() != total:
                    raise OSError("Incomplete download")
    except OSError as exc:
        # A previous invocation may have received the entire ZIP just before stopping.
        if (
            getattr(exc, "code", None) != 416
            or exc.headers.get("Content-Range") != f"bytes */{offset}"
            or exc.headers.get("ETag") != validator
        ):
            raise
    with ZipFile(partial):
        pass
    partial.replace(target)


def publish(parts, output, *, quarantine_conflicts=False):
    if not parts:
        return
    # Partition by INN so duplicate checks require only one bucket in memory.
    with TemporaryDirectory(dir=output.parent) as directory:
        paths = [Path(directory) / str(i) for i in range(64)]
        with ExitStack() as stack:
            writers = [
                csv.DictWriter(
                    stack.enter_context(p.open("w", encoding="utf-8", newline="")),
                    FIELDS,
                )
                for p in paths
            ]
            for part in parts:
                with part.open(encoding="utf-8", newline="") as stream:
                    for row in csv.DictReader(stream):
                        writers[int(row["inn"]) % len(paths)].writerow(row)

        conflicts = set()

        def combined():
            for path in paths:
                merged = {}
                with path.open(encoding="utf-8", newline="") as stream:
                    for row in csv.DictReader(stream, fieldnames=FIELDS):
                        inn = row["inn"]
                        if merged.setdefault(inn, row) != row:
                            if not quarantine_conflicts:
                                raise ValueError(
                                    f"Conflicting rows for {inn}. Use a single snapshot."
                                )
                            conflicts.add(inn)
                yield from (row for inn, row in merged.items() if inn not in conflicts)

        save_csv(output, combined())
        if quarantine_conflicts:
            report = output.with_name("conflicting-inn.txt")
            temporary = report.with_suffix(".tmp")
            temporary.write_text(
                "".join(f"{inn}\n" for inn in sorted(conflicts)), encoding="ascii"
            )
            temporary.replace(report)
            logger.warning(
                "Excluded %s conflicting INNs from the official snapshot",
                len(conflicts),
            )


def run(inputs, output, cache, *, quarantine_conflicts=False):
    cache.mkdir(parents=True, exist_ok=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    parts, failures = [], 0
    for source in inputs:
        try:
            if source.startswith("https://"):
                target = cache / (hashlib.sha256(source.encode()).hexdigest() + ".zip")
                if not target.exists():
                    download(source, target)
            else:
                target = Path(source)
            if target.suffix.lower() == ".zip":
                with ZipFile(target) as archive:
                    members = [
                        m
                        for m in archive.infolist()
                        if m.filename.lower().endswith(".xml")
                    ]
                    if not members:
                        raise ValueError("ZIP contains no XML")
                    for member in members:
                        try:
                            with archive.open(member) as stream:
                                parts.append(
                                    checkpoint(
                                        cache,
                                        f"{target.resolve()}:{member.filename}:{member.CRC}:{member.file_size}",
                                        stream,
                                    )
                                )
                        except (
                            OSError,
                            ValueError,
                            ET.ParseError,
                            RuntimeError,
                            BadZipFile,
                            EOFError,
                        ) as exc:
                            logger.error("%s: %s", member.filename, exc)
                            failures += 1
            else:
                with target.open("rb") as stream:
                    stat = target.stat()
                    parts.append(
                        checkpoint(
                            cache,
                            f"{target.resolve()}:{stat.st_size}:{stat.st_mtime_ns}",
                            stream,
                        )
                    )
        except (
            OSError,
            ValueError,
            ET.ParseError,
            RuntimeError,
            EOFError,
            BadZipFile,
        ) as exc:
            logger.error("%s: %s", source, exc)
            failures += 1
    if parts:
        publish(parts, output, quarantine_conflicts=quarantine_conflicts)
    return int(bool(failures))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("sources", nargs="+")
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--cache", type=Path, default=Path("runtime/registry-cache"))
    args = cli.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    return run(args.sources, args.out, args.cache)


if __name__ == "__main__":
    raise SystemExit(main())
