from support import seed_ledger
import ipaddress
import json
import os
import socket
import struct
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from broker.dns import Resolver
from broker.ledger import Ledger
from broker.service import Broker
from common import Refused
from support import SafeTest


class EdgeAcceptance(SafeTest):
    def test_rebinding_second_attempt_is_refused_without_second_dial(self):
        answers = iter((["8.8.8.8"], ["127.0.0.1"]))
        calls = []
        broker = Broker({"bot-a": {"host": "wake.example.invalid", "budget": "grok"}}, Ledger(seed_ledger(self.directory / "ledger"), clock=self.clock), lambda host: next(answers), lambda address: calls.append(str(address)), identities={123: "bot-a"}, log=lambda line: None)
        broker.connect(123, "wake.example.invalid:443")
        self.now[0] += 120
        with self.assertRaises(Refused):
            broker.connect(123, "wake.example.invalid:443")
        self.assertEqual(calls, ["8.8.8.8"])

    def test_same_uid_for_two_bot_users_is_refused(self):
        hosts = {bot: {"host": bot + ".example.invalid", "budget": "grok"} for bot in ("bot-a", "bot-b")}
        with patch("broker.service.pwd.getpwnam", return_value=SimpleNamespace(pw_uid=123)):
            with self.assertRaises(Refused):
                Broker(hosts, Ledger(seed_ledger(self.directory / "ledger"), clock=self.clock), lambda host: [], log=lambda line: None)

    def test_broker_reads_so_peercred_and_rejects_client_supplied_identity(self):
        if os.getuid() == 0:
            self.skipTest("needs a non-root user: the broker refuses uid 0 as a bot identity by design")
        broker = Broker({"bot-a": {"host": "wake.example.invalid", "budget": "grok"}}, Ledger(seed_ledger(self.directory / "ledger"), clock=self.clock), lambda host: [], identities={os.getuid(): "bot-a"}, log=lambda line: None)
        for raw in (b"CONNECT other.example.invalid:443 HTTP/1.1\r\n\r\n", b"CONNECT wake.example.invalid:443 HTTP/1.1\r\nBot: bot-b\r\n\r\n", b"RESERVE bot-b HTTP/1.1\r\n\r\n"):
            local, remote = socket.socketpair()
            with local, remote:
                remote.sendall(raw)
                broker.handle(local)
                self.assertTrue(remote.recv(512).startswith(b"HTTP/1.1 403"))

    def test_trusted_dns_transport_uses_numeric_resolver_only(self):
        calls = []
        class DnsSocket:
            def __init__(self, family, kind):
                self.family = family
                self.kind = kind
                self.packet = None
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return
            def settimeout(self, value):
                return
            def connect(self, destination):
                calls.append((self.family, self.kind, destination))
            def sendall(self, raw):
                self.packet = raw
            def recv(self, count):
                return b"placeholder-dns-response"
        resolver = Resolver("192.0.2.53", factory=DnsSocket)
        self.assertEqual(resolver.exchange(b"question"), b"placeholder-dns-response")
        self.assertEqual(calls, [(socket.AF_INET, socket.SOCK_DGRAM, ("192.0.2.53", 53))])

    def test_truncated_udp_uses_tcp_at_same_resolver(self):
        resolver = Resolver("192.0.2.53")
        calls = []
        def exchange(packet, tcp=False):
            calls.append(tcp)
            if not tcp:
                return packet[:2] + struct.pack("!HHHHH", 0x8380, 1, 0, 0, 0) + packet[12:]
            kind = struct.unpack("!H", packet[-4:-2])[0]
            address = ipaddress.ip_address("8.8.8.8" if kind == 1 else "2001:4860:4860::8888").packed
            return packet[:2] + struct.pack("!HHHHH", 0x8180, 1, 1, 0, 0) + packet[12:] + b"\xc0\x0c" + struct.pack("!HHIH", kind, 1, 60, len(address)) + address
        resolver.exchange = exchange
        self.assertEqual(resolver("wake.example.invalid"), ["8.8.8.8", "2001:4860:4860::8888"])
        self.assertEqual(calls, [False, True, False, True])

    def test_integer_or_malformed_addresses_fail_closed(self):
        from common import global_address
        for value in (2130706433, "not-an-address", "", "1.2.3", "1.2.3.999"):
            with self.subTest(value=value):
                with self.assertRaises(Refused):
                    global_address(value)
