import io
import ssl
import unittest

from common import Wake
from sender.service import Sender


class Wire:
    def __init__(self, response=b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"):
        self.sent = bytearray()
        self.response = response
        self.closed = False

    def sendall(self, raw):
        self.sent.extend(raw)

    def makefile(self, *args, **kwargs):
        return io.BytesIO(self.response)

    def close(self):
        self.closed = True

    def settimeout(self, value):
        return


class Context:
    check_hostname = True
    verify_mode = ssl.CERT_REQUIRED

    def __init__(self):
        self.host = None

    def wrap_socket(self, wire, server_hostname):
        self.host = server_hostname
        return wire


class Tunnel:
    def __init__(self, wire):
        self.wire = wire
        self.hosts = []

    def open(self, host):
        self.hosts.append(host)
        return self.wire


class SenderTests(unittest.TestCase):
    def test_bearer_fixed_body_uses_only_verified_tunnel_and_sni(self):
        wire = Wire()
        context = Context()
        tunnel = Tunnel(wire)
        sender = Sender("bot-a", {"url": "https://wake.example.invalid/routine", "style": "bearer", "key": "placeholder-outbound-test-only"}, tunnel=tunnel, context_factory=lambda: context, clock=lambda: 1800000000)
        wake = Wake("bot-a", "a" * 32, "2027-01-15T08:00:00Z")
        self.assertEqual(sender.attempt(wake), "ok")
        headers, body = bytes(wire.sent).split(b"\r\n\r\n", 1)
        self.assertEqual(body, b'{"event":"quarterdeck.mail","bot":"bot-a","at":"2027-01-15T08:00:00Z"}')
        self.assertIn(b"Authorization: Bearer placeholder-outbound-test-only\r\n", headers + b"\r\n")
        self.assertNotIn(b"placeholder-outbound-test-only", body)
        self.assertEqual(tunnel.hosts, ["wake.example.invalid"])
        self.assertEqual(context.host, "wake.example.invalid")
        self.assertTrue(wire.closed)


if __name__ == "__main__":
    unittest.main()
