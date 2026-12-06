import json
import threading
import unittest
from contextlib import contextmanager
from http.client import HTTPConnection
from unittest.mock import patch

from engine import cloud_smoke as smoke


@contextmanager
def running_server():
    with smoke.Server(0) as server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}
        )
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(2)


class CloudSmokeTests(unittest.TestCase):
    def test_round_trip_checks_the_running_instance(self):
        with running_server() as server:
            for value in ("0" * 32, "1" * 32):
                self.assertEqual(
                    smoke.probe(server.server_port, value, server.instance_id),
                    server.instance_id,
                )
            with self.assertRaises(ValueError):
                smoke.probe(server.server_port, "2" * 32, "wrong_instance")
            with (
                patch.object(smoke, "build_id", return_value="different_build"),
                self.assertRaises(ValueError),
            ):
                smoke.probe(server.server_port, "3" * 32)

    def test_wrong_routes_and_challenges(self):
        with running_server() as server:
            for route, status in [
                ("/", 404),
                ("/ping", 400),
                ("/ping?nonce=<bad>", 400),
                ("/ping?nonce=" + "0" * 32 + "&nonce=" + "1" * 32, 400),
            ]:
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
                try:
                    conn.request("GET", route)
                    self.assertEqual(conn.getresponse().status, status)
                finally:
                    conn.close()

    def test_replayed_nonce_does_not_pass_client_check(self):
        with running_server() as server:
            cached = json.dumps(
                {
                    "service": smoke.SERVICE,
                    "instance": server.instance_id,
                    "build": smoke.build_id(),
                    "nonce": "0" * 32,
                }
            )
            with (
                patch.object(smoke.json, "dumps", return_value=cached),
                self.assertRaises(ValueError),
            ):
                smoke.probe(server.server_port, "1" * 32)
