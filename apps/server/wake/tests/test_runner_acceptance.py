import copy
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from common import Refused
from runner.operations import LocalOperations, Management
from runner.switch import SwitchOn
from support import SafeTest
from test_runner import Operations


class Api:
    def __init__(self):
        self.values = {"old": {"id": "old", "url": "https://prior.example.invalid/placeholder", "events": {"auth.failed": True}, "signatureKey": True}}
        self.calls = []
        self.fail_after_create = False

    def objects(self):
        return copy.deepcopy(self.values)

    def create(self, value):
        self.calls.append("create")
        result = copy.deepcopy(value)
        result.update({"id": "new", "signatureKey": True})
        self.values["new"] = result
        if self.fail_after_create:
            raise OSError("placeholder-private-response-loss")
        return "new"

    def update(self, identity, value):
        self.calls.append(("update", identity))
        self.values[identity].update(value)

    def remove(self, identity):
        self.calls.append(("remove", identity))
        self.values.pop(identity)

    def health(self):
        return True


class Host:
    def __init__(self, address="192.0.2.2", port=8877):
        self.calls = []
        self.running = set()
        self.nft = False
        self.address = address
        self.port = port
        self.fail_index = None
        self.broker_uid = 23456

    def __call__(self, args, **kwargs):
        self.calls.append(tuple(args))
        if self.fail_index == len(self.calls):
            return subprocess.CompletedProcess(args, 1, b"", b"placeholder-private-command-error")
        if args == ["getent", "passwd", "qd-wake-broker"]:
            raw = f"qd-wake-broker:x:{self.broker_uid}:23456::/nonexistent:/usr/sbin/nologin\n".encode()
            return subprocess.CompletedProcess(args, 0, raw, b"")
        if args[:2] == ["systemctl", "start"]:
            self.running.update(args[2:])
        if args[:2] == ["systemctl", "stop"]:
            self.running.difference_update(args[2:])
        if args[:2] == ["systemctl", "is-active"]:
            active = all(item in self.running for item in args[2:])
            return subprocess.CompletedProcess(args, 0 if active else 3, b"active\n" if active else b"inactive\n", b"")
        if args[:2] == ["ss", "-H"]:
            return subprocess.CompletedProcess(args, 0, f"LISTEN 0 128 {self.address}:{self.port} *:*\n".encode(), b"")
        if args[:3] == ["nft", "list", "tables"]:
            return subprocess.CompletedProcess(args, 0, b"table inet qd_wake\n" if self.nft else b"", b"")
        if args[:3] == ["nft", "delete", "table"]:
            self.nft = False
        if args[:2] == ["nft", "-f"]:
            if self.nft:
                return subprocess.CompletedProcess(args, 1, b"", b"duplicate-policy")
            self.nft = True
        return subprocess.CompletedProcess(args, 0, b"", b"")


class RunnerAcceptance(SafeTest):
    def setUp(self):
        super().setUp()
        guard = patch("runner.operations.time.sleep", return_value=None)
        guard.start()
        self.addCleanup(guard.stop)

    def config(self):
        return {"mail_address": "192.0.2.2", "mail_subnet": "192.0.2.0/24", "resolver": "192.0.2.53", "broker_uid": 23456, "port": 8877, "bots": ["bot-a"], "intake_url": "http://192.0.2.2:8877/wake", "restart_command": ["standin-mail-server", "restart"]}

    def test_exact_readback_and_enabled_readback_mismatches_fail_closed(self):
        for field, value in (("events", {"message-ingest.ham": True, "auth.failed": True}), ("eventsPolicy", "exclude"), ("signatureKey", False), ("url", "http://other.example.invalid/wake"), ("enable", True)):
            with self.subTest(field=field):
                operations = Operations()
                normal = operations.readback
                operations.readback = lambda field=field, value=value: dict(normal(), **{field: value})
                runner = SwitchOn(operations, operations.desired)
                self.assertFalse(runner.run())
                self.assertTrue(runner.rollback_ok)
                self.assertEqual(operations.config, operations.previous)

    def test_key_presence_is_checked_without_reading_its_value(self):
        class Hidden(dict):
            def __getitem__(self, key):
                if key == "signatureKey":
                    raise AssertionError("key value accessed")
                return super().__getitem__(key)
            def items(self):
                raise AssertionError("key values enumerated")
        api = Management()
        api.call = lambda method, arguments: {"list": [Hidden({"id": "one", "enable": False, "signatureKey": object()})]}
        self.assertEqual(api.objects(), {"one": {"id": "one", "enable": False, "signatureKey": True}})

    def test_each_rollback_failure_is_reported_and_later_containment_still_runs(self):
        for step in ("remove", "restore", "restart", "stop", "verify"):
            with self.subTest(step=step):
                operations = Operations()
                runner = SwitchOn(operations, operations.desired)
                runner.previous = operations.snapshot()
                operations.running = True
                operations.fail = step
                self.assertFalse(runner.rollback())
                self.assertFalse(runner.rollback_ok)
                self.assertIn("stop", operations.calls)
                self.assertIn("verify", operations.calls)
                self.assertTrue(runner.rollback())
                self.assertFalse(operations.running)

    def test_snapshot_failure_performs_no_mutation(self):
        operations = Operations(fail="snapshot")
        runner = SwitchOn(operations, operations.desired)
        self.assertFalse(runner.run())
        self.assertEqual(operations.calls, ["snapshot"])
        self.assertEqual(operations.config, operations.previous)

    def test_concrete_install_switch_and_rollback_touch_only_owned_hook(self):
        api = Api()
        old = api.objects()
        host = Host()
        operations = LocalOperations(self.config(), api, root=self.directory, command=host)
        desired = Operations().desired
        desired["url"] = self.config()["intake_url"]
        runner = SwitchOn(operations, desired)
        self.assertTrue(runner.run())
        self.assertEqual(api.values["old"], old["old"])
        self.assertTrue(api.values["new"]["enable"])
        self.assertTrue(runner.rollback())
        self.assertEqual(api.objects(), old)
        self.assertEqual(host.running, set())
        self.assertNotIn(("remove", "old"), api.calls)

    def test_install_failure_after_every_process_step_can_retry_and_rollback(self):
        config = self.config()
        baseline = Host()
        operations = LocalOperations(config, Api(), root=self.directory / "baseline", command=baseline)
        operations.snapshot()
        operations.install_disabled()
        count = len(baseline.calls)
        for index in range(1, count + 1):
            with self.subTest(step=index):
                root = self.directory / str(index)
                host = Host()
                host.fail_index = index
                api = Api()
                old = api.objects()
                operations = LocalOperations(config, api, root=root, command=host)
                desired = Operations().desired
                desired["url"] = config["intake_url"]
                runner = SwitchOn(operations, desired)
                self.assertFalse(runner.run())
                self.assertTrue(runner.rollback_ok)
                self.assertEqual(api.objects(), old)
                host.fail_index = None
                self.assertTrue(runner.run())
                self.assertTrue(runner.rollback())

    def test_response_lost_after_create_is_still_removed_during_rollback(self):
        api = Api()
        old = api.objects()
        api.fail_after_create = True
        operations = LocalOperations(self.config(), api, root=self.directory, command=Host())
        desired = Operations().desired
        desired["url"] = self.config()["intake_url"]
        runner = SwitchOn(operations, desired)
        self.assertFalse(runner.run())
        self.assertTrue(runner.rollback_ok)
        self.assertEqual(api.objects(), old)

    def test_foreign_same_endpoint_is_never_overwritten_or_removed(self):
        api = Api()
        api.values["foreign"] = {"id": "foreign", "url": self.config()["intake_url"], "signatureKey": True}
        original = api.objects()
        operations = LocalOperations(self.config(), api, root=self.directory, command=Host())
        desired = Operations().desired
        desired["url"] = self.config()["intake_url"]
        runner = SwitchOn(operations, desired)
        self.assertFalse(runner.run())
        self.assertEqual(api.objects(), original)

    def test_wildcard_listener_fails_network_check_and_rollback_verifies(self):
        api = Api()
        operations = LocalOperations(self.config(), api, root=self.directory, command=Host(address="0.0.0.0"))
        desired = Operations().desired
        desired["url"] = self.config()["intake_url"]
        runner = SwitchOn(operations, desired)
        self.assertFalse(runner.run())
        self.assertTrue(runner.rollback_ok)

    def test_kernel_firewall_uid_must_match_the_real_service_account(self):
        host = Host()
        host.broker_uid = 9999
        api = Api()
        operations = LocalOperations(self.config(), api, root=self.directory, command=host)
        desired = Operations().desired
        desired["url"] = self.config()["intake_url"]
        runner = SwitchOn(operations, desired)
        self.assertFalse(runner.run())
        self.assertTrue(runner.rollback_ok)
        self.assertFalse(host.nft)
        self.assertNotIn("new", api.values)

    def test_retry_policy_replacement_fails_safely_at_each_process_boundary(self):
        marker = "etc/quarterdeck/wake/firewall.ready"
        baseline_root = self.directory / "baseline"
        (baseline_root / marker).parent.mkdir(parents=True)
        (baseline_root / marker).write_bytes(b"ready\n")
        baseline = Host()
        baseline.nft = True
        operations = LocalOperations(self.config(), Api(), root=baseline_root, command=baseline)
        operations.snapshot()
        operations.install_disabled()
        for index in range(1, len(baseline.calls) + 1):
            with self.subTest(step=index):
                root = self.directory / str(index)
                (root / marker).parent.mkdir(parents=True)
                (root / marker).write_bytes(b"ready\n")
                host = Host()
                host.nft = True
                host.fail_index = index
                api = Api()
                previous = api.objects()
                operations = LocalOperations(self.config(), api, root=root, command=host)
                desired = Operations().desired
                desired["url"] = self.config()["intake_url"]
                runner = SwitchOn(operations, desired)
                self.assertFalse(runner.run())
                self.assertTrue(runner.rollback_ok)
                self.assertEqual(api.objects(), previous)
                host.fail_index = None
                self.assertTrue(runner.run())
                self.assertTrue(runner.rollback())
