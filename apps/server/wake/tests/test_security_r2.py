import io
import json
import os
import socket
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from broker.ledger import Ledger
from broker.service import Broker
from common import Refused, emit
from deployment import render
from outbox import Outbox
from runner.operations import LocalOperations
from support import KEY, NOW, SafeTest
import test_runner_acceptance as runner_fixtures


class SecurityR2(SafeTest):
    def test_keyless_front_and_verifier_peer_and_replay(self):
        from intake.service import frame, forward
        from verify.service import Verifier, handle
        path = self.directory / "queue.sqlite"
        verifier = Verifier(path, KEY, {"bot-a@example.invalid": "bot-a"}, clock=self.clock)
        self.now[0] += 3600
        def request(raw, signature, uid=123):
            class Connection:
                def __init__(self):
                    self.input = io.BytesIO(frame(raw, signature))
                    self.output = b""
                def settimeout(self, seconds):
                    pass
                def recv(self, count):
                    return self.input.read(count)
                def sendall(self, raw):
                    self.output += raw
            connection = Connection()
            with patch("verify.service.peer_uid", return_value=uid):
                handle(connection, 123, verifier)
            return connection.output
        raw, signature = self.signed([self.event()])
        self.assertEqual(request(raw, "A" * 44), b"401\n")
        self.assertIsNone(verifier.take())
        self.assertEqual(request(raw, signature, uid=999), b"403\n")
        self.assertIsNone(verifier.take())
        self.assertEqual(request(raw, signature), b"204\n")
        wake = verifier.take()
        self.assertIsNotNone(wake)
        verifier.finish(wake, "ok")
        self.assertEqual(request(raw, signature), b"204\n")
        self.assertIsNone(verifier.take())

    def test_sender_trusts_verifier_not_intake(self):
        import sender.service as sender
        identities = {"qd-wake-intake": SimpleNamespace(pw_uid=111), "qd-wake-verify": SimpleNamespace(pw_uid=222)}
        with patch.object(sender.pwd, "getpwnam", side_effect=lambda name: identities[name]):
            self.assertEqual(sender.authorized_uid(), 222)
        calls = []
        connection = SimpleNamespace(sendall=lambda raw: calls.append(raw))
        instance = sender.Sender("bot-a", {"url": "https://wake.example.invalid/routine", "style": "bearer", "key": "placeholder-outbound-test-only"})
        with patch.object(sender, "peer_uid", return_value=111), patch.object(instance, "attempt", self.forbidden):
            instance.handle(connection, 222)
        self.assertEqual(calls, [b"4xx\n"])

    def test_source_paths_and_permission_model_are_disjoint(self):
        self.assertEqual(Outbox(source="wake-verify").path, Path("/var/spool/qd-notify/wake-verify"))
        self.assertEqual(Outbox(source="wake-broker").path, Path("/var/spool/qd-notify/wake-broker"))
        files = render(runner_fixtures.RunnerAcceptance.config(self))
        from support import unit_parser
        front = unit_parser(files["qd-wake-intake.service"])["Service"]
        self.assertNotIn("LoadCredential", front)
        self.assertNotIn("StateDirectory", front)
        verifier = unit_parser(files["qd-wake-verify.service"])["Service"]
        self.assertEqual(verifier["StateDirectory"], "qd-wake-verify")
        self.assertEqual(verifier["StateDirectoryMode"], "0700")
        gate = unit_parser(files["qd-wake-verify.socket"])["Socket"]
        self.assertEqual(gate["SocketGroup"], "qd-wake-intake")
        self.assertEqual(gate["SocketMode"], "0660")
        for source in ("verify", "broker"):
            service = files["qd-wake-" + source + ".service"]
            groups = unit_parser(service)["Service"].get("SupplementaryGroups", "").split()
            self.assertNotIn("qd-notify", groups)
            self.assertIn("ReadWritePaths=-/var/spool/qd-notify/wake-" + source, service)
            other = "broker" if source == "verify" else "verify"
            self.assertIn("InaccessiblePaths=-/var/spool/qd-notify/wake-" + other, service)
        owners = {"wake-verify": 222, "wake-broker": 333, "backup": 0}
        def access(uid, groups, folder):
            mode = 0o2770
            return bool(mode & (0o700 if uid == owners[folder] else 0o070 if 444 in groups else 0o007))
        for own, uid in owners.items():
            self.assertTrue(access(uid, set(), own))
            for other in owners:
                if other != own:
                    self.assertFalse(access(uid, set(), other))
            self.assertTrue(access(555, {444}, own))

    def test_flood_bounds_lines_files_and_fsyncs_and_summary(self):
        import common
        common.reset_journal(self.clock)
        path = self.directory / "wake-broker"
        path.mkdir()
        (path / "new").mkdir()
        (path / "tmp").mkdir()
        outbox = Outbox(path, source="wake-broker", clock=self.clock)
        ledger_path = self.directory / "ledger"
        ledger_path.write_text(json.dumps({"version": 1, "blocked_until": NOW + 3600, "attempts": []}))
        ledger_path.chmod(0o600)
        ledger = Ledger(ledger_path, clock=self.clock)
        lines = []
        broker = Broker({"bot-a": {"host": "wake.example.invalid", "budget": "grok"}}, ledger, self.forbidden, self.forbidden, identities={123: "bot-a"}, log=lines.append, notify=outbox.write)
        with patch("outbox.os.fsync", wraps=os.fsync) as sync:
            for index in range(1000):
                with self.assertRaises(Refused):
                    broker.connect(123, "wake.example.invalid:443")
            self.assertEqual(len(lines), 1)
            self.assertEqual(len(list((path / "new").iterdir())), 1)
            self.assertEqual(sync.call_count, 3)
            self.now[0] += 3600
            outbox.tick()
            common.journal_tick(output=lines.append)
            self.assertEqual(sync.call_count, 6)
        records = [json.loads(item.read_bytes()) for item in (path / "new").iterdir()]
        summary = [item for item in records if item["class"] == "suppressed"]
        self.assertEqual(summary, [{"v": 1, "source": "wake", "bot": "all", "class": "suppressed", "n": 999}])
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[-1], "QD_WAKE_FAIL bot=all class=suppressed n=999")
        with self.assertRaises(Refused):
            outbox.write("all", "suppressed")
        with self.assertRaises(Refused):
            outbox.write("bot-a", "failing")

    def test_all_journal_and_notice_paths_share_caps(self):
        import common
        common.reset_journal(self.clock)
        path = self.directory / "wake-verify"
        path.mkdir()
        (path / "tmp").mkdir()
        (path / "new").mkdir()
        outbox = Outbox(path, source="wake-verify", clock=self.clock)
        lines = []
        for index in range(1000):
            bot = "bot-" + str(index)
            outbox.write(bot, "failing")
            emit(bot, "timeout", failure=True, output=lines.append)
        self.assertEqual(len(lines), 30)
        self.assertEqual(len(list((path / "new").iterdir())), 30)
        self.now[0] += 3600
        outbox.tick()
        common.journal_tick(output=lines.append)
        self.assertEqual(len(lines), 31)
        self.assertEqual(len(list((path / "new").iterdir())), 31)
        for item in (path / "new").iterdir():
            self.assertEqual(stat.S_IMODE(item.stat().st_mode), 0o640)
            self.assertLessEqual(len(item.read_bytes()), 256)

    def test_runner_private_configuration_replacements_and_fourth_unit(self):
        operations = LocalOperations(runner_fixtures.RunnerAcceptance.config(self), runner_fixtures.Api(), root=self.directory, command=runner_fixtures.Host())
        operations.install_disabled()
        private = self.directory / "etc/quarterdeck/wake"
        for iteration in range(2):
            if iteration:
                operations.install_disabled()
            for path in private.rglob("*"):
                self.assertFalse(path.stat().st_mode & 0o007, str(path))
            self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((private / "recipients.json").stat().st_mode), 0o600)
            for path in (self.directory / "etc/systemd/system").rglob("*"):
                if path.is_file():
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                elif path.is_dir():
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        self.assertIn("qd-wake-verify.service", operations.units)
        self.assertIn("qd-wake-verify.socket", operations.units)
        calls = operations.command.calls
        sysusers = " ".join(next(call for call in calls if call[0] == "systemd-sysusers"))
        self.assertIn("u qd-wake-verify", sysusers)
        self.assertNotIn("qd-notify", sysusers)
        for directory, state in (("qd-wake-verify", "queue.sqlite"), ("qd-wake-broker", "ledger.json")):
            folder = self.directory / "var/lib" / directory
            path = folder / state
            self.assertTrue(path.is_file())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertFalse(any(".fresh" in item.name for item in folder.iterdir()))
        operations.stop()
        self.assertEqual(operations.command.running, set())

    def test_missing_broker_and_queue_state_fail_closed_across_restart(self):
        from verify.service import Verifier
        ledger_path = self.directory / "ledger"
        ledger = Ledger(ledger_path, clock=self.clock)
        self.assertFalse(ledger.reserve("bot-a", "grok"))
        self.assertFalse(Ledger(ledger_path, clock=self.clock).reserve("bot-b", "other"))
        queue_path = self.directory / "queue.sqlite"
        queue = Verifier(queue_path, KEY, {"bot-a@example.invalid": "bot-a"}, clock=self.clock)
        self.assertEqual(queue.receive(*self.signed([self.event()])), 204)
        self.assertIsNone(queue.take())
        queue = Verifier(queue_path, KEY, {"bot-a@example.invalid": "bot-a"}, clock=self.clock)
        self.assertIsNone(queue.take())
        self.now[0] += 3600
        self.assertTrue(ledger.reserve("bot-a", "grok"))
        self.assertIsNotNone(queue.take())

    def test_front_forwards_one_exact_header_and_raw_body_over_unix_socket(self):
        import threading
        from intake.service import Handler, forward
        from verify.service import Verifier, handle
        from support import seed_queue
        from test_integration import HttpWire
        verifier = Verifier(seed_queue(self.directory / "queue"), KEY, {"bot-a@example.invalid": "bot-a"}, clock=self.clock)
        path = str(self.directory / "v.sock")
        raw, signature = self.signed([self.event()], raw=json.dumps({"events": [self.event()]}, indent=2).encode())
        errors = []
        captured = []
        receive = verifier.receive
        def capture(body, header):
            captured.append((body, header))
            return receive(body, header)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(path)
            listener.listen(1)
            listener.settimeout(3)
            def worker():
                try:
                    connection, address = listener.accept()
                    with connection:
                        handle(connection, os.getuid(), verifier)
                except BaseException as error:
                    errors.append(type(error).__name__)
            thread = threading.Thread(target=worker)
            thread.start()
            wire = HttpWire(b"POST /wake HTTP/1.0\r\nContent-Length: " + str(len(raw)).encode() + b"\r\nX-Signature: " + signature.encode() + b"\r\n\r\n" + raw)
            with patch.object(verifier, "receive", capture):
                Handler(wire, ("standin", 0), SimpleNamespace(forward=lambda body, header: forward(body, header, path)))
            thread.join(12)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(captured, [(raw, signature)])
        self.assertIn(b" 204 ", bytes(wire.output).split(b"\r\n", 1)[0])
        self.assertIsNotNone(verifier.take())
        self.assertEqual(bytes(wire.output).split(b"\r\n\r\n", 1)[1], b"")
        for headers in (b"", b"X-Signature: short\r\n", b"X-Signature: " + signature.encode() + b"\r\nX-Signature: " + signature.encode() + b"\r\n"):
            wire = HttpWire(b"POST /wake HTTP/1.0\r\nContent-Length: 0\r\n" + headers + b"\r\n")
            Handler(wire, ("standin", 0), SimpleNamespace(forward=self.forbidden))
            self.assertIn(b" 401 ", bytes(wire.output).split(b"\r\n", 1)[0])
