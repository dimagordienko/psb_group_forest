"""Build a Linux-ready tarball from the working tree, without .env or a DB dump."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import tarfile
from tempfile import NamedTemporaryFile

from tools.package_team import DATA, ROOT, sources


def files(with_registry):
    yield from sources()
    for name in ("tools/vps-up.sh", "compose.vps.yaml", "data/preview-registry.csv"):
        path = ROOT / name
        if path.is_file():
            yield path
    if with_registry:
        pointer = DATA / "registry/active.json"
        release = json.loads(pointer.read_bytes())
        key = hashlib.sha256(f"{release['url']}\n{release['changed']}".encode()).hexdigest()[:20]
        yield pointer.parent / key / "registry.csv"
        yield pointer


def package(out, with_registry):
    out.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=out.parent, delete=False) as staged:
        tmp = Path(staged.name)
    try:
        with tarfile.open(tmp, "w:gz", compresslevel=2) as archive:
            for path in dict.fromkeys(files(with_registry)):
                info = archive.gettarinfo(str(path), str(path.relative_to(ROOT).as_posix()))
                if not info.isfile():
                    raise ValueError(f"Expected regular file: {path}")
                info.mode = 0o644
                if path.name == "vps-up.sh":
                    body = path.read_bytes().replace(b"\r\n", b"\n")
                    info.size = len(body)
                    archive.addfile(info, io.BytesIO(body))
                else:
                    with path.open("rb") as stream:
                        archive.addfile(info, stream)
        os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--with-registry", action="store_true")
    cli.add_argument("--out", type=Path, default=ROOT / "runtime/psb-vps.tar.gz")
    args = cli.parse_args()
    package(args.out, args.with_registry)
    print(args.out, args.out.stat().st_size)
