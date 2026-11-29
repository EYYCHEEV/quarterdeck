import os
import stat
from pathlib import Path
from unittest.mock import patch

from broker.ledger import Ledger
from runner.operations import LocalOperations
from verify.service import Verifier
from support import KEY, SafeTest
import test_runner_acceptance as runner_fixtures


class FreshInstallR4(SafeTest):
    def build(self, engine, path):
        if engine == "broker":
            return Ledger(path, clock=self.clock, log=lambda line: None)
        return Verifier(path, KEY, {"bot-a@example.invalid": "bot-a"}, clock=self.clock)

    def assert_blocked(self, engine, service):
        if engine == "broker":
            self.assertFalse(service.reserve("bot-a", "grok"), "missing ledger restarted unblocked")
        else:
            self.assertEqual(service.receive(*self.signed([self.event()])), 204)
            self.assertIsNone(service.take(), "missing queue restarted unblocked")

    def test_service_uid_rename_back_then_deleted_state_never_unblocks(self):
        for engine in ("broker", "verifier"):
            with self.subTest(engine=engine):
                folder = self.directory / engine
                folder.mkdir(mode=0o700)
                path = folder / "state"
                marker = Path(str(path) + ".fresh")
                consumed = Path(str(path) + ".fresh-consumed")
                marker.write_bytes(b"qd-wake-fresh-v1\n")
                marker.chmod(0o444)
                with patch("durable.ROOT_UID", os.getuid(), create=True):
                    self.build(engine, path)
                if consumed.exists():
                    consumed.rename(marker)
                path.unlink()
                with patch("durable.ROOT_UID", os.getuid(), create=True):
                    restarted = self.build(engine, path)
                self.assert_blocked(engine, restarted)

    def test_root_runner_writes_and_fsyncs_initial_state_before_handover(self):
        host = runner_fixtures.Host()
        synced = set()
        original_fsync = os.fsync
        handovers = []
        def sync(descriptor):
            result = original_fsync(descriptor)
            info = os.fstat(descriptor)
            synced.add((info.st_dev, info.st_ino))
            return result
        def command(arguments, **kwargs):
            if arguments[0] == "chown":
                folder = Path(arguments[-1])
                name = "ledger.json" if folder.name == "qd-wake-broker" else "queue.sqlite"
                path = folder / name
                self.assertTrue(path.is_file(), "service received folder before the first state write")
                self.assertIn(str(path), arguments[2:-1], "state file must be handed over before its folder")
                for item in (path, folder):
                    info = item.stat()
                    self.assertEqual(info.st_uid, os.getuid())
                    self.assertIn((info.st_dev, info.st_ino), synced, "first state and folder must be fsynced before handover")
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
                self.assertFalse(any(".fresh" in item.name for item in folder.iterdir()), "runner retained a replayable marker")
                handovers.append(folder.name)
            return host(arguments, **kwargs)
        operations = LocalOperations(runner_fixtures.RunnerAcceptance.config(self), runner_fixtures.Api(), root=self.directory, command=command)
        with patch("runner.operations.os.fsync", sync):
            operations.install_disabled()
        self.assertEqual(set(handovers), {"qd-wake-verify", "qd-wake-broker"})
        ledger_path = self.directory / "var/lib/qd-wake-broker/ledger.json"
        queue_path = self.directory / "var/lib/qd-wake-verify/queue.sqlite"
        self.assertTrue(self.build("broker", ledger_path).reserve("bot-a", "grok"))
        queue = self.build("verifier", queue_path)
        self.assertEqual(queue.receive(*self.signed([self.event()])), 204)
        self.assertIsNotNone(queue.take(), "legitimate first install must not wait an hour")
        ledger_path.unlink()
        queue_path.unlink()
        operations.install_disabled()
        self.assertEqual(len(handovers), 2, "repeat install must not reinitialize service-writable state")
        self.assert_blocked("broker", self.build("broker", ledger_path))
        self.assert_blocked("verifier", self.build("verifier", queue_path))

    def test_missing_state_is_always_blocked_with_no_marker(self):
        for engine in ("broker", "verifier"):
            with self.subTest(engine=engine):
                path = self.directory / engine
                self.assert_blocked(engine, self.build(engine, path))
                self.assert_blocked(engine, self.build(engine, path))

    def test_first_state_fsync_failure_never_hands_folder_to_service(self):
        host = runner_fixtures.Host()
        operations = LocalOperations(runner_fixtures.RunnerAcceptance.config(self), runner_fixtures.Api(), root=self.directory, command=host)
        with patch("runner.operations.os.fsync", side_effect=OSError("standin-first-state-write")):
            with self.assertRaises(OSError):
                operations.install_disabled()
        self.assertFalse(any(arguments[0] == "chown" for arguments in host.calls), "hand-over happened before durable first state")

    def test_missing_state_waits_the_full_hour_then_reopens(self):
        now = self.now[0]
        for engine in ("broker", "verifier"):
            with self.subTest(engine=engine):
                self.now[0] = now
                service = self.build(engine, self.directory / engine)
                self.assert_blocked(engine, service)
                self.now[0] = now + 3599
                self.assert_blocked(engine, service)
                self.now[0] += 1
                if engine == "broker":
                    self.assertTrue(service.reserve("bot-a", "grok"))
                else:
                    self.assertIsNotNone(service.take())
