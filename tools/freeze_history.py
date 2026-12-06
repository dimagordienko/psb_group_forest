"""Maintainer tool. Freeze only the reviewed demo exports, never the runtime tree."""

import argparse
import hashlib
import json
import re
from pathlib import Path
from urllib.request import urlopen
from zipfile import ZIP_DEFLATED, ZipFile

# Freeze specific historical runs. Review this list and inspect the payload before
# sharing a newer release. A wildcard over runtime would include secrets and logs.
EXPORTS = [
    "rbc-history-reviewed-20261205-f329bfb7",
    "eis-month-2026-11-06_2026-12-05-5c496f7a52",
    "eis-week-2026-11-29_2026-12-05-001da1cf2c",
    "eis-week-2026-11-29_2026-12-05-32436ffd47",
    "fns-debt-2026-11-25-d5bc647e9752-10",
    "tender-public-replay",
]


def encode(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()


def freeze(root, out, base, release):
    """Archive the evidence shown in both panels, including recorded per-run timings."""
    files = {"demand-history.json": (root / "demand-history.json").read_bytes()}
    early = json.loads((root / "early.json").read_bytes())
    day = early["at"][:10]
    files["early-archive.json"] = encode(early)
    regional = dict(early["regional"], as_of=day)
    files[f"demand-history/{day}-observed/report.json"] = encode(
        {"at": early["at"], "regional": regional}
    )
    for name in EXPORTS:
        folder = root / name
        for filename in ("stream.csv", "coverage.json", "sources-after.json"):
            path = folder / filename
            if path.exists():
                files[name + "/" + filename] = path.read_bytes()
        for path in sorted((folder / "monitor").glob("*.json")):
            data = json.loads(path.read_bytes())
            if not data.get("end") or not data.get("news"):
                continue
            files[name + "/monitor/" + path.name] = encode(data)
            if name != "tender-public-replay":
                with urlopen(base + "/timing/" + path.name, timeout=45) as response:
                    timings = json.load(response)
                if {r["news_id"] for r in timings} != {n["id"] for n in data["news"]}:
                    raise ValueError("Timing mismatch: " + name)
                files[name + "/timing/" + path.name] = encode(timings)
    for name, raw in files.items():
        if re.search(
            rb"(?i)bearer\s+[\w.-]{12}|(?:password|api[_-]?key|access_token|secret|authorization)[\\\x22\s:=]+[^\s,\x22]{5}|postgres(?:ql)?://|-----BEGIN .*PRIVATE KEY|[\w.+-]+@[\w.-]+\.[a-z]{2,}",
            raw,
        ):
            raise ValueError("Review sensitive data before export: " + name)
    out.mkdir(parents=True, exist_ok=True)
    with ZipFile(
        out / "history.zip", "w", compression=ZIP_DEFLATED, compresslevel=9
    ) as z:
        for name, raw in sorted(files.items()):
            z.writestr(name, raw)
    meta = {
        "version": 1,
        "release": release,
        "observed_at": early["at"],
        "files": {k: hashlib.sha256(v).hexdigest() for k, v in sorted(files.items())},
    }
    (out / "manifest.json").write_text(
        json.dumps(meta, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--release", required=True)
    p.add_argument("--root", type=Path, default=Path("runtime/docker"))
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--base", default="http://localhost:8080")
    args = p.parse_args()
    freeze(args.root, args.out, args.base, args.release)
