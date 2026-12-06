"""Upload one smoke-test file over SSH, then verify its running instance through a tunnel."""

import argparse
import hashlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "engine/cloud_smoke.py"
FIELDS = {"YC_VM_HOST", "YC_SSH_PORT", "YC_SSH_USER", "YC_SSH_KEY_PATH"}

# SSH transports only the file supplied on stdin. The remote user needs no sudo.
# An ephemeral remote port avoids taking over an existing service.
INSTALL = """
set -eu
command -v python3 >/dev/null
umask 077
d=$(mktemp -d "$HOME/psb-smoke.XXXXXXXX")
cd "$d"
cat > cloud_smoke.py
nohup python3 -u cloud_smoke.py serve --port 0 --ttl 300 < /dev/null > ready.json 2> server.log &
pid=$!
i=0
while [ ! -s ready.json ]; do
  kill -0 "$pid" 2>/dev/null || { cat server.log >&2; exit 1; }
  i=$((i+1)); [ "$i" -lt 50 ] || exit 1
  sleep 0.1
done
printf '%s\n' "$d"
cat ready.json
"""


def settings():
    env = ROOT / ".env"
    cfg = {}
    if env.exists():
        for line in env.read_text(encoding="utf-8-sig").splitlines():
            name, sep, value = line.partition("=")
            if sep and name.strip() in FIELDS:
                cfg[name.strip()] = value.strip().strip("'\"")
    cfg.update({k: os.environ[k] for k in FIELDS if k in os.environ})
    return cfg


def deploy(user):
    cfg = settings()
    user = user or cfg.get("YC_SSH_USER", "")
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", user):
        raise ValueError("Supply the VM account via --user or YC_SSH_USER.")
    host = str(ipaddress.IPv4Address(cfg["YC_VM_HOST"]))
    port = int(cfg.get("YC_SSH_PORT", 22))
    if not 1 <= port <= 65535:
        raise ValueError("Invalid SSH port")
    key = Path(cfg["YC_SSH_KEY_PATH"]).expanduser().resolve(strict=True)
    ssh = [
        "ssh",
        "-F",
        os.devnull,
        "-T",
        "-p",
        str(port),
        "-i",
        str(key),
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=20",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "ForwardAgent=no",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        f'UserKnownHostsFile="{(key.parent / "known_hosts").as_posix()}"',
    ]
    target = user + "@" + host
    print(f"Uploading {SOURCE.name} to {target}:{port} via SSH", flush=True)
    # Keep bytes unchanged so the client can check the deployed build fingerprint.
    code = SOURCE.read_bytes()
    response = subprocess.run(
        [*ssh, target, INSTALL],
        input=code,
        stdout=subprocess.PIPE,
        check=True,
        timeout=45,
    )
    directory, line = response.stdout.decode("utf-8").strip().splitlines()
    ready = json.loads(line)
    if (
        ready["build"] != hashlib.sha256(code).hexdigest()
        or not re.fullmatch(r"[0-9a-f]{32}", ready["instance"])
        or not isinstance(ready["port"], int)
        or not 1 <= ready["port"] <= 65535
    ):
        raise ValueError("Unexpected remote startup response")
    print("Remote directory:", directory, flush=True)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        local = sock.getsockname()[1]
    with subprocess.Popen(
        [
            *ssh,
            "-N",
            "-o",
            "ExitOnForwardFailure=yes",
            "-L",
            f"127.0.0.1:{local}:127.0.0.1:{ready['port']}",
            target,
        ],
        stdin=subprocess.DEVNULL,
    ) as tunnel:
        try:
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                if tunnel.poll() is not None:
                    raise RuntimeError("SSH tunnel exited")
                try:
                    with socket.create_connection(("127.0.0.1", local), timeout=0.25):
                        break
                except OSError:
                    time.sleep(0.15)
            else:
                raise TimeoutError("SSH tunnel did not start")
            subprocess.run(
                [
                    sys.executable,
                    str(SOURCE),
                    "client",
                    "--port",
                    str(local),
                    "--instance",
                    ready["instance"],
                ],
                check=True,
                timeout=25,
            )
        finally:
            tunnel.terminate()
    print(
        "Verified remote HTTP round trips. The loopback server expires after 5 minutes."
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--user", help="Login shown in the VM's SSH connection command")
    try:
        deploy(cli.parse_args().user)
    except subprocess.CalledProcessError as exc:
        sys.exit(f"Deployment or check failed: {exc.cmd[0]} returned {exc.returncode}")
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        subprocess.TimeoutExpired,
    ) as exc:
        sys.exit(f"Deployment or check failed: {exc}")
