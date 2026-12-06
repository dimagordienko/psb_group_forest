"""Replay a bounded, ordered sample of the official FNS debt disclosure."""

import argparse
import hashlib
import json
import re
import struct
import zlib
from datetime import date, datetime, time, timezone
from decimal import Decimal
from pathlib import Path
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

from .mapper import valid_inn

BASE = "https://file.nalog.ru/opendata/7707329152-debtam/"
PASSPORT = "https://www.nalog.gov.ru/opendata/7707329152-debtam/"
MAX_MEMBER = 8 * 1024 * 1024
HEADER = struct.Struct("<4s5H3I2H")
ROOT = Path(__file__).resolve().parents[1]


def release_url(release):
    return BASE + f"data-{release:%Y%m%d}-structure-20181201.zip"


def fetch_first(url):
    if not re.fullmatch(re.escape(BASE) + r"data-\d{8}-structure-20181201\.zip", url):
        raise ValueError("Разрешён только официальный релиз набора debtam")

    def part(start, end):
        req = Request(
            url,
            headers={
                "Range": f"bytes={start}-{end}",
                "User-Agent": "PSB-MSP-archive/1",
            },
        )
        with urlopen(req, timeout=40) as resp:
            if (
                resp.geturl() != url
                or resp.status != 206
                or not re.fullmatch(
                    rf"bytes {start}-{end}/[0-9]+",
                    resp.headers.get("Content-Range", ""),
                )
            ):
                raise ValueError("Ожидался диапазон байт официального архива ФНС")
            data = resp.read(end - start + 1)
            if len(data) != end - start + 1:
                raise ValueError("Неполный ответ ФНС")
            return data

    header = part(0, HEADER.size - 1)
    sig, _, flags, method, _, _, crc, packed, size, name_len, extra_len = HEADER.unpack(
        header
    )
    if (
        sig != b"PK\x03\x04"
        or flags & 9
        or method != 8
        or not 0 < packed <= MAX_MEMBER
        or not 0 < size <= MAX_MEMBER
    ):
        raise ValueError("Неподдерживаемая первая запись ZIP")
    length = name_len + extra_len + packed
    data = b"".join(
        part(HEADER.size + pos, HEADER.size + min(pos + 32768, length) - 1)
        for pos in range(0, length, 32768)
    )
    name = data[:name_len].decode("ascii")
    if not re.fullmatch(r"VO_OTKRDAN_6_[\w-]+\.xml", name, re.ASCII):
        raise ValueError("Неизвестный тип XML")
    stream = zlib.decompressobj(-15)
    xml = stream.decompress(data[name_len + extra_len :], size + 1)
    if (
        not stream.eof
        or stream.unused_data
        or len(xml) != size
        or zlib.crc32(xml) != crc
    ):
        raise ValueError("Ошибка размера или CRC записи ФНС")
    return name, xml


def publications(xml, member, release, limit):
    root = ET.fromstring(xml)
    if (
        root.tag != "Файл"
        or root.get("ТипИнф") != "ОТКРДАННЫЕ6"
        or root.get("ИдФайл", "") + ".xml" != member
    ):
        raise ValueError(
            "Содержимое XML не соответствует открытым данным ФНС о задолженности"
        )
    docs = root.findall("Документ")
    if len(docs) != int(root.attrib["КолДок"]):
        raise ValueError("Число документов не совпадает с заголовком")
    selected, skipped, seen = [], [], set()
    for doc in docs[:limit]:
        ident = doc.attrib["ИдДок"]
        org = doc.find("СведНП")
        inn, name = org.attrib["ИННЮЛ"], org.attrib["НаимОрг"]
        published, as_of = (
            date.fromisoformat("-".join(reversed(doc.attrib[k].split("."))))
            for k in ("ДатаДок", "ДатаСост")
        )
        if (
            not valid_inn(inn)
            or not name.strip()
            or not re.fullmatch(r"[a-zA-Z0-9_-]+", ident)
            or ident in seen
            or published != release
            or as_of > published
        ):
            raise ValueError("Некорректные реквизиты документа ФНС")
        seen.add(ident)
        amounts = [Decimal(0)] * 3
        lines = doc.findall("СведНедоим")
        if not lines:
            raise ValueError("Нет сумм документа")
        for line in lines:
            parts = [
                Decimal(line.attrib[k])
                for k in ("СумНедНалог", "СумПени", "СумШтраф", "ОбщСумНедоим")
            ]
            if (
                any(not x.is_finite() or x < 0 for x in parts)
                or sum(parts[:3]) != parts[3]
            ):
                raise ValueError("Некорректные суммы ФНС")
            amounts = [a + b for a, b in zip(amounts, parts[:3])]
        if sum(amounts) == 0:
            skipped.append(ident)
            continue
        # A readable rendering of XML fields, never a quote attributed to a journalist.
        statement = (
            f"По данным ФНС на {as_of:%d.%m.%Y} «{name}» (ИНН {inn}) имеет задолженность перед ФНС "
            f"в сумме {sum(amounts):.2f} ₽ (основной долг {amounts[0]:.2f}, пени {amounts[1]:.2f}, штрафы {amounts[2]:.2f})."
        )
        selected.append(
            {
                "source": "archive-fns-debt",
                "url": release_url(release) + "#" + ident,
                "title": f"Сведения ФНС · {name} · {as_of:%d.%m.%Y}",
                "body": statement,
                "published": published.isoformat() + "T00:00:00+03:00",
                "case_ref": f"fns:debt:{as_of.isoformat()}:{inn}",
            }
        )
    return selected, skipped


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def registry_for(folder, release, root):
    from . import registry_update

    path = folder / "registry-release.json"
    if path.exists():
        meta = json.loads(path.read_text(encoding="utf-8"))
        if meta["evaluation_date"] != release.isoformat():
            raise ValueError("Другая дата проверки в сохранённом снимке")
        active = registry_update.Release(
            **{k: meta[k] for k in ("url", "changed", "valid_until")}
        )
    else:
        active = registry_update.read_active(root)
    if active is None or list(registry_update.archive_links([active.url])) != [
        active.url
    ]:
        raise ValueError("Требуется официальный снимок реестра МСП ФНС")
    if (
        not date.fromisoformat(active.changed)
        <= release
        <= date.fromisoformat(active.valid_until)
    ):
        raise ValueError("Дата выпуска debtam вне периода снимка реестра МСП")
    snapshot = registry_update.snapshot(root, active)
    if not snapshot.is_file():
        raise ValueError("Нет сохранённого CSV нужного выпуска реестра МСП")
    if not path.exists():
        write(
            path,
            {
                "changed": active.changed,
                "url": active.url,
                "valid_until": active.valid_until,
                "evaluation_date": release.isoformat(),
            },
        )
    return snapshot


def main(argv=None):
    import os
    from contextlib import closing

    from . import registry_update
    from .contracts import Settings
    from .scheduler import connect, cycle

    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "--release",
        required=True,
        type=date.fromisoformat,
        help="Дата публикации набора debtam на сайте ФНС",
    )
    cli.add_argument(
        "--limit",
        type=int,
        default=10,
        help="Первые N документов первого XML, от 1 до 100",
    )
    cli.add_argument(
        "--replay",
        action="store_true",
        help="Обработать и сохранить архивный результат в кабинете",
    )
    args = cli.parse_args(argv)
    if not 1 <= args.limit <= 100:
        cli.error("--limit должен быть от 1 до 100")
    url = release_url(args.release)
    member, xml = fetch_first(url)
    pubs, skipped = publications(xml, member, args.release, args.limit)
    sha = hashlib.sha256(xml).hexdigest()
    folder = ROOT / "runtime" / f"fns-debt-{args.release}-{sha[:12]}-{args.limit}"
    folder.mkdir(exist_ok=True, parents=True)
    (folder / member).write_bytes(xml)
    write(folder / "publications.json", pubs)
    write(
        folder / "provenance.json",
        {
            "passport": PASSPORT,
            "url": url,
            "member": member,
            "sha256": sha,
            "release": str(args.release),
            "limit": args.limit,
            "skipped_zero": skipped,
            "emitted": len(pubs),
            "retrieved_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    print(folder, flush=True)
    if not args.replay or not pubs:
        return 0
    # Trust is scoped to the exact documents just verified over HTTPS, never to an arbitrary input file or all news.
    cfg = Settings.model_validate(
        {"feeds": [], "trusted_sources": [], "confirmed_urls": [p["url"] for p in pubs]}
    ).model_dump()
    write(folder / "settings.json", cfg)
    registry = registry_for(folder, args.release, registry_update.ROOT)
    os.environ["LLM_URL"] = ""
    with closing(connect(folder)) as db:
        return cycle(
            db,
            folder,
            registry,
            cfg,
            pubs,
            now=datetime.combine(args.release, time(12), tzinfo=timezone.utc),
        )


if __name__ == "__main__":
    raise SystemExit(main())
