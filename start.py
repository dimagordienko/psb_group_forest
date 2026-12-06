"""One-command local launch. Requires Python 3.11+ and Docker Compose."""

import argparse
import hashlib
import json
import os
import secrets
import subprocess
import time
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent


def initialize_env(root):
    """Never rotate an existing database password, including on a second launch."""
    dest = root / ".env"
    if dest.exists():
        return False
    template = (root / ".env.example").read_text(encoding="utf-8")
    content = template.replace(
        "POSTGRES_PASSWORD=\n", "POSTGRES_PASSWORD=" + secrets.token_hex(24) + "\n", 1
    )
    if os.name == "posix":
        content += f"\nAPP_UID={os.getuid()}\nAPP_GID={os.getgid()}\n"
    with open(
        dest,
        "x",
        encoding="utf-8",
        newline="\n",
        opener=lambda path, flags: os.open(path, flags, 0o600),
    ) as f:
        f.write(content)
    return True


def registry_ready(root):
    """A header-only fallback does not allow production identification."""
    pointer = root / "runtime/docker/registry/active.json"
    if pointer.exists():
        meta = json.loads(pointer.read_bytes())
        key = hashlib.sha256(f"{meta['url']}\n{meta['changed']}".encode()).hexdigest()[
            :20
        ]
        path = pointer.parent / key / "registry.csv"
        if path.is_file():
            receipt = root / "team-registry.json"
            if receipt.exists():
                expected = json.loads(receipt.read_bytes())
                if expected["key"] == key:
                    with path.open("rb") as f:
                        if (
                            hashlib.file_digest(f, "sha256").hexdigest()
                            != expected["sha256"]
                        ):
                            raise ValueError(
                                "Повреждён реестр из комплекта. Распакуйте его повторно в новую папку."
                            )
            print(
                "Срез ФНС",
                meta["changed"],
                "актуальность по паспорту до",
                meta["valid_until"],
            )
        else:
            return False
    else:
        path = root / "data/registry.csv"
    with path.open(encoding="utf-8-sig") as f:
        return bool(f.readline() and f.readline())


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "--full",
        action="store_true",
        help="При отсутствии реестра скачать и импортировать его из ФНС",
    )
    args = cli.parse_args()
    os.chdir(ROOT)
    (ROOT / "runtime/docker").mkdir(parents=True, exist_ok=True)
    if initialize_env(ROOT):
        print("Создан локальный .env со случайным паролем PostgreSQL.")

    def compose(*args, capture=False):
        return subprocess.run(
            ["docker", "compose", *args],
            check=True,
            stdout=subprocess.PIPE if capture else None,
            text=True,
        ).stdout

    compose("config", "-q")
    ready = registry_ready(ROOT)
    # Build the shared application image before its consumers attempt a registry pull.
    compose("build", "migrations", "contacts")
    compose("up", "-d", "--no-build", "--wait")
    port = compose("port", "monitor", "8080", capture=True).strip().rsplit(":", 1)[1]
    if not port.isdigit() or int(port) == 0:
        raise RuntimeError("Docker не опубликовал порт панели. Проверьте сеть monitor.")
    base = "http://127.0.0.1:" + port
    # A running container may still be binding its HTTP socket.
    for i in range(30):
        try:
            with urlopen(
                base + "/api/client/triggers?dataset=archive", timeout=5
            ) as response:
                rows = json.load(response)
            break
        except OSError:
            if i == 29:
                raise
            time.sleep(1)
    print(f"Архивных продуктовых строк по текущим правилам: {len(rows)}")
    print(
        base + "/client?dataset=archive#events",
        base + "/client/prospects",
        base + "/admin?view=stats",
        sep="\n",
        flush=True,
    )
    if args.full and not ready:
        print("Панели уже доступны. Начинаю загрузку полного реестра ФНС.", flush=True)
        compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "app",
            "python",
            "-m",
            "engine.registry_update",
        )
        ready = registry_ready(ROOT)
        if not ready:
            raise RuntimeError("Проверьте runtime/docker/registry/active.json")
    if not ready:
        print(
            "Нет рабочего реестра. Для сопоставления новых компаний запустите python start.py --full."
        )
    print(
        "Проверьте настройки провайдера LLM в .env для разбора новых текстов. Архив и учебное демо работают без ключей."
    )


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        ValueError,
        KeyError,
        RuntimeError,
        subprocess.CalledProcessError,
    ) as exc:
        raise SystemExit(
            f"Запуск не завершён. {exc}\nПроверьте Docker, .env и docker compose logs migrations monitor"
        ) from None
