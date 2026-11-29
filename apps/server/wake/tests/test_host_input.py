import shlex
from pathlib import Path

import deployment
from common import Refused
from support import SafeTest

ROOT = Path(__file__).resolve().parents[1]


def input_lines():
    text = (ROOT / "tests/fixtures/nftables-input.conf").read_text()
    return [line.strip() for line in text.split("chain input {", 1)[1].split("\n    }", 1)[0].splitlines() if line.strip()]


def decide(lines, packet):
    policy = None
    for line in lines:
        words = shlex.split(line)
        if words[0] == "type":
            if words[:7] != ["type", "filter", "hook", "input", "priority", "100;", "policy"]:
                raise AssertionError("unexpected base chain")
            policy = words[7].rstrip(";")
            continue
        matched = True
        position = 0
        while position < len(words) - 1:
            key = words[position]
            if key == "iifname":
                matched &= packet["interface"] == words[position + 1]
                position += 2
            elif key == "ct" and words[position + 1] == "state":
                matched &= packet["state"] in words[position + 2].split(",")
                position += 3
            elif key == "tcp" and words[position + 1] == "dport":
                matched &= packet["protocol"] == "tcp" and packet["port"] == int(words[position + 2])
                position += 3
            elif key == "meta" and words[position + 1] == "l4proto":
                matched &= packet["protocol"] == words[position + 2]
                position += 3
            elif key in {"ip", "ip6"} and words[position + 1] in {"saddr", "daddr"}:
                matched &= packet["family"] == key and packet[words[position + 1]] == words[position + 2]
                position += 3
            else:
                raise AssertionError("unsupported input rule")
        if matched:
            return words[-1]
    if policy not in {"accept", "drop"}:
        raise AssertionError("missing chain policy")
    return policy


class HostInputTests(SafeTest):
    def config(self):
        return {"mail_address": "192.0.2.2", "mail_subnet": "192.0.2.0/24", "stalwart_address": "192.0.2.3", "port": 8877}

    def packet(self):
        return {"interface": "qd-svc0", "state": "new", "protocol": "tcp", "port": 8877, "family": "ip", "saddr": "192.0.2.3", "daddr": "192.0.2.2"}

    def test_frozen_qd_host_input_drops_new_service_wake_connection(self):
        self.assertEqual(decide(input_lines(), self.packet()), "drop")

    def test_proposed_rule_admits_only_the_exact_wake_flow(self):
        rule = deployment.render_host_input_rule(self.config()).strip()
        lines = input_lines()
        anchor = lines.index("tcp dport 443 accept")
        lines.insert(anchor, rule)
        self.assertEqual(lines[anchor - 1], "ct state established,related accept")
        self.assertEqual(decide(lines, self.packet()), "accept")
        for key, value in (("interface", "qd-egress0"), ("interface", "other"), ("saddr", "192.0.2.4"), ("daddr", "192.0.2.5"), ("port", 8878), ("protocol", "udp")):
            with self.subTest(field=key):
                self.assertEqual(decide(lines, dict(self.packet(), **{key: value})), "drop")

    def test_bad_or_mixed_rule_addresses_and_ports_are_refused(self):
        for field, value in (("stalwart_address", "1.2.3.4"), ("stalwart_address", "192.0.2.2"), ("stalwart_address", "::1"), ("mail_address", "127.0.0.1"), ("port", True), ("port", 80), ("port", "8877; accept")):
            with self.subTest(field=field), self.assertRaises(Refused):
                deployment.render_host_input_rule(dict(self.config(), **{field: value}))
