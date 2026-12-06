"""Loopback HTTP server and client for testing the same build through an SSH tunnel."""

import argparse
import hashlib
import json
import re
import secrets
import sys
import time
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

SERVICE = "psb-cloud-smoke-v1"
LOOPBACK = "127.0.0.1"


def build_id():
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        # A fresh challenge distinguishes a real response from a static health page.
        route = urlsplit(self.path)
        nonce = re.fullmatch(r"nonce=([0-9a-f]{32})", route.query)
        if route.path != "/ping":
            self.send_error(404)
            return
        if not nonce:
            self.send_error(400)
            return
        data = json.dumps(
            {
                "service": SERVICE,
                "instance": self.server.instance_id,
                "build": self.server.build,
                "nonce": nonce[1],
            }
        ).encode("ascii")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Server(HTTPServer):
    def __init__(self, port):
        super().__init__((LOOPBACK, port), Handler)
        self.instance_id = secrets.token_hex(16)
        self.build = build_id()

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(4)
        return sock, address


def probe(port, nonce, instance=None, timeout=5):
    """Verify the response, its build fingerprint, and optionally the server instance."""
    conn = HTTPConnection(LOOPBACK, port, timeout=timeout)
    try:
        conn.request("GET", "/ping?nonce=" + nonce)
        res = conn.getresponse()
        if res.status != 200 or res.headers.get_content_type() != "application/json":
            raise ValueError(f"Unexpected HTTP response: {res.status}")
        data = json.loads(res.read(2049))
    finally:
        conn.close()
    if not isinstance(data, dict) or (
        data.get("service") != SERVICE
        or data.get("build") != build_id()
        or data.get("nonce") != nonce
        or not re.fullmatch(r"[0-9a-f]{32}", str(data.get("instance", "")))
        or (instance is not None and data["instance"] != instance)
    ):
        raise ValueError("Challenge, build or instance mismatch")
    return data["instance"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    serve = subs.add_parser("serve")
    serve.add_argument("--port", type=int, default=18761)
    serve.add_argument(
        "--ttl", type=int, default=300, help="Server lifetime in seconds"
    )
    client = subs.add_parser("client")
    client.add_argument("--port", type=int, default=18761)
    client.add_argument("--count", type=int, default=3)
    client.add_argument(
        "--instance", help="Instance from the trusted SSH startup output"
    )
    args = parser.parse_args(argv)
    if not (0 <= args.port <= 65535) or (args.action == "client" and not args.port):
        parser.error("Invalid port")
    if args.action == "serve":
        if not 1 <= args.ttl <= 3600:
            parser.error("--ttl must be between 1 and 3600 seconds")
        with Server(args.port) as httpd:
            print(
                json.dumps(
                    {
                        "port": httpd.server_port,
                        "instance": httpd.instance_id,
                        "build": httpd.build,
                    }
                ),
                flush=True,
            )
            deadline = time.monotonic() + args.ttl
            httpd.timeout = 0.25
            while time.monotonic() < deadline:
                httpd.handle_request()
    else:
        if not 1 <= args.count <= 30:
            parser.error("--count must be between 1 and 30")
        instance = args.instance
        for i in range(args.count):
            start = time.monotonic()
            instance = probe(args.port, secrets.token_hex(16), instance)
            print(
                f"{i + 1}/{args.count} OK {1000 * (time.monotonic() - start):.1f} ms  {instance}",
                flush=True,
            )
            if i + 1 < args.count:
                time.sleep(1)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, HTTPException) as exc:
        sys.exit(f"Smoke check failed: {exc}")
