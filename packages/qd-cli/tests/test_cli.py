import contextlib
import fcntl
import io
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path[:0] = [str(pathlib.Path(__file__).resolve().parent), str(pathlib.Path(__file__).resolve().parents[1])]

import support
from qd_cli import VERSION, cli
from qd_cli.contracts import default_contracts_dir
from qd_cli.envelope import STATE_READ, receipt_envelope, reply_envelope
from qd_cli.procinfo import process_start_time, system_table

HOOK_BUDGET_S = 0.2
NETWORK_MODULES = ("socket", "ssl", "http.client", "urllib.request", "asyncio")
HOOK_EVENTS = ("SessionStart", "PreInvocation", "PostInvocation", "Stop")
LOADER_PATHS = ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH")


class CliCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="qd-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.seat_dir = self.tmp / "seats" / "bot-a"
        self.home = self.tmp / "home"
        start = process_start_time(system_table(), os.getpid())
        assert start is not None
        self.env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.tmp),
            "QD_SEAT": "bot-a",
            "QD_SEAT_DIR": str(self.seat_dir),
            "QD_OWNER_PID": str(os.getpid()),
            "QD_OWNER_START": start,
            **{name: os.environ[name] for name in LOADER_PATHS if name in os.environ},
        }
        self.children: list[subprocess.Popen[str]] = []
        self.addCleanup(self.reap)

    def reap(self) -> None:
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.communicate()

    def qd(self, *args: str, stdin: str = "", env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, "-B", str(support.QD), *args]
        return subprocess.run(command, input=stdin, capture_output=True, text=True, env=env or self.env, check=False)

    def ok(self, *args: str, stdin: str = "") -> dict[str, object]:
        done = self.qd(*args, stdin=stdin)
        self.assertEqual(done.returncode, 0, done.stderr)
        value = json.loads(done.stdout)
        assert isinstance(value, dict)
        return value

    def spawn_arm(self, *args: str) -> subprocess.Popen[str]:
        command = [sys.executable, "-B", str(support.QD), "seat", "arm", "--poll-s", "0.05", *args]
        child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env)
        self.children.append(child)
        return child

    def wait_for(self, predicate: object, what: str) -> None:
        assert callable(predicate)
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail(f"timed out waiting for {what}")

    def status(self) -> dict[str, object]:
        return self.ok("seat", "status")

    def lock(self) -> dict[str, object]:
        lock = self.status()["lock"]
        assert isinstance(lock, dict)
        return lock

    def hook(self, event: str, **payload: object) -> dict[str, object]:
        return self.ok("seat", "hook", event, stdin=json.dumps(payload))


class SeatCommandsTest(CliCase):
    def test_init_status_and_enqueue(self) -> None:
        made = self.ok("seat", "init")
        self.assertEqual(made, {"gen": 0, "seat_dir": str(self.seat_dir), "seat_id": "bot-a"})
        self.assertEqual(
            self.ok("seat", "enqueue", "--kind", "captain_chat", "--id", "m-1", "--text", "hi")["id"], "m-1"
        )
        self.ok("seat", "enqueue", "--kind", "fleet_notice", "--id", "n-1", "--text", "Decision needed", "--urgent")
        status = self.status()
        self.assertEqual(status["spool"], {"invalid": 0, "pending": 2, "total": 2, "urgent": 2})
        self.assertEqual(status["waiter"], "down")
        self.assertEqual(status["owed"], ["m-1"])
        raw = self.qd("seat", "status").stdout
        self.assertEqual(raw, json.dumps(status, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n")

    def test_usage_errors_exit_two_without_touching_a_seat(self) -> None:
        bare = {"PATH": self.env["PATH"], "HOME": str(self.tmp)}
        self.assertEqual(self.qd("seat", "status", env=bare).returncode, 2)
        self.assertEqual(self.qd("seat", "status").returncode, 2)
        self.assertEqual(self.qd("seat", "init", "--seat", "../escape", env=bare).returncode, 2)
        bad = self.qd("seat", "enqueue", "--kind", "captain_chat", "--id", "bad id", "--text", "x")
        self.assertEqual(bad.returncode, 2)
        self.assertEqual(os.listdir(self.seat_dir / "spool"), [])

    def test_seats_root_and_module_entrypoint(self) -> None:
        env = {
            "PATH": self.env["PATH"],
            "QD_SEATS_DIR": str(self.tmp / "root"),
            "PYTHONPATH": str(support.PACKAGE_ROOT),
        }
        done = subprocess.run(
            [sys.executable, "-B", "-m", "qd_cli", "seat", "init", "--seat", "bot-b"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["seat_dir"], str(self.tmp / "root" / "bot-b"))
        self.assertTrue((self.tmp / "root" / "bot-b" / "spool").is_dir())

    def test_grace_bumps_gen_and_reports_restarting(self) -> None:
        self.ok("seat", "init")
        made = self.ok("seat", "grace", "--seconds", "45")
        self.assertEqual(made["gen"], 1)
        graced = self.status()
        self.assertEqual((graced["waiter"], graced["recovery"]), ("restarting", None))
        self.assertEqual(self.ok("seat", "grace", "--clear"), {"gen": 1, "grace": None})
        down = self.status()
        self.assertEqual((down["waiter"], down["recovery"]), ("down", "qd seat arm --seat bot-a"))

    def test_contracts_verify(self) -> None:
        clean = self.qd("contracts", "verify")
        self.assertEqual(clean.returncode, 0, clean.stdout)
        self.assertEqual(clean.stdout, "contracts: 0 problem(s) in 8 contract files\n")
        copy = self.tmp / "contracts"
        shutil.copytree(default_contracts_dir(), copy)
        with (copy / "seat-notice-1.json").open("a", encoding="utf-8") as handle:
            handle.write(" ")
        tampered = self.qd("contracts", "verify", "--dir", str(copy))
        self.assertEqual(tampered.returncode, 1)
        self.assertIn("seat-notice-1.json", tampered.stdout)

    def test_the_seat_env_forwards_a_loader_path_only_when_one_is_set(self) -> None:
        for name in LOADER_PATHS:
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: "/pinned/openssl/lib"}):
                self.setUp()
                self.assertEqual(self.env[name], "/pinned/openssl/lib")
                del os.environ[name]
                self.setUp()
                self.assertNotIn(name, self.env)

    def test_the_launcher_never_writes_bytecode_into_the_checkout(self) -> None:
        copy = self.tmp / "package"
        for name in ("bin", "qd_cli"):
            shutil.copytree(support.PACKAGE_ROOT / name, copy / name, ignore=shutil.ignore_patterns("__pycache__"))
        done = subprocess.run(
            [str(copy / "bin" / "qd"), "--version"],
            capture_output=True,
            text=True,
            env={"PATH": self.env["PATH"]},
            check=False,
        )
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, f"qd {VERSION}\n", ""))
        self.assertEqual(sorted(copy.rglob("__pycache__")), [])


class HookCommandTest(CliCase):
    def transcript(self, reply: dict[str, object]) -> str:
        path = self.tmp / "transcript.jsonl"
        steps = reply.get("injectSteps", [])
        assert isinstance(steps, list)
        with path.open("a", encoding="utf-8") as handle:
            for step in steps:
                content = support.TRANSCRIPT_WRAP.format(text=step["systemMessage"]["systemMessage"])
                row = {"type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "status": "DONE", "content": content}
                handle.write(json.dumps(row) + "\n")
        return str(path)

    def test_a_whole_agy_turn_through_the_real_command(self) -> None:
        self.assertEqual(self.hook("SessionStart"), {})
        self.ok("seat", "enqueue", "--kind", "captain_chat", "--id", "m-1", "--text", "status?")
        self.ok("seat", "enqueue", "--kind", "fleet_notice", "--id", "n-1", "--text", "Decision needed")
        pre = self.hook("PreInvocation", invocationNum=0, transcriptPath=str(self.tmp / "transcript.jsonl"))
        path = self.transcript(pre)
        steps = pre["injectSteps"]
        assert isinstance(steps, list)
        self.assertEqual(len(steps), 2)
        self.assertIn('"id":"m-1"', steps[0]["systemMessage"]["systemMessage"])
        self.assertEqual(self.hook("PostInvocation", invocationNum=0, transcriptPath=path), {})
        self.assertEqual(self.ok("reply", "on", "it")["answers"], ["m-1"])
        stop = self.hook("Stop", terminationReason="NO_TOOL_CALL", continuationActive=False, transcriptPath=path)
        self.assertEqual(stop, {"decision": "continue", "reason": "Start background qd seat arm once before idling."})
        journal = (self.seat_dir / "journal").read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            [line.split(" ")[0] for line in journal],
            ["turn_open", "offer", "offer", "inv_ok", "read", "done", "reply", "answer", "turn_close"],
        )
        status = self.status()
        self.assertEqual(status["owed"], [])
        self.assertEqual(status["outbox"], {"receipts": 1, "replies": 1, "total": 2})
        self.assertEqual(status["owner"]["pid"], os.getpid())
        again = self.hook("Stop", terminationReason="NO_TOOL_CALL", continuationActive=True, transcriptPath=path)
        self.assertEqual(again, {})
        self.assertTrue(self.status()["arm_failed"])

    def test_a_hook_always_answers_one_json_object_and_exits_zero(self) -> None:
        for stdin in ("", "not json", "[1, 2]", '{"invocationNum": "x"}'):
            done = self.qd("seat", "hook", "PreInvocation", stdin=stdin)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIsInstance(json.loads(done.stdout), dict)
        blocked = self.tmp / "file-in-the-way"
        blocked.write_text("", encoding="utf-8")
        broken = self.qd("seat", "hook", "Stop", "--seat-dir", str(blocked / "seat"), stdin="{}")
        self.assertEqual((broken.returncode, broken.stdout), (0, "{}\n"))
        self.assertEqual(self.qd("seat", "hook", "Unknown", stdin="{}").returncode, 2)

    def test_a_contended_seat_answers_empty_inside_the_hook_budget(self) -> None:
        self.hook("SessionStart")
        holder = os.open(self.seat_dir, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, holder)
        fcntl.flock(holder, fcntl.LOCK_EX)
        timings = []
        for event in HOOK_EVENTS:
            started = time.monotonic()
            done = self.qd("seat", "hook", event, stdin='{"invocationNum": 0, "terminationReason": "NO_TOOL_CALL"}')
            timings.append(time.monotonic() - started)
            self.assertEqual((done.returncode, done.stdout), (0, "{}\n"))
            self.assertEqual(done.stderr, f"qd: hook {event} failed: SeatBusyError\n")
        self.assertLess(min(timings), HOOK_BUDGET_S, timings)
        self.assertLess(max(timings), 5 * HOOK_BUDGET_S, timings)
        self.assertEqual(self.status()["gen"], 1)

    def test_the_owner_is_found_by_the_ancestor_walk_past_the_shell(self) -> None:
        env = {name: value for name, value in self.env.items() if not name.startswith("QD_OWNER")}
        script = f"{sys.executable} -B {support.QD} seat hook SessionStart < /dev/null; true"
        done = subprocess.run(["sh", "-c", script], capture_output=True, text=True, env=env, check=False)
        self.assertEqual(done.stdout, "{}\n", done.stderr)
        owner = self.status()["owner"]
        assert isinstance(owner, dict)
        self.assertEqual(owner["pid"], os.getpid())
        self.assertTrue(owner["alive"])

    def test_hooks_stay_under_200_ms_and_load_no_network_module(self) -> None:
        self.hook("SessionStart")
        for number in range(8):
            self.ok("seat", "enqueue", "--kind", "captain_chat", "--id", f"m-{number}", "--text", "x" * 2000)
        timings = []
        for inv in range(5):
            started = time.monotonic()
            self.hook("PreInvocation", invocationNum=inv, transcriptPath=str(self.tmp / "none.jsonl"))
            timings.append(time.monotonic() - started)
        self.assertLess(min(timings), HOOK_BUDGET_S, timings)
        probe = "\n".join(
            (
                "import io, json, sys",
                "from qd_cli.cli import main",
                "for event in sys.argv[1:]:",
                "    sys.stdin = io.StringIO('{}')",
                "    main(['seat', 'hook', event])",
                f"loaded = [name for name in {NETWORK_MODULES!r} if name in sys.modules]",
                "sys.stderr.write(json.dumps(loaded))",
            )
        )
        env = {**self.env, "PYTHONPATH": str(support.PACKAGE_ROOT)}
        done = subprocess.run(
            [sys.executable, "-B", "-c", probe, *HOOK_EVENTS], capture_output=True, text=True, env=env, check=False
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stderr), [])

    def test_a_contended_stop_of_a_zero_tool_turn_is_finished_by_the_armed_waiter_which_then_wakes(self) -> None:
        self.assertEqual(self.hook("SessionStart"), {})
        self.ok("seat", "enqueue", "--kind", "captain_chat", "--id", "m-1", "--text", "status?")
        path = str(self.tmp / "transcript.jsonl")
        self.assertIn("m-1", json.dumps(self.hook("PreInvocation", invocationNum=0, transcriptPath=path)))
        self.assertEqual(self.hook("PostInvocation", invocationNum=0, transcriptPath=path), {})
        waiter = self.spawn_arm()
        self.wait_for(lambda: self.lock()["current_gen"], "the waiter to hold the lock")
        journal = self.seat_dir / "journal"
        before = journal.read_text(encoding="utf-8").splitlines()
        holder = os.open(self.seat_dir, os.O_RDONLY | os.O_DIRECTORY)
        fcntl.flock(holder, fcntl.LOCK_EX)
        try:
            stop = self.qd(
                "seat", "hook", "Stop", stdin=json.dumps({"terminationReason": "NO_TOOL_CALL", "transcriptPath": path})
            )
            self.assertEqual(
                (stop.returncode, stop.stdout, stop.stderr), (0, "{}\n", "qd: hook Stop failed: SeatBusyError\n")
            )
            self.assertEqual(
                [name for name in os.listdir(self.seat_dir) if name.startswith(".")], [".stop-1-t1-1.json"]
            )
            self.assertEqual(journal.read_text(encoding="utf-8").splitlines(), before)
            self.assertIsNone(waiter.poll())
        finally:
            os.close(holder)
        self.assertEqual(waiter.communicate(timeout=10), ("qd: 1 new (1 urgent)\n", ""))
        self.assertEqual(waiter.returncode, 0)
        self.assertEqual(
            journal.read_text(encoding="utf-8").splitlines(),
            [*before, "inv_failed 1 t1-1-i0 unconfirmed", "turn_close 1 t1-1"],
        )
        self.assertEqual([name for name in os.listdir(self.seat_dir) if name.startswith(".")], [])

    def test_the_agy_hook_pack_wires_exactly_the_four_events(self) -> None:
        pack = json.loads((support.PACKAGE_ROOT / "agent-hooks" / "agy" / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(list(pack), ["quarterdeck-seat"])
        self.assertEqual(
            pack["quarterdeck-seat"],
            {event: [{"type": "command", "command": f"qd seat hook {event} --runtime agy"}] for event in HOOK_EVENTS},
        )


class ArmCommandTest(CliCase):
    def setUp(self) -> None:
        super().setUp()
        self.hook("SessionStart")

    def test_one_holder_already_armed_wake_kill_and_rearm(self) -> None:
        first = self.spawn_arm()
        self.wait_for(lambda: self.lock()["current_gen"], "the first waiter to hold the lock")
        second = self.spawn_arm()
        self.assertEqual(second.communicate(timeout=10), ("ALREADY_ARMED\n", ""))
        self.assertEqual(second.returncode, 0)
        self.assertEqual(self.lock()["pid"], first.pid)
        self.assertEqual(self.status()["waiter"], "up")
        self.ok("seat", "enqueue", "--kind", "captain_chat", "--id", "m-1", "--text", "secret body")
        self.assertEqual(first.communicate(timeout=10), ("qd: 1 new (1 urgent)\n", ""))
        self.assertEqual(first.returncode, 0)
        self.assertEqual(self.status()["waiter"], "down")
        self.hook("PreInvocation", invocationNum=0)
        third = self.spawn_arm()
        self.wait_for(lambda: self.lock()["pid"] == third.pid, "the third waiter to hold the lock")
        third.send_signal(signal.SIGKILL)
        third.wait(timeout=10)
        self.wait_for(lambda: not self.lock()["held"], "the kernel to drop the dead holder's lock")
        self.assertEqual(self.status()["waiter"], "down")
        self.assertTrue((self.seat_dir / "waiter.lock").exists())
        fourth = self.spawn_arm()
        self.wait_for(lambda: self.lock()["pid"] == fourth.pid, "the fourth waiter to hold the lock")
        fourth.send_signal(signal.SIGTERM)
        self.assertEqual(fourth.wait(timeout=10), 0)

    def test_two_waiters_raced_ten_milliseconds_apart_leave_one_holder(self) -> None:
        for trial in range(5):
            with self.subTest(trial=trial):
                racers = [self.spawn_arm()]
                time.sleep(0.01)
                racers.append(self.spawn_arm())
                self.wait_for(
                    lambda racers=racers: any(child.poll() is not None for child in racers), "the loser to exit"
                )
                losers = [child for child in racers if child.poll() is not None]
                self.assertEqual(len(losers), 1)
                self.assertEqual(losers[0].communicate(timeout=10), ("ALREADY_ARMED\n", ""))
                holder = next(child for child in racers if child.poll() is None)
                self.assertEqual(self.lock()["pid"], holder.pid)
                holder.send_signal(signal.SIGTERM)
                self.assertEqual(holder.wait(timeout=10), 0)

    def test_a_stale_gen_holder_leaves_and_the_next_waiter_takes_over(self) -> None:
        old = self.spawn_arm()
        self.wait_for(lambda: self.lock()["current_gen"], "the waiter to hold the lock")
        self.ok("seat", "grace", "--seconds", "45")
        fresh = self.spawn_arm()
        self.assertEqual(old.communicate(timeout=10), ("", ""))
        self.assertEqual(old.returncode, 0)
        self.wait_for(lambda: self.lock()["pid"] == fresh.pid and self.lock()["current_gen"], "the takeover")
        self.assertEqual(self.lock()["gen"], 2)

    def test_arm_rebinds_a_dead_recorded_owner_to_the_live_runtime_and_stays_armed(self) -> None:
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait(timeout=10)
        dead = {"pid": gone.pid, "runtime": "agy", "start_time": "0"}
        (self.seat_dir / "owner").write_text(json.dumps(dead) + "\n", encoding="utf-8")
        self.assertFalse(self.status()["owner"]["alive"])
        waiter = self.spawn_arm()
        self.wait_for(lambda: self.lock()["current_gen"], "the waiter to hold the lock")
        status = self.status()
        self.assertEqual((status["owner"]["pid"], status["owner"]["alive"]), (os.getpid(), True))
        self.assertEqual((status["gen"], status["lock"]["gen"], status["waiter"]), (2, 2, "up"))
        time.sleep(0.3)
        self.assertIsNone(waiter.poll())
        waiter.send_signal(signal.SIGTERM)
        self.assertEqual(waiter.communicate(timeout=10), ("", ""))
        self.assertEqual(waiter.returncode, 0)

    def test_arm_with_no_live_runtime_owner_prints_owner_stale_and_exits_two(self) -> None:
        for name in (signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, name, signal.getsignal(name))
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, self.env, clear=True),
            mock.patch.object(cli, "system_table", return_value=support.FakeTable()),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = cli.main(["seat", "arm", "--poll-s", "0.05"])
        self.assertEqual((code, out.getvalue(), err.getvalue()), (2, "", "OWNER_STALE\n"))
        status = self.status()
        self.assertEqual((status["gen"], status["lock"]["held"], status["waiter"]), (1, False, "down"))

    def test_the_directory_home_store_round_trip(self) -> None:
        for folder in ("to-seat", "from-seat"):
            (self.home / folder).mkdir(parents=True)
        waiter = self.spawn_arm("--home-dir", str(self.home))
        self.wait_for(lambda: self.lock()["current_gen"], "the waiter to hold the lock")
        message = {
            "format": "seat-chat/1",
            "id": "m-1",
            "kind": "captain_chat",
            "sender": "captain",
            "sent_at_unix": 1,
            "text": "from the web",
        }
        (self.home / "to-seat" / ".tmp-1").write_text(json.dumps(message), encoding="utf-8")
        (self.home / "to-seat" / ".tmp-1").rename(self.home / "to-seat" / "1-1-a.json")
        self.assertEqual(waiter.communicate(timeout=10), ("qd: 1 new (1 urgent)\n", ""))
        sent = [json.loads(path.read_text(encoding="utf-8")) for path in (self.home / "from-seat").glob("*.json")]
        self.assertEqual(
            [(item["kind"], item["state"], item["msg_id"]) for item in sent], [("receipt", "delivered", "m-1")]
        )
        answer = self.ok("reply", "--to", "m-1", "--home-dir", str(self.home), "-", stdin="**done**")
        self.assertEqual((answer["answers"], answer["flushed"]), (["m-1"], True))
        replies = [
            json.loads(path.read_text(encoding="utf-8"))
            for path in (self.home / "from-seat").glob("*.json")
            if '"kind":"reply"' in path.read_text(encoding="utf-8")
        ]
        self.assertEqual([(item["body"], item["answers"]) for item in replies], [("**done**", ["m-1"])])
        self.assertEqual(self.ok("owed"), {"owed": []})

    def test_read_command_marks_and_reports_missing_ids(self) -> None:
        self.ok("seat", "enqueue", "--kind", "captain_chat", "--id", "m-1", "--text", "x")
        self.ok("seat", "enqueue", "--kind", "fleet_notice", "--id", "n-1", "--text", "x")
        done = self.qd("read", "m-1,n-1", "m-9")
        self.assertEqual(done.returncode, 1)
        self.assertEqual(json.loads(done.stdout), {"flushed": False, "missing": ["m-9"], "read": ["m-1", "n-1"]})
        self.assertEqual(self.ok("owed"), {"owed": ["m-1"]})
        self.assertEqual(self.status()["spool"]["total"], 1)
        self.assertEqual(self.status()["outbox"], {"receipts": 1, "replies": 0, "total": 1})

    def test_read_command_flushes_its_receipt_inline_when_the_home_store_is_reachable(self) -> None:
        (self.home / "from-seat").mkdir(parents=True)
        self.ok("seat", "enqueue", "--kind", "captain_chat", "--id", "m-1", "--text", "x")
        done = self.ok("read", "m-1", "--home-dir", str(self.home))
        self.assertEqual(done, {"flushed": True, "missing": [], "read": ["m-1"]})
        sent = [json.loads(path.read_text(encoding="utf-8")) for path in (self.home / "from-seat").glob("*.json")]
        self.assertEqual([(item["kind"], item["state"], item["msg_id"]) for item in sent], [("receipt", "read", "m-1")])
        self.assertEqual(self.status()["outbox"], {"receipts": 0, "replies": 0, "total": 0})

    def test_reply_to_an_id_that_never_arrived_exits_two_and_the_chat_that_arrives_later_is_delivered(self) -> None:
        for folder in ("to-seat", "from-seat"):
            (self.home / folder).mkdir(parents=True)
        refused = self.qd("reply", "--to", "m-never-arrived", "too early")
        self.assertEqual((refused.returncode, refused.stdout), (2, ""))
        self.assertIn("unknown_chat_id: m-never-arrived", refused.stderr)
        self.assertEqual(self.status()["outbox"], {"receipts": 0, "replies": 0, "total": 0})
        journal = self.seat_dir / "journal"
        self.assertEqual(journal.read_text(encoding="utf-8") if journal.exists() else "", "")
        message = {
            "format": "seat-chat/1",
            "id": "m-never-arrived",
            "kind": "captain_chat",
            "sender": "captain",
            "sent_at_unix": 1,
            "text": "here now",
        }
        (self.home / "to-seat" / "1-1-a.json").write_text(json.dumps(message), encoding="utf-8")
        waiter = self.spawn_arm("--home-dir", str(self.home))
        self.assertEqual(waiter.communicate(timeout=10), ("qd: 1 new (1 urgent)\n", ""))
        self.assertEqual(self.ok("owed"), {"owed": ["m-never-arrived"]})
        offered = json.dumps(self.hook("PreInvocation", invocationNum=0))
        self.assertIn("m-never-arrived", offered)
        self.assertIn("here now", offered)

    def test_two_offline_replies_that_share_a_client_id_never_clear_the_second_debt(self) -> None:
        self.ok("seat", "enqueue", "--kind", "captain_chat", "--id", "m-1", "--text", "x")
        self.ok("seat", "enqueue", "--kind", "captain_chat", "--id", "m-2", "--text", "y")
        first = self.ok("reply", "--client-id", "c-shared", "--to", "m-1", "first answer")
        self.assertEqual(first, {"answers": ["m-1"], "client_id": "c-shared", "flushed": False})
        journal_after_first = (self.seat_dir / "journal").read_text(encoding="utf-8")
        for other in (
            ("--to", "m-2", "second answer"),
            ("--to", "m-1", "second answer"),
            ("--to", "m-2", "first answer"),
        ):
            with self.subTest(other=other):
                second = self.qd("reply", "--client-id", "c-shared", *other)
                self.assertEqual((second.returncode, second.stdout), (2, ""))
                self.assertIn("client_id_conflict", second.stderr)
        self.assertEqual((self.seat_dir / "journal").read_text(encoding="utf-8"), journal_after_first)
        self.assertEqual(self.ok("owed"), {"owed": ["m-2"]})
        self.assertEqual(self.status()["outbox"], {"receipts": 0, "replies": 1, "total": 1})
        self.assertEqual(self.ok("reply", "--client-id", "c-shared", "--to", "m-1", "first answer"), first)
        self.assertEqual(self.status()["outbox"], {"receipts": 0, "replies": 1, "total": 1})
        (self.home / "from-seat").mkdir(parents=True)
        replayed = self.ok("reply", "--client-id", "c-shared", "--home-dir", str(self.home), "first answer")
        self.assertEqual(replayed, {"answers": ["m-1"], "client_id": "c-shared", "flushed": True})
        sent = [json.loads(path.read_text(encoding="utf-8")) for path in (self.home / "from-seat").glob("*.json")]
        self.assertEqual([(item["body"], item["answers"]) for item in sent], [("first answer", ["m-1"])])
        self.assertEqual(self.ok("owed"), {"owed": ["m-2"]})
        again = self.ok("reply", "--client-id", "c-shared", "--to", "m-1", "--home-dir", str(self.home), "first answer")
        self.assertEqual(again, replayed)
        self.assertEqual(len(list((self.home / "from-seat").glob("*.json"))), 1)

    def test_a_reply_body_that_is_empty_or_not_well_formed_text_exits_two_and_writes_nothing(self) -> None:
        self.ok("seat", "enqueue", "--kind", "captain_chat", "--id", "m-1", "--text", "x")
        for body in ("", b"\xff"):
            with self.subTest(body=body):
                command = [sys.executable, "-B", str(support.QD), "reply", "--to", "m-1", body]
                done = subprocess.run(command, capture_output=True, env=self.env, check=False)
                self.assertEqual((done.returncode, done.stdout), (2, b""))
                self.assertIn(b"qd: the reply needs a non-empty body of well-formed text", done.stderr)
        self.assertEqual(self.ok("owed"), {"owed": ["m-1"]})
        self.assertEqual(self.status()["outbox"]["total"], 0)

    def test_a_spool_envelope_with_a_lone_surrogate_is_counted_invalid_and_never_stops_a_hook(self) -> None:
        self.ok("seat", "init")
        poison = (
            '{"format":"seat-chat/1","id":"m-poison","kind":"captain_chat",'
            '"sender":"captain","sent_at_unix":1,"text":"cut \\ud83d here"}'
        )
        (self.seat_dir / "spool" / "1-1-poison.json").write_text(poison, encoding="ascii")
        self.ok("seat", "enqueue", "--kind", "captain_chat", "--id", "m-good", "--text", "gr\u00fc\u00dfe \U0001f6a2")
        done = self.qd(
            "seat", "hook", "PreInvocation", stdin=json.dumps({"invocationNum": 0, "transcriptPath": "\udcff"})
        )
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        unreadable = self.qd("seat", "hook", "PostInvocation", stdin='{"invocationNum":0,"transcriptPath":"\\ud800"}')
        self.assertEqual((unreadable.returncode, unreadable.stdout, unreadable.stderr), (0, "{}\n", ""))
        self.assertTrue(done.stdout.isascii(), done.stdout)
        offered = json.loads(done.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("m-good", offered)
        self.assertIn("gr\u00fc\u00dfe \U0001f6a2", offered)
        self.assertNotIn("m-poison", offered)
        self.assertEqual(self.status()["spool"], {"invalid": 1, "pending": 0, "total": 1, "urgent": 0})
        self.assertEqual(self.ok("owed"), {"owed": ["m-good"]})

    def test_a_reply_for_another_seat_in_the_outbox_never_clears_this_seats_debt(self) -> None:
        self.ok("seat", "enqueue", "--kind", "captain_chat", "--id", "m-1", "--text", "x")
        foreign = reply_envelope("not mine", "c1", ["m-1"], "bot-b", 1, 1)
        (self.seat_dir / "outbox" / "1-1-foreign.json").write_text(json.dumps(foreign), encoding="utf-8")
        journal = self.seat_dir / "journal"
        before = journal.read_bytes() if journal.exists() else b""
        spooled = sorted(os.listdir(self.seat_dir / "spool"))
        self.assertEqual(self.ok("owed"), {"owed": ["m-1"]})
        status = self.status()
        self.assertEqual(status["owed"], ["m-1"])
        self.assertEqual(status["outbox"], {"receipts": 0, "replies": 0, "total": 0})
        self.assertEqual(journal.read_bytes() if journal.exists() else b"", before)
        self.assertEqual(sorted(os.listdir(self.seat_dir / "spool")), spooled)
        self.assertIn("m-1", json.dumps(self.hook("PreInvocation", invocationNum=0)))
        self.assertNotIn("answer", (self.seat_dir / "journal").read_text(encoding="utf-8"))
        self.assertEqual(self.ok("owed"), {"owed": ["m-1"]})
        self.assertEqual(sorted(os.listdir(self.seat_dir / "spool")), spooled)

    def test_envelopes_for_another_seat_in_the_outbox_are_never_sent_to_the_home_store(self) -> None:
        (self.home / "from-seat").mkdir(parents=True)
        self.ok("seat", "enqueue", "--kind", "captain_chat", "--id", "m-1", "--text", "x")
        planted = {
            "1-1-receipt.json": receipt_envelope(STATE_READ, "m-1", "bot-b", 1, 1),
            "1-2-reply.json": reply_envelope("not mine", "c1", ["m-1"], "bot-b", 1, 1),
        }
        for name, envelope in planted.items():
            (self.seat_dir / "outbox" / name).write_text(json.dumps(envelope), encoding="utf-8")
        marked = self.ok("read", "m-1", "--home-dir", str(self.home))
        self.assertEqual(marked, {"flushed": True, "missing": [], "read": ["m-1"]})
        answer = self.ok("reply", "--client-id", "c1", "--to", "m-1", "--home-dir", str(self.home), "mine")
        self.assertEqual(answer, {"answers": ["m-1"], "client_id": "c1", "flushed": True})
        sent = [json.loads(path.read_text(encoding="utf-8")) for path in (self.home / "from-seat").glob("*.json")]
        self.assertEqual(
            sorted((item["id"], item["seat_id"]) for item in sent),
            [("receipt-read-m-1", "bot-a"), ("reply-c1", "bot-a")],
        )
        self.assertEqual(sorted(os.listdir(self.seat_dir / "outbox")), sorted(planted))


if __name__ == "__main__":
    unittest.main()
