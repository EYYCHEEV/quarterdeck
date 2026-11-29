import json
import os
from pathlib import Path
from unittest.mock import patch

from durable import recover
from support import NOW, SafeTest


class RecoveryTests(SafeTest):
    def test_recovery_crash_boundaries_never_expose_missing_or_unblocked_state(self):
        points = ("before-replacement-fsync", "after-replacement-fsync", "after-link", "after-rename", "after-folder-fsync")
        for point in points:
            with self.subTest(point=point):
                folder = self.directory / point
                folder.mkdir()
                path = folder / "ledger"
                path.write_bytes(b"placeholder-corrupt-state")
                before = path.stat().st_ino
                def prepare(temporary):
                    temporary.write_text(json.dumps({"blocked_until": NOW + 3600}))
                def crash(stage):
                    if stage == point:
                        raise SystemExit("standin-crash")
                with self.assertRaises(SystemExit):
                    recover(path, prepare, checkpoint=crash)
                self.assertTrue(path.exists())
                raw = path.read_bytes()
                if raw == b"placeholder-corrupt-state":
                    recover(path, prepare)
                self.assertEqual(json.loads(path.read_bytes())["blocked_until"], NOW + 3600)
                self.assertTrue(path.with_name(path.name + ".previous").exists())
                if point in {"after-link", "after-rename", "after-folder-fsync"}:
                    self.assertEqual(path.with_name(path.name + ".previous").stat().st_ino, before)

    def test_recovery_fsync_precedes_old_link_and_atomic_replacement(self):
        path = self.directory / "state"
        path.write_bytes(b"placeholder-old")
        calls = []
        original_fsync = os.fsync
        original_link = os.link
        original_replace = os.replace
        def sync(descriptor):
            calls.append("fsync")
            return original_fsync(descriptor)
        def link(source, destination, **kwargs):
            calls.append("link")
            return original_link(source, destination, **kwargs)
        def replace(source, destination, **kwargs):
            calls.append("switch" if Path(destination) == path else "archive")
            return original_replace(source, destination, **kwargs)
        with patch("durable.os.fsync", sync), patch("durable.os.link", link), patch("durable.os.replace", replace):
            recover(path, lambda temporary: temporary.write_bytes(b"placeholder-blocked"))
        self.assertLess(calls.index("fsync"), calls.index("link"))
        self.assertLess(calls.index("link"), calls.index("switch"))
        self.assertEqual(calls[-1], "fsync")
        self.assertEqual(path.read_bytes(), b"placeholder-blocked")
        self.assertEqual(path.with_name(path.name + ".previous").read_bytes(), b"placeholder-old")

    def test_missing_state_is_not_fresh_even_with_a_root_marker(self):
        from broker.ledger import Ledger
        path = self.directory / "ledger"
        marker = Path(str(path) + ".fresh")
        marker.write_bytes(b"qd-wake-fresh-v1\n")
        marker.chmod(0o444)
        self.assertFalse(Ledger(path, clock=self.clock, log=lambda line: None).reserve("bot-a", "grok"))

    def test_both_services_restart_blocked_at_every_recovery_boundary(self):
        from broker.ledger import Ledger
        from verify.service import Verifier
        points = ("before-replacement-fsync", "after-replacement-fsync", "after-link", "after-rename", "after-folder-fsync")
        for engine, target in (("broker", "broker.ledger.recover"), ("verifier", "verify.service.recover")):
            for point in points:
                with self.subTest(engine=engine, point=point):
                    self.now[0] = NOW
                    folder = self.directory / (engine + "-" + point)
                    folder.mkdir()
                    path = folder / "state"
                    path.write_bytes(b"placeholder-corrupt-state")
                    path.chmod(0o600)
                    def build():
                        if engine == "broker":
                            return Ledger(path, clock=self.clock, log=lambda line: None)
                        return Verifier(path, b"placeholder", {"bot-a@example.invalid": "bot-a"}, clock=self.clock)
                    def crash(stage):
                        if stage == point:
                            raise SystemExit("standin-crash")
                    def interrupted(path, prepare):
                        return recover(path, prepare, checkpoint=crash)
                    with patch(target, interrupted), self.assertRaises(SystemExit):
                        build()
                    self.assertTrue(path.exists())
                    restarted = build()
                    if engine == "broker":
                        self.assertFalse(restarted.reserve("bot-a", "grok"))
                        self.now[0] += 3600
                        self.assertTrue(restarted.reserve("bot-a", "grok"))
                    else:
                        raw, signature = self.signed([self.event()])
                        import base64
                        import hmac
                        signature = base64.b64encode(hmac.digest(b"placeholder", raw, "sha256")).decode()
                        self.assertEqual(restarted.receive(raw, signature), 204)
                        self.assertIsNone(restarted.take())
                        self.now[0] += 3600
                        self.assertIsNotNone(restarted.take())
                    self.assertTrue(Path(str(path) + ".previous").exists())

    def test_missing_state_restart_has_no_fresh_bypass_for_both_services(self):
        from broker.ledger import Ledger
        from verify.service import Verifier
        from support import KEY
        for engine in ("broker", "verifier"):
            with self.subTest(engine=engine):
                self.now[0] = NOW
                folder = self.directory / engine
                folder.mkdir()
                path = folder / "state"
                marker = Path(str(path) + ".fresh")
                marker.write_bytes(b"qd-wake-fresh-v1\n")
                marker.chmod(0o444)
                def build():
                    if engine == "broker":
                        return Ledger(path, clock=self.clock, log=lambda line: None)
                    return Verifier(path, KEY, {"bot-a@example.invalid": "bot-a"}, clock=self.clock)
                service = build()
                if engine == "broker":
                    self.assertFalse(service.reserve("bot-a", "grok"))
                else:
                    self.assertEqual(service.receive(*self.signed([self.event()])), 204)
                    self.assertIsNone(service.take())
                path.rename(Path(str(path) + ".quarantined-test-state"))
                restarted = build()
                if engine == "broker":
                    self.assertFalse(restarted.reserve("bot-a", "grok"))
                else:
                    self.assertEqual(restarted.receive(*self.signed([self.event(identity="second")])), 204)
                    self.assertIsNone(restarted.take())
