import base64
import contextlib
import copy
import io
import json
import subprocess
import sys
import threading
import time
from unittest.mock import patch

from common import Refused
from runner import helper_request
from runner.operations import LocalOperations, Management
from runner.switch import SwitchOn
import runner.__main__ as entry
from management_support import CANARY, COMMAND, ROOT, ManagementFixture
from test_runner import Operations
import test_runner_acceptance as acceptance

POPEN = subprocess.Popen


class Clock:
    def __init__(self):
        self.now = time.monotonic()
        self.waits = []
        self.callbacks = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.now += seconds
        for deadline, callback in list(self.callbacks):
            if deadline <= self.now:
                self.callbacks.remove((deadline, callback))
                callback()


class StatefulFixture(ManagementFixture):
    def setUp(self):
        super().setUp()
        self.state = {}
        self.lock = threading.Lock()
        self.methods = []
        self.reads = []
        self.handlers = []
        self.timers = []
        self.children = []
        self.commit_delay = None
        self.reply_delays = None
        self.corrupt_readback = False
        self.accepted = threading.Event()
        self.committed = threading.Event()
        self.clock = Clock()
        self.before_answer = self.answer
        self.addCleanup(self.close_owned)

    def close_owned(self):
        for timer in self.timers:
            timer.cancel()
            timer.join(timeout=3)
        for process in self.children:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()

    def close_server(self):
        super().close_server()
        for handler in self.handlers:
            handler.join(timeout=20)
            if handler.is_alive():
                raise AssertionError("owned request handler did not stop")

    def answer(self, body):
        self.handlers.append(threading.current_thread())
        self.chunks = None
        self.chunk_delays = []
        if body is None:
            self.payload = b"{}"
            return
        method, arguments, tag = body["methodCalls"][0]
        self.methods.append((method, copy.deepcopy(arguments)))
        if method == "x:WebHook/get":
            with self.lock:
                result = {"list": copy.deepcopy(list(self.state.values()))}
            self.reads.append(self.clock())
            if self.corrupt_readback and self.accepted.is_set():
                self.payload = b"invalid"
                return
        elif "create" in arguments:
            value = dict(copy.deepcopy(arguments["create"]["qd-wake"]), id="new")

            def commit():
                with self.lock:
                    self.state["new"] = value
                self.committed.set()

            if self.commit_delay is None:
                commit()
            elif isinstance(self.commit_delay, tuple):
                self.clock.callbacks.append((self.clock() + self.commit_delay[0], commit))
            else:
                timer = threading.Timer(self.commit_delay, commit)
                timer.start()
                self.timers.append(timer)
            result = {"created": {"qd-wake": {"id": "new"}}}
            self.accepted.set()
        elif "update" in arguments:
            with self.lock:
                for identity, value in arguments["update"].items():
                    self.state[identity].update(value)
            result = {"updated": {identity: None for identity in arguments["update"]}}
        else:
            with self.lock:
                for identity in arguments["destroy"]:
                    self.state.pop(identity)
            result = {"destroyed": arguments["destroy"]}
        self.payload = json.dumps({"methodResponses": [[method, result, tag]]}).encode()
        if self.reply_delays is not None:
            split = max(1, len(self.payload) // 2)
            self.chunks = [self.payload[:split], self.payload[split:]]
            self.chunk_delays = self.reply_delays
            self.reply_delays = None

    def runner(self, command, real_clock=False):
        config = acceptance.RunnerAcceptance.config(self)
        desired = Operations().desired
        desired["url"] = config["intake_url"]
        host = acceptance.Host()
        if real_clock:
            api = Management(command=command)
            operations = LocalOperations(config, api, root=self.root / "host", command=host)
        else:
            api = Management(command=command, clock=self.clock, sleep=self.clock.sleep)
            operations = LocalOperations(config, api, root=self.root / "host", command=host, sleep=self.clock.sleep)
        return SwitchOn(operations, desired), api, host

    def is_create(self, options):
        encoded = options["input"].split(b"\n", 2)[1]
        request = json.loads(base64.b64decode(encoded))
        body = request["body"]
        return isinstance(body, dict) and "create" in body.get("methodCalls", [["", {}, ""]])[0][1]

    def lost_client(self, killed=False):
        failed = False

        def execute(arguments, **options):
            nonlocal failed
            result = self.execute(arguments, **options)
            if not failed and self.is_create(options):
                failed = True
                if killed:
                    return subprocess.CompletedProcess(arguments, -9, b"", CANARY)
                raise subprocess.TimeoutExpired("owned-client", options["timeout"], output=CANARY)
            return result

        return execute

    def owned_child(self, arguments, options, early=False):
        self.assertEqual(arguments, COMMAND)
        self.assertEqual(options["env"], {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"})
        env = dict(options["env"], TMPDIR=str(self.root))
        command = [sys.executable, "-B", str(ROOT / "tests/management_child.py"), str(self.root)]
        process = POPEN(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        self.children.append(process)
        if early:
            process.stdin.write(options["input"])
            process.stdin.close()
            self.assertTrue(self.accepted.wait(timeout=3))
            self.assertIsNone(process.poll())
            raise subprocess.TimeoutExpired("owned-client", options["timeout"], output=CANARY)
        stdout, stderr = process.communicate(options["input"], timeout=options["timeout"])
        self.assertNotIn(CANARY, stdout + stderr)
        return subprocess.CompletedProcess(arguments, process.returncode, stdout, stderr)


class DeadlineTests(StatefulFixture):
    def test_budget_constants_have_required_order_and_margins(self):
        self.assertEqual(getattr(helper_request, "SOCKET_TIMEOUT", 20), 12)
        self.assertEqual(getattr(helper_request, "HELPER_TIMEOUT", 20), 15)
        self.assertEqual(getattr(helper_request, "HOST_TIMEOUT", 20), 20)
        self.assertEqual(getattr(helper_request, "SETTLE_TIME", 0), 3)

    def test_early_timeout_waits_and_reads_twice_before_clean_rollback(self):
        runner, api, host = self.runner(self.lost_client())
        started = self.clock()
        self.assertFalse(runner.run())
        self.assertTrue(runner.rollback_ok)
        self.assertEqual(self.state, {})
        self.assertEqual(host.running, set())
        self.assertGreaterEqual(self.reads[1] - started, 16)
        self.assertGreaterEqual(self.reads[2] - self.reads[1], 3)
        self.assertTrue(any("destroy" in arguments for method, arguments in self.methods))

    def test_killed_client_also_waits_for_two_agreeing_readbacks(self):
        runner, api, host = self.runner(self.lost_client(killed=True))
        started = self.clock()
        self.assertFalse(runner.run())
        self.assertTrue(runner.rollback_ok)
        self.assertGreaterEqual(self.reads[1] - started, 16)
        self.assertGreaterEqual(self.reads[2] - self.reads[1], 3)

    def test_late_commit_between_readbacks_stops_without_rollback(self):
        self.commit_delay = (17,)
        runner, api, host = self.runner(self.lost_client())
        self.assertFalse(runner.run())
        self.assertFalse(runner.rollback_ok)
        self.assertEqual(runner.management_state, "unstable")
        self.assertIn("new", self.state)
        self.assertFalse(any("update" in arguments or "destroy" in arguments for method, arguments in self.methods))
        self.assertNotIn(("standin-mail-server", "restart"), host.calls)
        calls = len(self.calls)
        with self.assertRaises(Refused) as failure:
            api.objects()
        self.assertEqual(str(failure.exception), "4xx")
        self.assertEqual(len(self.calls), calls)

    def test_failed_recovery_readback_stops_without_rollback(self):
        self.corrupt_readback = True
        runner, api, host = self.runner(self.lost_client())
        self.assertFalse(runner.run())
        self.assertFalse(runner.rollback_ok)
        self.assertEqual(runner.management_state, "unverified")
        self.assertFalse(any("update" in arguments or "destroy" in arguments for method, arguments in self.methods))
        self.assertNotIn(("standin-mail-server", "restart"), host.calls)

    def test_final_rollback_verification_repeats_after_same_settle(self):
        api = Management(command=self.execute)
        host = acceptance.Host()
        operations = LocalOperations(acceptance.RunnerAcceptance.config(self), api, root=self.root / "host", command=host, sleep=self.clock.sleep)
        self.clock.callbacks.append((self.clock() + 2, lambda: self.state.update({"late": {"id": "late"}})))
        self.assertFalse(operations.verify_rollback({}))
        self.assertEqual(len(self.reads), 2)
        self.assertGreaterEqual(self.reads[1] - self.reads[0], 3)

    def test_uncertain_update_during_rollback_stops_before_destroy_or_restart(self):
        failed = False

        def execute(arguments, **options):
            nonlocal failed
            result = self.execute(arguments, **options)
            body = json.loads(base64.b64decode(options["input"].split(b"\n", 2)[1]))["body"]
            if not failed and body is not None and "update" in body["methodCalls"][0][1]:
                failed = True
                self.clock.callbacks.append((self.clock() + 17, lambda: self.state["new"].update({"enable": True})))
                raise subprocess.TimeoutExpired("owned-client", 20, output=CANARY)
            return result

        runner, api, host = self.runner(execute)
        runner.previous = {}
        runner.operations.previous = {}
        runner.operations.created = "new"
        value = dict(runner.desired, id="new")
        self.state["new"] = value
        self.assertFalse(runner.rollback())
        self.assertFalse(runner.rollback_ok)
        self.assertEqual(runner.management_state, "unstable")
        self.assertFalse(any("destroy" in arguments for method, arguments in self.methods))
        self.assertNotIn(("standin-mail-server", "restart"), host.calls)
        self.assertFalse(any(call[:2] == ("systemctl", "stop") for call in host.calls))

    def test_cli_reports_fixed_unstable_state_without_raw_management_data(self):
        self.commit_delay = (17,)
        api = Management(command=self.lost_client(), clock=self.clock, sleep=self.clock.sleep)
        host = acceptance.Host()
        config = acceptance.RunnerAcceptance.config(self)
        config["stalwart_inbound_file"] = "/standin/inbound"
        path = self.root / "standin-config.json"
        path.write_text(json.dumps(config))

        def operations(value, management):
            return LocalOperations(value, management, root=self.root / "host", command=host, sleep=self.clock.sleep)

        output = io.StringIO()
        with patch.object(entry, "Management", return_value=api), patch.object(entry, "LocalOperations", side_effect=operations), patch.object(entry, "preflight", return_value=None), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = entry.main(["--config", str(path), "--execute"])
        self.assertEqual(result, 3)
        self.assertIn("QD_WAKE_STATE management=unstable rollback=not-verified", output.getvalue())
        self.assertNotIn(CANARY.decode(), output.getvalue())
        self.assertNotIn(config["intake_url"], output.getvalue())


    def snapshot_timeout(self):
        failed = False

        def execute(arguments, **options):
            nonlocal failed
            result = self.execute(arguments, **options)
            if not failed:
                failed = True
                self.clock.callbacks.append((self.clock() + 17, lambda: self.state.update({"foreign": {"id": "foreign"}})))
                raise subprocess.TimeoutExpired("owned-client", 20, output=CANARY)
            return result

        return execute

    def test_snapshot_uncertainty_reports_state_before_any_host_action(self):
        runner, api, host = self.runner(self.snapshot_timeout())
        self.assertFalse(runner.run())
        self.assertIs(runner.rollback_ok, False)
        self.assertEqual(runner.management_state, "unstable")
        self.assertEqual(host.calls, [])
        self.assertTrue(all(method == "x:WebHook/get" for method, arguments in self.methods))

    def test_manual_rollback_preread_reports_fixed_unstable_state(self):
        api = Management(command=self.snapshot_timeout(), clock=self.clock, sleep=self.clock.sleep)
        host = acceptance.Host()
        config = acceptance.RunnerAcceptance.config(self)
        config["stalwart_inbound_file"] = "/standin/inbound"
        path = self.root / "standin-config.json"
        path.write_text(json.dumps(config))

        def operations(value, management):
            return LocalOperations(value, management, root=self.root / "host", command=host, sleep=self.clock.sleep)

        output = io.StringIO()
        with patch.object(entry, "Management", return_value=api), patch.object(entry, "LocalOperations", side_effect=operations), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = entry.main(["--config", str(path), "--execute", "--rollback"])
        self.assertEqual(result, 3)
        self.assertIn("QD_WAKE_STATE management=unstable rollback=not-verified", output.getvalue())
        self.assertNotIn(CANARY.decode(), output.getvalue())
        self.assertEqual(host.calls, [])


class OwnedDeadlineTests(StatefulFixture):
    def test_expired_absolute_deadline_refuses_late_start_before_http(self):
        frames = []
        def execute(arguments, **options):
            prefix, encoded, remainder = options["input"].split(b"\n", 2)
            request = json.loads(base64.b64decode(encoded))
            frames.append(dict(request))
            request["deadline"] = time.monotonic() - 1
            options["input"] = prefix + b"\n" + base64.b64encode(json.dumps(request).encode()) + b"\n" + remainder
            return self.owned_child(arguments, options)
        with self.assertRaises(Refused):
            Management(command=execute).objects()
        self.assertEqual(len(frames), 1)
        self.assertIn("deadline", frames[0])
        self.assertEqual(self.observed, [])
        self.assertTrue(all(process.poll() is not None for process in self.children))

    def test_answer_just_before_helper_alarm_reaches_host(self):
        self.reply_delays = [11, 3]
        start = time.monotonic()
        self.assertEqual(Management(command=lambda arguments, **options: self.owned_child(arguments, options)).objects(), {})
        elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, 14)
        self.assertLess(elapsed, 16)
        self.assertTrue(all(process.poll() is not None for process in self.children))

    def test_helper_alarm_ends_owned_process_before_host_backstop(self):
        self.reply_delays = [11, 7]
        start = time.monotonic()
        with self.assertRaises(Refused) as failure:
            Management(command=lambda arguments, **options: self.owned_child(arguments, options)).objects()
        elapsed = time.monotonic() - start
        self.assertEqual(str(failure.exception), "4xx")
        self.assertGreaterEqual(elapsed, 14)
        self.assertLess(elapsed, 18)
        self.assertTrue(all(process.poll() is not None for process in self.children))

    def test_independent_server_commit_after_first_readback_is_not_clean_rollback(self):
        self.commit_delay = 17
        failed = False

        def execute(arguments, **options):
            nonlocal failed
            if not failed and self.is_create(options):
                failed = True
                self.reply_delays = [11, 3]
                return self.owned_child(arguments, options, early=True)
            if failed:
                self.assertTrue(all(process.poll() is not None for process in self.children))
            return self.execute(arguments, **options)

        runner, api, host = self.runner(execute, real_clock=True)
        self.clock = time.monotonic
        self.assertFalse(runner.run())
        self.assertFalse(runner.rollback_ok)
        self.assertEqual(runner.management_state, "unstable")
        self.assertTrue(self.committed.is_set())
        self.assertIn("new", self.state)
        self.assertEqual(len(self.reads), 3)
        self.assertGreaterEqual(self.reads[2] - self.reads[1], 3)
        self.assertFalse(any("update" in arguments or "destroy" in arguments for method, arguments in self.methods))
        self.assertNotIn(("standin-mail-server", "restart"), host.calls)
        self.assertTrue(all(process.poll() is not None for process in self.children))
