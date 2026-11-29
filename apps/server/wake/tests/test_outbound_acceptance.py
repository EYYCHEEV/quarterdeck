from support import seed_ledger
import base64
import hashlib
import hmac
import io
import ipaddress
import json
import os
import socket
import ssl
import struct
from pathlib import Path
from unittest.mock import patch

from broker.dns import Resolver
from broker.ledger import Ledger
from broker.service import Broker, dial_address
from common import Refused, Wake, endpoint, global_address
from sender.service import BrokerTunnel, Sender
from support import NOW, SafeTest
from test_sender import Context, Tunnel, Wire


class OutboundAcceptance(SafeTest):
    def sender(self, wire=None, style="bearer", key="placeholder-outbound-test-only", context=None):
        self.wire = wire or Wire()
        self.tunnel = Tunnel(self.wire)
        return Sender("bot-a", {"url": "https://wake.example.invalid/routine", "style": style, "key": key}, tunnel=self.tunnel, context_factory=lambda: context or Context(), clock=self.clock)

    def wake(self):
        return Wake("bot-a", "a" * 32, "2027-01-15T08:00:00Z")

    def test_url_rejects_every_literal_and_ambiguous_authority_form(self):
        values = ("http://wake.example.invalid/x", "https://USER:placeholder@wake.example.invalid/x", "https://wake.example.invalid:80/x", "https://Wake.example.invalid/x", "https://wake.example.invalid./x", "https://wake.example.invalid:/x", "https://wake.example.invalid/x#", "https://wake.example.invalid/x#f", "https://wake.example.invalid\\@other.invalid/x", "https://wake.example.invalid\n/x", "https://127.0.0.1/x", "https://127.1/x", "https://2130706433/x", "https://0177.0.0.1/x", "https://0x7f000001/x", "https://0x7f.1/x", "https://[::1]/x", "https://[::ffff:127.0.0.1]/x", "https://[fe80::1%25eth0]/x", "https://-bad.invalid/x", "https://bad..invalid/x", "https://a_underscore.invalid/x", "https://%77ake.invalid/x")
        for value in values:
            with self.subTest(value=value):
                with self.assertRaises(Refused):
                    endpoint(value)

    def test_endpoint_revalidated_before_each_attempt(self):
        sender = self.sender()
        sender.url = "http://wake.example.invalid/changed"
        self.assertEqual(sender.attempt(self.wake()), "refused-url")
        self.assertEqual(self.tunnel.hosts, [])

    def test_every_non_global_answer_family_is_refused(self):
        values = ("0.0.0.0", "127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.0.1", "169.254.169.254", "100.64.0.1", "224.0.0.1", "255.255.255.255", "192.0.2.1", "::", "::1", "fe80::1", "fc00::1", "ff02::1", "2001:db8::1", "::ffff:8.8.8.8", "2002:0808:0808::1", "64:ff9b::808:808", "2001::1", "2001:4860:4860::8888%zone")
        for value in values:
            with self.subTest(value=value):
                with self.assertRaises(Refused):
                    global_address(value)
        self.assertEqual(str(global_address("8.8.8.8")), "8.8.8.8")
        self.assertEqual(str(global_address("2001:4860:4860::8888")), "2001:4860:4860::8888")

    def test_dual_stack_one_bad_answer_rejects_whole_attempt(self):
        calls = []
        broker = Broker({"bot-a": {"host": "wake.example.invalid", "budget": "grok"}}, Ledger(seed_ledger(self.directory / "ledger"), clock=self.clock), lambda host: ["8.8.8.8", "::1"], lambda address: calls.append(address), identities={123: "bot-a"}, log=lambda line: None)
        with self.assertRaises(Refused) as error:
            broker.connect(123, "wake.example.invalid:443")
        self.assertEqual(error.exception.category, "refused-address")
        self.assertEqual(calls, [])

    def test_pinned_connect_never_uses_getaddrinfo(self):
        class Dial:
            def __init__(self, family, kind):
                self.family = family
                self.destination = None
            def settimeout(self, value):
                return
            def connect(self, destination):
                self.destination = destination
            def close(self):
                return
        with patch("broker.service.socket.socket", Dial):
            connection = dial_address(ipaddress.ip_address("8.8.8.8"))
        self.assertEqual(connection.destination, ("8.8.8.8", 443))
        self.assertEqual(connection.family, socket.AF_INET)

    def test_signed_header_bytes_stable_ids_and_body_across_retries(self):
        key_bytes = b"placeholder-signing-material-1234"
        key = "whsec_" + base64.b64encode(key_bytes).decode()
        first = self.sender(style="signed", key=key)
        self.assertEqual(first.attempt(self.wake()), "ok")
        first_headers, body = bytes(self.wire.sent).split(b"\r\n\r\n", 1)
        expected = base64.b64encode(hmac.digest(key_bytes, b"a" * 32 + b".1800000000." + body, "sha256"))
        self.assertIn(b"webhook-signature: v1," + expected, first_headers)
        self.assertIn(b"webhook-id: " + b"a" * 32, first_headers)
        self.assertNotIn(b"Authorization:", first_headers)
        self.now[0] += 120
        second = self.sender(style="signed", key=key)
        self.assertEqual(second.attempt(self.wake()), "ok")
        second_headers, second_body = bytes(self.wire.sent).split(b"\r\n\r\n", 1)
        self.assertEqual(second_body, body)
        self.assertIn(b"webhook-id: " + b"a" * 32, second_headers)
        self.assertIn(b"webhook-timestamp: 1800000120", second_headers)
        self.assertNotEqual(first_headers, second_headers)

    def test_exact_bearer_success_and_signed_2xx(self):
        for status in (200, 201, 202, 204, 301, 302, 400, 429, 500, 503):
            with self.subTest(status=status):
                response = f"HTTP/1.1 {status} result\r\nContent-Length: 0\r\n\r\n".encode()
                sender = self.sender(Wire(response))
                self.assertEqual(sender.attempt(self.wake()), "ok" if status == 200 else "5xx" if status >= 500 else "4xx")
                key = "whsec_" + base64.b64encode(b"placeholder-signing-material-1234").decode()
                sender = self.sender(Wire(response), style="signed", key=key)
                self.assertEqual(sender.attempt(self.wake()), "ok" if 200 <= status < 300 else "5xx" if status >= 500 else "4xx")

    def test_redirects_and_ambient_proxies_are_never_followed(self):
        response = b"HTTP/1.1 302 Found\r\nLocation: https://other.example.invalid/placeholder\r\nContent-Length: 0\r\n\r\n"
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.example.invalid/placeholder", "ALL_PROXY": "http://proxy.example.invalid/placeholder", "NO_PROXY": ""}):
            sender = self.sender(Wire(response))
            self.assertEqual(sender.attempt(self.wake()), "4xx")
        self.assertEqual(self.tunnel.hosts, ["wake.example.invalid"])

    def test_reply_body_is_bounded_and_discarded(self):
        class Measured(io.BytesIO):
            total = 0
            def read(self, count=-1):
                result = super().read(count)
                self.total += len(result)
                return result
        stream = Measured(b"HTTP/1.1 200 OK\r\nContent-Length: 20000\r\n\r\n" + b"placeholder-private-reply" * 1000)
        wire = Wire()
        wire.makefile = lambda *args, **kwargs: stream
        sender = self.sender(wire)
        self.assertEqual(sender.attempt(self.wake()), "ok")
        self.assertEqual(stream.total, 4096)
        self.assertTrue(wire.closed)

    def test_bad_tls_and_timeout_become_fixed_classes(self):
        class BadContext(Context):
            def wrap_socket(self, wire, server_hostname):
                raise ssl.SSLCertVerificationError("placeholder-private-tls-detail")
        self.assertEqual(self.sender(context=BadContext()).attempt(self.wake()), "tls")
        sender = self.sender()
        sender.tunnel.open = lambda host: (_ for _ in ()).throw(TimeoutError("placeholder-private-timeout"))
        self.assertEqual(sender.attempt(self.wake()), "timeout")

    def test_insecure_tls_context_is_rejected_before_transmission(self):
        context = Context()
        context.check_hostname = False
        sender = self.sender(context=context)
        self.assertEqual(sender.attempt(self.wake()), "tls")
        self.assertEqual(self.wire.sent, bytearray())

    def test_sender_cannot_select_another_bot_or_inject_a_header(self):
        sender = self.sender()
        wrong = Wake("bot-b", "a" * 32, self.wake().at)
        self.assertEqual(sender.attempt(wrong), "4xx")
        with self.assertRaises(Refused):
            self.sender(key="placeholder\r\nInjected: bad")
        self.assertEqual(self.tunnel.hosts, [])


class ResolverAcceptance(SafeTest):
    def test_queries_only_one_explicit_resolver_and_returns_both_families(self):
        calls = []
        def exchange(packet, tcp=False):
            calls.append((packet, tcp))
            identity = packet[:2]
            question = packet[12:]
            kind = struct.unpack("!H", question[-4:-2])[0]
            address = ipaddress.ip_address("8.8.8.8" if kind == 1 else "2001:4860:4860::8888").packed
            return identity + struct.pack("!HHHHH", 0x8180, 1, 1, 0, 0) + question + b"\xc0\x0c" + struct.pack("!HHIH", kind, 1, 60, len(address)) + address
        resolver = Resolver("192.0.2.53")
        resolver.exchange = exchange
        self.assertEqual(resolver("wake.example.invalid"), ["8.8.8.8", "2001:4860:4860::8888"])
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(not tcp for packet, tcp in calls))

    def test_dns_reply_identity_and_question_are_checked(self):
        resolver = Resolver("192.0.2.53")
        resolver.exchange = lambda packet, tcp=False: struct.pack("!H", (int.from_bytes(packet[:2], "big") + 1) % 65536) + struct.pack("!HHHHH", 0x8180, 1, 0, 0, 0) + packet[12:]
        with self.assertRaises(Refused):
            resolver("wake.example.invalid")

    def test_compressed_name_cycle_is_refused(self):
        resolver = Resolver("192.0.2.53")
        resolver.exchange = lambda packet, tcp=False: packet[:2] + struct.pack("!HHHHH", 0x8180, 1, 0, 0, 0) + b"\xc0\x0c" + packet[-4:]
        with self.assertRaises(Refused):
            resolver("wake.example.invalid")
