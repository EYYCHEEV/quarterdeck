from support import seed_ledger, unit_parser
import concurrent.futures
import configparser
import json
import os
import stat
from pathlib import Path
from unittest.mock import patch

from broker.ledger import Ledger
from broker.service import Broker
from common import Refused, credential
from deployment import render
from outbox import Outbox
from support import NOW, SafeTest


class BudgetAcceptance(SafeTest):
    def test_per_bot_spacing_bot_cap_and_rolling_expiry(self):
        ledger = Ledger(seed_ledger(self.directory / "ledger"), clock=self.clock)
        for index in range(30):
            self.now[0] = NOW + index * 120
            self.assertTrue(ledger.reserve("bot-a", "grok"))
            self.assertFalse(ledger.reserve("bot-a", "grok"))
        self.now[0] = NOW + 3599
        self.assertFalse(ledger.reserve("bot-a", "grok"))
        self.now[0] += 1
        self.assertTrue(ledger.reserve("bot-a", "grok"))

    def test_independent_ledgers_and_sender_users_share_one_atomic_cap(self):
        path = self.directory / "ledger"
        ledgers = [Ledger(seed_ledger(path), clock=self.clock) for index in range(8)]
        admitted = 0
        for index in range(30):
            self.now[0] = NOW + index * 120
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                result = list(pool.map(lambda item: item[1].reserve("bot-" + str(item[0]), "grok"), enumerate(ledgers)))
            admitted += sum(result)
        self.assertEqual(admitted, 150)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        state = json.loads(path.read_bytes())
        self.assertTrue(all(set(item) == {"bot", "budget", "at"} for item in state["attempts"]))

    def test_other_platform_is_not_charged_to_grok_account(self):
        ledger = Ledger(seed_ledger(self.directory / "ledger"), clock=self.clock)
        for index in range(150):
            self.assertTrue(ledger.reserve("bot-" + str(index), "grok"))
        self.assertFalse(ledger.reserve("excess", "grok"))
        self.assertTrue(ledger.reserve("external", "other"))

    def test_corrupt_ledger_blocks_every_bot_for_hour_across_restart(self):
        path = self.directory / "ledger"
        path.write_bytes(b"placeholder-corrupt-state")
        path.chmod(0o600)
        lines = []
        notices = []
        ledger = Ledger(seed_ledger(path), clock=self.clock, log=lines.append, notify=lambda bot, category: notices.append((bot, category)))
        self.assertEqual(lines, ["QD_WAKE_FAIL bot=all class=ledger-reset"])
        self.assertEqual(notices, [("all", "ledger-reset")])
        self.assertFalse(ledger.reserve("bot-a", "grok"))
        self.now[0] += 3599
        restarted = Ledger(seed_ledger(path), clock=self.clock, log=lines.append)
        self.assertFalse(restarted.reserve("bot-b", "other"))
        self.now[0] += 1
        self.assertTrue(restarted.reserve("bot-a", "grok"))
        self.assertNotIn(b"placeholder-corrupt-state", path.read_bytes())

    def test_failed_atomic_replace_keeps_old_reservations(self):
        path = self.directory / "ledger"
        ledger = Ledger(seed_ledger(path), clock=self.clock)
        self.assertTrue(ledger.reserve("bot-a", "grok"))
        before = path.read_bytes()
        self.now[0] += 120
        with patch("broker.ledger.os.replace", side_effect=OSError("placeholder-private-write-error")):
            with self.assertRaises(OSError):
                ledger.reserve("bot-a", "grok")
        self.assertEqual(path.read_bytes(), before)

    def test_symlink_ledger_or_lock_is_never_followed(self):
        target = self.directory / "target"
        target.write_bytes(b"placeholder-untouched")
        for suffix in ("", ".lock"):
            with self.subTest(suffix=suffix):
                path = self.directory / ("ledger" + ("-lock" if suffix else "-data"))
                Path(str(path) + suffix).symlink_to(target)
                with self.assertRaises((OSError, Refused)):
                    Ledger(seed_ledger(path), clock=self.clock, log=lambda line: None)
                self.assertEqual(target.read_bytes(), b"placeholder-untouched")

    def test_compromised_intake_flood_is_still_limited_before_tls(self):
        ledger = Ledger(seed_ledger(self.directory / "ledger"), clock=self.clock)
        notices = []
        connections = []
        broker = Broker({"bot-a": {"host": "wake.example.invalid", "budget": "grok"}}, ledger, lambda host: ["8.8.8.8"], lambda address: connections.append(address), identities={123: "bot-a"}, log=lambda line: None, notify=lambda bot, category: notices.append((bot, category)))
        broker.connect(123, "wake.example.invalid:443")
        for index in range(100):
            with self.assertRaises(Refused):
                broker.connect(123, "wake.example.invalid:443")
        self.assertEqual(len(connections), 1)
        self.assertTrue(all(item == ("bot-a", "refused-budget") for item in notices))

    def test_identity_cannot_request_another_bots_budget_or_host(self):
        broker = Broker({"bot-a": {"host": "bot-a.example.invalid", "budget": "grok"}, "bot-b": {"host": "bot-b.example.invalid", "budget": "grok"}}, Ledger(seed_ledger(self.directory / "ledger"), clock=self.clock), lambda host: ["8.8.8.8"], lambda address: None, identities={123: "bot-a", 124: "bot-b"}, log=lambda line: None)
        for uid, host in ((123, "bot-b.example.invalid:443"), (124, "bot-a.example.invalid:443"), (999, "bot-a.example.invalid:443")):
            with self.subTest(uid=uid):
                with self.assertRaises(Refused):
                    broker.connect(uid, host)


class SystemdStandin:
    def __init__(self, files):
        self.files = files
        self.units = {}
        for name, text in files.items():
            if name.endswith(".service") or name.endswith(".socket"):
                parser = unit_parser(text)
                self.units[name] = parser

    def service(self, bot):
        if bot in {"intake", "verify", "broker"}:
            name = "qd-wake-" + bot + ".service"
            return dict(self.units[name]["Service"])
        return {key: value.replace("%i", bot) for key, value in self.units["qd-wake-sender@.service"]["Service"].items()}

    def credentials(self, bot):
        service = self.service(bot)
        value = service.get("LoadCredential")
        return {} if value is None else dict(line.split(":", 1) for line in value.splitlines())

    def can_open_sender_socket(self, user, bot):
        settings = self.units["qd-wake-sender@.socket"]["Socket"]
        owner = settings["SocketUser"].replace("%i", bot)
        group = settings["SocketGroup"].replace("%i", bot)
        service_bot = user.removeprefix("qd-wake-") if user.startswith("qd-wake-") else user.removeprefix("qdw-")
        service = self.service(service_bot)
        groups = {service["Group"], *service.get("SupplementaryGroups", "").split()}
        mode = int(settings["SocketMode"], 8)
        return bool(mode & (0o200 if user == owner else 0o020 if group in groups else 0o002))

    def can_internet(self, bot):
        service = self.service(bot)
        return service.get("PrivateNetwork") != "yes" and service.get("IPAddressDeny") != "any"


class SandboxAcceptance(SafeTest):
    def files(self):
        return render({"mail_address": "192.0.2.2", "mail_subnet": "192.0.2.0/24", "resolver": "192.0.2.53", "broker_uid": 23456, "port": 8877})

    def test_standin_systemd_separates_credentials_and_sender_sockets(self):
        manager = SystemdStandin(self.files())
        self.assertEqual(manager.credentials("intake"), {})
        self.assertEqual(manager.credentials("verify"), {"inbound": "/etc/quarterdeck/secrets/wake-intake/inbound", "recipients": "/etc/quarterdeck/wake/recipients.json"})
        self.assertEqual(manager.credentials("bot-a"), {"outbound": "/etc/quarterdeck/secrets/wake-sender/bot-a"})
        self.assertEqual(manager.credentials("bot-b"), {"outbound": "/etc/quarterdeck/secrets/wake-sender/bot-b"})
        self.assertEqual(manager.credentials("broker"), {"hosts": "/etc/quarterdeck/wake/hosts", "settings": "/etc/quarterdeck/wake/broker.json"})
        self.assertFalse(manager.can_open_sender_socket("qdw-bot-a", "bot-b"))
        self.assertFalse(manager.can_open_sender_socket("qd-wake-intake", "bot-b"))
        self.assertTrue(manager.can_open_sender_socket("qd-wake-verify", "bot-b"))
        self.assertFalse(manager.can_internet("intake"))
        self.assertFalse(manager.can_internet("bot-a"))
        self.assertNotEqual(manager.service("bot-a")["User"], manager.service("bot-b")["User"])

    def test_sandbox_lines_and_only_allowed_state_owners(self):
        manager = SystemdStandin(self.files())
        expected = {"NoNewPrivileges": "yes", "ProtectSystem": "strict", "ProtectHome": "yes", "PrivateTmp": "yes", "PrivateDevices": "yes", "CapabilityBoundingSet": "", "SystemCallFilter": "@system-service", "MemoryDenyWriteExecute": "yes"}
        for name in ("intake", "verify", "broker", "bot-a", "bot-b"):
            service = manager.service(name)
            for field, value in expected.items():
                self.assertEqual(service[field], value)
            self.assertNotEqual(service["User"], "root")
            self.assertNotIn("+", service["ExecStart"].split()[0])
        self.assertNotIn("StateDirectory", manager.service("bot-a"))
        self.assertEqual(manager.service("broker")["StateDirectory"], "qd-wake-broker")
        self.assertEqual(manager.service("broker")["StateDirectoryMode"], "0700")

    def test_loaded_copy_is_read_only_and_never_uses_source_directory(self):
        copied = self.directory / "credentials"
        copied.mkdir(mode=0o700)
        (copied / "outbound").write_bytes(b"placeholder-copy-only")
        (copied / "outbound").chmod(0o400)
        with patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": str(copied)}):
            self.assertEqual(credential("outbound"), b"placeholder-copy-only")
            with self.assertRaises(OSError):
                credential("inbound")
            (copied / "outbound").chmod(0o600)
            with self.assertRaises(Refused):
                credential("outbound")

    def test_source_paths_and_unrelated_units_are_not_read_by_services(self):
        for name, text in self.files().items():
            if name.endswith(".service") and name not in {"qd-wake-keycheck.service", "qd-wake-firewall.service"}:
                self.assertIn("/etc/quarterdeck/secrets", unit_parser(text)["Service"]["InaccessiblePaths"].split())
                self.assertNotIn("setuid", text)
                self.assertNotIn("docker.sock", text)
        sender_socket = self.files()["qd-wake-sender@.socket"]
        self.assertIn("SocketGroup=qd-wake-verify", sender_socket)
        self.assertIn("SocketMode=0660", sender_socket)
        self.assertIn("DirectoryMode=0755", sender_socket)

    def test_one_uid_scoped_firewall_entry_covers_https_and_trusted_dns(self):
        rule = self.files()["qd-wake.nft"]
        self.assertEqual(rule.count("meta skuid"), 1)
        self.assertIn("meta skuid 23456 jump broker", rule)
        self.assertIn("tcp dport 443 return", rule)
        self.assertIn("ip daddr 192.0.2.53 return", rule)
        self.assertIn("th dport 53 jump dns_only", rule)
        self.assertIn("reject", rule)

    def test_outbox_rejects_payload_fields_unknown_classes_and_links(self):
        (self.directory / "tmp").mkdir()
        (self.directory / "new").mkdir()
        outbox = Outbox(self.directory)
        with self.assertRaises(Refused):
            outbox.write("bot-a", "placeholder-private-error")
        with self.assertRaises(Refused):
            outbox.write("bot-a\nplaceholder", "failing")
        (self.directory / "alias").symlink_to(self.directory, target_is_directory=True)
        self.assertIs(Outbox(self.directory / "alias").write("bot-a", "failing"), False)
