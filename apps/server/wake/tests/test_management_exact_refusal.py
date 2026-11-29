import base64
import json
import subprocess
import time

from common import Refused
from runner.operations import Management
import test_management_deadlines as fixtures


class ExactRefusalTests(fixtures.StatefulFixture):
    def test_mutating_socket_refusal_waits_and_stops_on_late_commit(self):
        self.commit_delay = 17
        returned = []

        def execute(arguments, **options):
            if self.is_create(options):
                frame = json.loads(base64.b64decode(options["input"].split(b"\n", 2)[1]))
                self.reply_delays = [13, 0]
                result = self.owned_child(arguments, options)
                returned.append((frame["deadline"], result.returncode, result.stdout, result.stderr, time.monotonic()))
                return result
            return self.execute(arguments, **options)

        runner, api, host = self.runner(execute, real_clock=True)
        self.clock = time.monotonic
        self.assertFalse(runner.run())
        self.assertTrue(self.committed.wait(timeout=6))
        self.assertEqual(len(returned), 1)
        deadline, code, stdout, stderr, ended = returned[0]
        self.assertEqual((code, stdout, stderr), (1, b'{"class":"4xx"}\n', b""))
        self.assertLess(ended, deadline)
        self.assertGreaterEqual(self.reads[1], deadline + 1)
        self.assertGreaterEqual(self.reads[2] - self.reads[1], 3)
        self.assertIs(runner.rollback_ok, False)
        self.assertEqual(runner.management_state, "unstable")
        self.assertIn("new", self.state)
        self.assertFalse(any("update" in arguments or "destroy" in arguments for method, arguments in self.methods))
        self.assertNotIn(("standin-mail-server", "restart"), host.calls)
        self.assertTrue(all(process.poll() is not None for process in self.children))

    def test_pre_dispatch_stage_is_an_ordinary_refusal_without_wait(self):
        self.runtime.rename(self.runtime.with_suffix(".absent"))
        returned = []

        def execute(arguments, **options):
            result = self.owned_child(arguments, options)
            returned.append((result.returncode, result.stdout, result.stderr))
            return result

        start = time.monotonic()
        api = Management(command=execute, clock=self.clock, sleep=self.clock.sleep)
        with self.assertRaises(Refused) as failure:
            api.create({"enable": False})
        self.assertEqual(str(failure.exception), "4xx")
        self.assertEqual(returned, [(1, b'{"class":"4xx","stage":"pre-dispatch"}\n', b"")])
        self.assertEqual(self.clock.waits, [])
        self.assertEqual(self.observed, [])
        self.assertLess(time.monotonic() - start, 3)

    def test_reconcile_read_failure_is_unverified_without_nested_recovery(self):
        for kind in ("exit", "timeout"):
            with self.subTest(kind=kind):
                self.clock = fixtures.Clock()
                frames = []

                def execute(arguments, **options):
                    frame = json.loads(base64.b64decode(options["input"].split(b"\n", 2)[1]))
                    frames.append(frame["body"])
                    if self.is_create(options):
                        self.execute(arguments, **options)
                        return subprocess.CompletedProcess(arguments, 1, b'{"class":"4xx"}\n', b"")
                    if kind == "timeout":
                        raise subprocess.TimeoutExpired("owned-read-client", 20)
                    return subprocess.CompletedProcess(arguments, 2, b"", b"")

                api = Management(command=execute, clock=self.clock, sleep=self.clock.sleep)
                with self.assertRaises(Refused) as failure:
                    api.create({"enable": False})
                self.assertEqual(str(failure.exception), "4xx")
                self.assertEqual(getattr(failure.exception, "state", None), "unverified")
                self.assertEqual(len(frames), 2)
                self.assertEqual(frames[1]["methodCalls"][0][0], "x:WebHook/get")
                self.assertEqual(len(self.clock.waits), 1)
                self.assertAlmostEqual(self.clock.waits[0], 16)
                with self.assertRaises(Refused):
                    api.objects()
                self.assertEqual(len(frames), 2)

    def test_read_only_exact_refusals_keep_their_existing_no_wait_behavior(self):
        for operation in ("objects", "health"):
            with self.subTest(operation=operation):
                self.clock = fixtures.Clock()
                calls = []

                def execute(arguments, **options):
                    calls.append(arguments)
                    return subprocess.CompletedProcess(arguments, 1, b'{"class":"4xx"}\n', b"")

                api = Management(command=execute, clock=self.clock, sleep=self.clock.sleep)
                with self.assertRaises(Refused) as failure:
                    getattr(api, operation)()
                self.assertEqual(str(failure.exception), "4xx")
                self.assertEqual(self.clock.waits, [])
                self.assertEqual(len(calls), 1)

    def test_every_set_shape_including_a_batched_set_reconciles_exact_refusal(self):
        shapes = ({"create": {"qd-wake": {"enable": False}}}, {"update": {"one": {"enable": False}}}, {"destroy": ["one"]})
        bodies = [{"methodCalls": [["x:WebHook/set", shape, "wake"]]} for shape in shapes]
        bodies.append({"methodCalls": [["x:WebHook/get", {}, "read"], ["x:WebHook/set", shapes[0], "wake"]]})
        for body in bodies:
            with self.subTest(shape=next(iter(body["methodCalls"][-1][1]))):
                self.clock = fixtures.Clock()
                frames = []

                def execute(arguments, **options):
                    frames.append(json.loads(base64.b64decode(options["input"].split(b"\n", 2)[1]))["body"])
                    if len(frames) == 1:
                        return subprocess.CompletedProcess(arguments, 1, b'{"class":"4xx"}\n', b"")
                    return self.execute(arguments, **options)

                api = Management(command=execute, clock=self.clock, sleep=self.clock.sleep)
                with self.assertRaises(Refused) as failure:
                    api.request("POST", "/jmap/", body)
                self.assertEqual(str(failure.exception), "4xx")
                self.assertEqual(len(frames), 3)
                self.assertTrue(all(frame["methodCalls"][0][0] == "x:WebHook/get" for frame in frames[1:]))
                self.assertEqual(len(self.clock.waits), 2)
                self.assertAlmostEqual(self.clock.waits[0], 16)
                self.assertAlmostEqual(self.clock.waits[1], 3)

    def test_checker_exact_frame_probe_blocks_failed_recovery_read(self):
        methods = []

        def execute(arguments, **options):
            body = json.loads(base64.b64decode(options["input"].split(b"\n", 2)[1]))["body"]
            methods.append(body["methodCalls"][0][0])
            return subprocess.CompletedProcess(arguments, 1, b'{"class":"4xx"}', b"")

        api = Management(command=execute, clock=self.clock, sleep=self.clock.sleep)
        with self.assertRaises(Refused) as failure:
            api.create({"enable": False})
        self.assertEqual(str(failure.exception), "4xx")
        self.assertEqual(getattr(failure.exception, "state", None), "unverified")
        self.assertEqual(methods, ["x:WebHook/set", "x:WebHook/get"])
        self.assertEqual(len(self.clock.waits), 1)
        self.assertAlmostEqual(self.clock.waits[0], 16)
        with self.assertRaises(Refused):
            api.objects()
        self.assertEqual(methods, ["x:WebHook/set", "x:WebHook/get"])
