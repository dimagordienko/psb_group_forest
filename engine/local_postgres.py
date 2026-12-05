"""Start the portable Windows PostgreSQL installation supplied for local runs."""

import os
import secrets
import subprocess
import tempfile
import time

from .database import LOCAL_DATABASE_URL, DatabaseConfigurationError, external_database_url

ADDRESS = "127.0.0.1"
PORT = "55439"
USER = "collector"
INSTALLATION = LOCAL_DATABASE_URL.parent / "postgresql"
BIN = INSTALLATION / "pgsql" / "bin"


def windows_path(path):
    from ctypes import WinDLL, create_unicode_buffer

    value = str(path)
    if value.isascii():
        return value
    # PostgreSQL on Windows can pass the executable directory to SQL via the ANSI code page.
    short = create_unicode_buffer(32768)
    length = WinDLL("kernel32").GetShortPathNameW(value, short, len(short))
    return short.value if 0 < length < len(short) else value


def command(program, *args):
    return [windows_path(BIN / f"{program}.exe"), *args]


def run(program, *args):
    return subprocess.run(
        command(program, *args),
        cwd=windows_path(INSTALLATION),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )


def initialize():
    if LOCAL_DATABASE_URL.exists():
        return
    if (INSTALLATION / "data" / "PG_VERSION").exists():
        raise DatabaseConfigurationError(
            "Найдена локальная база без runtime/database.url. Восстановите адрес подключения."
        )
    password = secrets.token_urlsafe(32)
    with tempfile.NamedTemporaryFile(dir=INSTALLATION, mode="w", delete=False) as file:
        file.write(password + "\n")
    path = INSTALLATION / os.path.basename(file.name)
    try:
        result = run(
            "initdb", "-D", "data", "-U", USER, "--encoding=UTF8",
            "--locale=C", "--locale-provider=builtin", "--builtin-locale=C.UTF-8",
            "--auth=scram-sha-256", "--pwfile", path.name,
        )
        if result.returncode:
            details = result.stdout.decode(errors="replace").strip()
            raise DatabaseConfigurationError(f"Ошибка подготовки PostgreSQL. {details}")
        pending = LOCAL_DATABASE_URL.with_suffix(".tmp")
        pending.write_text(f"postgresql://{USER}:{password}@{ADDRESS}:{PORT}/postgres\n", encoding="ascii")
        pending.replace(LOCAL_DATABASE_URL)
    finally:
        path.unlink(missing_ok=True)


def ready():
    if run("pg_ctl", "status", "-D", "data").returncode:
        return False
    return run("pg_isready", "-h", ADDRESS, "-p", PORT, "-U", USER, "-d", "postgres").returncode == 0


def prepare_local_database():
    if os.name != "nt" or external_database_url():
        return
    if not (BIN / "postgres.exe").is_file():
        return

    import msvcrt

    with (INSTALLATION / "start.lock").open("a+b") as lock:
        msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        initialize()
        if ready():
            return
        log = INSTALLATION / "server.log"
        with log.open("ab") as output:
            server = subprocess.Popen(
                command("postgres", "-D", "data", "-h", ADDRESS, "-p", PORT),
                cwd=windows_path(INSTALLATION),
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
            )
        deadline = time.monotonic() + 15
        while server.poll() is None and time.monotonic() < deadline:
            if ready():
                return
            time.sleep(0.2)
        raise DatabaseConfigurationError(f"Локальный PostgreSQL не запустился. Журнал {log}")
