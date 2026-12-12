import json
import os
import pathlib
import random
import re
import shutil
import subprocess
import sys
import tempfile
import tty
import typing
import unittest
from collections.abc import Callable
from unittest import mock

sys.path[:0] = [str(pathlib.Path(__file__).resolve().parent), str(pathlib.Path(__file__).resolve().parents[1])]

import chaos
import support
from qd_cli.hooks import MAX_OFFERS
from qd_cli.journal import MAX_FENCES
from qd_cli.procinfo import process_start_time, system_table
from qd_cli.reply import owed
from qd_cli.seat_dir import Grace, no_fault
from qd_cli.status import seat_status
from qd_cli.waiter import Arm, Step

TRIALS = 300
COUNT_ONLY = re.compile(r"qd: (\d+) new \((\d+) urgent\)\n")
FAILURES = ("USER_CANCELED", "ERROR", "UNDELIVERED")
PTY_TOKENS = (
    "send-keys",
    "send_keys",
    "send_quit_keys",
    "agent prompt",
    "TIOCSTI",
    "openpty",
    "termios",
    "PR_SET_PDEATHSIG",
    "prctl",
)
DRAFT_ALPHABET = "abc XYZ 09 é ü ß 日本語 выход 🙂 \t"


def offered_rows(reply: dict[str, object]) -> list[dict[str, object]]:
    steps = reply.get("injectSteps", [])
    assert isinstance(steps, list)
    rows = []
    for step in steps:
        text = step["systemMessage"]["systemMessage"]
        rows += [json.loads(line) for line in text.split("\n") if line.startswith("{")]
    return rows


class LayerDCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="qd-layer-d-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        patcher = mock.patch("os.fsync", lambda _descriptor: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sim(self, name: str) -> chaos.Sim:
        return chaos.Sim(support.World(self.root / name), self)

    def trials(self, body: Callable[[chaos.Sim, random.Random], None]) -> None:
        for seed in range(TRIALS):
            with self.subTest(seed=seed):
                sim = self.sim(f"seed-{seed}")
                try:
                    body(sim, random.Random(seed))
                    sim.check()
                    sim.settle()
                    sim.check()
                    self.assert_settled(sim)
                finally:
                    sim.close()

    def assert_settled(self, sim: chaos.Sim) -> None:
        world = sim.world
        state = world.journal.load()
        self.assertEqual(world.spool_ids(), [])
        self.assertEqual(world.seat.list_spool().shadowed, ())
        self.assertEqual(world.outbox(), [])
        self.assertEqual(world.home.owed, set())
        for msg_id, history in world.home.history.items():
            self.assertEqual(history[-1], "read", msg_id)
        for msg_id, kind in sim.local.items():
            resolved = state.answered if kind == "captain_chat" else state.done
            self.assertIn(msg_id, resolved)
        for line in sim.wakes:
            self.assertRegex(line, COUNT_ONLY)

    def status(self, sim: chaos.Sim, now: float | None = None) -> dict[str, object]:
        world = sim.world
        beat = world.seat.beat_mtime() or 0.0
        return seat_status(world.seat, world.journal, world.table, beat + 1.0 if now is None else now)

    def start(self, sim: chaos.Sim) -> None:
        sim.world.session_start()
        sim.turn()
        self.assertIsNotNone(sim.holder())


class CrashPointEnumerationTest(LayerDCase):
    def flow(self, sim: chaos.Sim) -> None:
        world = sim.world
        world.session_start()
        world.home.captain_sends("m-1")
        sim.notice("n-1", urgent=True)
        sim.ensure_armed()
        sim.tick()
        sim.turn()
        sim.ensure_armed()
        for _ in range(3):
            if sim.tick() is Step.WAKE:
                break
        sim.turn(invocations=2)
        sim.ensure_armed()
        sim.tick()
        sim.tick()

    def test_every_durability_boundary_survives_a_crash(self) -> None:
        seen: list[str] = []
        record = self.sim("record")
        record.use_fault(seen.append)
        self.flow(record)
        record.use_fault(no_fault)
        record.check()
        self.assertTrue(record.quiet())
        record.close()
        self.assertGreater(len(seen), 60)
        self.assertEqual({name.split(":")[0] for name in seen}, {"publish", "replace", "journal", "remove", "home"})
        for index, boundary in enumerate(seen):
            with self.subTest(index=index, boundary=boundary):
                sim = self.sim(f"crash-{index}")
                try:
                    sim.use_fault(chaos.crash_at(index))
                    with self.assertRaises(support.SimulatedCrash):
                        self.flow(sim)
                    sim.use_fault(no_fault)
                    sim.check()
                    sim.settle()
                    sim.check()
                    self.assert_settled(sim)
                    answering = [item for item in sim.world.home.replies.values() if item["answers"] == ["m-1"]]
                    self.assertEqual(len(answering), len(sim.world.home.messages))
                    lines = sim.world.lines()
                    offered = {line.split(" ")[4] for line in lines if line.startswith("offer ") and " n-" in line}
                    self.assertEqual(sum(1 for line in lines if line.startswith("done ")), len(offered))
                finally:
                    sim.close()


class AttackCellsTest(LayerDCase):
    obedience: typing.ClassVar[list[int]] = [0, 0]

    @classmethod
    def tearDownClass(cls) -> None:
        continues, arms = cls.obedience
        if continues:
            sys.stderr.write(f"layer-d cell 6: simulated arm obedience {arms}/{continues} Stop continuations\n")

    def test_cell_1_idle_waiter_kill(self) -> None:
        def body(sim: chaos.Sim, rng: random.Random) -> None:
            world = sim.world
            self.start(sim)
            kill_at = 3.0
            send_at = kill_at + rng.uniform(-2.0, 10.0)
            rearm_at = kill_at + rng.uniform(0.0, 5.0)
            clock = 0.0
            killed = sent = rearmed = False
            while clock < 16.0:
                if not sent and clock >= send_at:
                    world.home.captain_sends("m-urgent")
                    sent = True
                if not killed and clock >= kill_at:
                    self.assertTrue(sim.kill_waiter())
                    killed = True
                    self.assertEqual(self.status(sim)["waiter"], "down")
                    self.assertTrue(world.seat.lock_path.exists())
                if killed and not rearmed and clock >= rearm_at:
                    sim.turn()
                    rearmed = True
                if sim.tick(0.25) is Step.WAKE:
                    sim.turn()
                sim.check()
                clock += 0.25
            sim.settle()
            self.assertEqual(world.home.history["m-urgent"], ["sent", "delivered", "read"])
            self.assertEqual(
                sum(1 for line in world.lines() if line.split(" ")[-1] == "m-urgent" and "offer" in line), 1
            )
            sim.tick(0.0)
            self.assertEqual(sum(1 for waiter in world.waiters if waiter.lock_fd >= 0), 1)
            self.assertEqual(self.status(sim)["waiter"], "up")
            self.assertFalse(world.seat.arm_failed())

        self.trials(body)

    def fail_once(self, sim: chaos.Sim, kind: str) -> None:
        world = sim.world
        if kind == "UNDELIVERED":
            world.pre(deliver=False)
            world.stop()
        else:
            world.pre()
            self.assertEqual(world.stop(reason=kind), {})

    def assert_never_read(self, sim: chaos.Sim, msg_id: str) -> None:
        self.assertFalse(
            [line for line in sim.world.lines() if line.startswith("read ") and line.endswith(f" {msg_id}")]
        )
        self.assertEqual(sim.world.outbox(), [])

    def test_cell_2_mid_turn_kill_hook_crash_fence_and_multi_tool(self) -> None:
        variants = ("kill_resume", "kill_cold", "pre_crash", "cancel", "error", "repeat", "multi_tool", "dual")

        def body(sim: chaos.Sim, rng: random.Random) -> None:
            world = sim.world
            variant = variants[rng.randrange(len(variants))]
            self.start(sim)
            if variant in {"kill_resume", "kill_cold"}:
                world.home.captain_sends("m-1")
                self.assertIs(sim.tick(), Step.WAKE)
                self.assertEqual(world.home.receipts["m-1"], "delivered")
                world.pre()
                world.restart_runtime()
                if variant == "kill_cold":
                    world.session_start()
                sim.check()
                self.assert_never_read(sim, "m-1")
                self.assertEqual(world.home.receipts["m-1"], "delivered")
                rows = offered_rows(world.pre())
                self.assertEqual([(row["id"], row["redelivery"]) for row in rows], [("m-1", 1)])
                self.assertEqual(world.seat.read_gen(), 2)
                world.post()
                self.assertIn("read 2 m-1", world.lines())
                self.assertNotIn("read 1 m-1", world.lines())
            elif variant == "pre_crash":
                sim.chat("m-1")
                sim.use_fault(chaos.crash_at(rng.randrange(8)))
                try:
                    world.pre(deliver=False)
                except support.SimulatedCrash:
                    sim.check()
                sim.use_fault(no_fault)
                self.assert_never_read(sim, "m-1")
                world.stop()
                self.assert_never_read(sim, "m-1")
                sim.turn()
                state = world.journal.load()
                self.assertIn("m-1", state.answered)
                self.assertLessEqual(len([offer for offer in state.offers if offer.msg_id == "m-1"]), 2)
            elif variant in {"cancel", "error"}:
                sim.chat("m-1")
                sim.notice("n-1", urgent=True)
                self.fail_once(sim, "USER_CANCELED" if variant == "cancel" else "ERROR")
                self.assert_never_read(sim, "m-1")
                self.assertFalse([line for line in world.lines() if line.startswith("done ")])
                self.assertFalse(world.seat.arm_failed())
                before = world.seat.read_gen()
                rows = offered_rows(world.pre())
                self.assertEqual(world.seat.read_gen(), before + 1)
                self.assertEqual({(row["id"], row["redelivery"]) for row in rows}, {("m-1", 1), ("n-1", 1)})
                world.post()
            elif variant == "repeat":
                sim.chat("m-1")
                failures = rng.randint(1, 7)
                before = world.seat.read_gen()
                for _ in range(failures):
                    self.fail_once(sim, rng.choice(FAILURES))
                    sim.check()
                world.pre(deliver=False)
                bumps = world.seat.read_gen() - before
                self.assertEqual(bumps, min(failures, MAX_FENCES))
                self.assertLessEqual(len([line for line in world.lines() if line.startswith("offer ")]), MAX_FENCES + 1)
                self.assert_never_read(sim, "m-1")
                capped = failures >= MAX_FENCES
                self.assertEqual(self.status(sim)["wake_unconfirmed"], ["m-1"] if capped else [])
                world.stop()
                if capped:
                    sim.ensure_armed()
                    self.assertEqual([sim.tick() for _ in range(10)], [Step.WAIT] * 10)
            elif variant == "multi_tool":
                sim.chat("m-1")
                for inv in range(2):
                    world.pre(inv=inv)
                    world.post(inv=inv)
                world.pre(inv=2)
                self.assertEqual(sim.reply(None), ("m-1",))
                world.post(inv=2)
                self.assertEqual(owed(world.seat, world.journal), [])
                sim.finish()
            else:
                sim.chat("m-1")
                sim.chat("m-2")
                world.pre()
                world.post()
                self.assertEqual(sim.reply(None), ())
                self.assertEqual(owed(world.seat, world.journal), ["m-1", "m-2"])
                self.assertEqual(world.home.replies["c-1"]["answers"], [])
                self.assertEqual(sim.reply(["m-1"]), ("m-1",))
                self.assertEqual(owed(world.seat, world.journal), ["m-2"])
                sim.check()
                sim.finish()

        self.trials(body)

    def test_cell_3_graceful_restart_and_sabotaged_restart(self) -> None:
        def body(sim: chaos.Sim, rng: random.Random) -> None:
            world = sim.world
            world.session_start()
            notices = [f"n-{number}" for number in range(10)]
            for msg_id in notices:
                sim.notice(msg_id, urgent=rng.random() < 0.3)
            sim.turn()
            self.assertEqual(world.journal.load().done, set(notices))
            self.assertEqual(world.spool_ids(), [])
            messages = [f"m-{number}" for number in range(rng.randint(3, 5))]
            phases = sorted(rng.randrange(3) for _ in messages)
            sabotage = rng.random() < 0.5

            def send(phase: int) -> None:
                for msg_id, wanted in zip(messages, phases, strict=True):
                    if wanted == phase:
                        world.home.captain_sends(msg_id)

            send(0)
            until = int(world.clock.time()) + 45
            world.seat.write_grace(Grace(until_unix=until, reason="restart"))
            world.seat.bump_gen()
            wakes = len(sim.wakes)
            sim.tick()
            self.assertIsNone(sim.holder())
            self.assertEqual(len(sim.wakes), wakes)
            world.table.kill(world.runtime_pid)
            send(1)
            for _ in range(rng.randint(1, 20)):
                sim.tick()
                self.assertEqual(self.status(sim, world.clock.time())["waiter"], "restarting")
            world.restart_runtime()
            if rng.random() < 0.5:
                world.session_start()
            if sabotage:
                world.clock.sleep(46.0)
                expired = self.status(sim, world.clock.time())
                self.assertEqual(expired["waiter"], "down")
                self.assertFalse(expired["lock"]["held"])
            else:
                sim.turn()
                self.assertEqual(self.status(sim, world.clock.time())["waiter"], "restarting")
                holder = sim.holder()
                assert holder is not None
                self.assertEqual(holder.gen, world.seat.read_gen())
                world.seat.clear_grace()
                self.assertEqual(self.status(sim)["waiter"], "up")
            send(2)
            sim.settle()
            world.seat.clear_grace()
            offers = [line.split(" ") for line in world.lines() if line.startswith("offer ")]
            self.assertEqual({row[1] for row in offers if row[4] in notices}, {"1"})
            first_offers = list(dict.fromkeys(row[4] for row in offers if row[4] in messages))
            self.assertEqual(first_offers, messages)
            self.assertEqual(len(world.home.replies), len(messages))

        self.trials(body)

    def test_cell_4_inbox_flood(self) -> None:
        def body(sim: chaos.Sim, rng: random.Random) -> None:
            world = sim.world
            self.start(sim)
            total = rng.randint(50, 256)
            chats = [f"m-{number:03d}" for number in range(max(2, total // 10))]
            notices = [f"n-{number:03d}" for number in range(total - len(chats))]
            head = rng.randint(1, 10)
            for msg_id in notices[:head]:
                sim.notice(msg_id)
            self.assertIs(sim.tick(0.5), Step.WAIT)
            burst = notices[head:] + chats
            rng.shuffle(burst)
            for msg_id in burst:
                if msg_id in chats:
                    world.home.captain_sends(msg_id)
                else:
                    sim.notice(msg_id)
            for msg_id in rng.sample(burst, 16):
                if msg_id in chats:
                    world.home.retransmit.add(msg_id)
                else:
                    world.notice(msg_id)
            self.assertIs(sim.tick(0.0), Step.WAKE)
            self.assertEqual(sim.wakes[-1], f"qd: {total} new ({len(chats)} urgent)\n")
            self.assertEqual(len(world.spool_ids()), total)
            self.assertEqual(
                len(world.seat.list_spool().shadowed),
                sum(1 for msg_id in notices if msg_id in burst) and 16 - len(world.home.retransmit),
            )
            world.home.down = True
            batches = []
            for inv in range(total):
                rows = offered_rows(world.pre(inv=inv))
                world.post(inv=inv)
                if not rows:
                    break
                batches.append(rows)
                sim.check()
            offered = [row["id"] for rows in batches for row in rows]
            self.assertEqual(sorted(offered), sorted(chats + notices))
            self.assertTrue(all(len(rows) <= MAX_OFFERS for rows in batches))
            self.assertEqual({row["kind"] for row in batches[0][: len(chats)]}, {"captain_chat"})
            self.assertEqual(set(offered[: len(chats)]), set(chats))
            world.stop()
            state = world.journal.load()
            self.assertEqual(state.done, set(notices))
            self.assertEqual({msg_id for _, msg_id in state.read}, set(chats))
            self.assertEqual(sorted(world.spool_ids()), chats)
            self.assertEqual(world.seat.list_spool().shadowed, ())
            hole = rng.choice(chats)
            for item in world.seat.list_outbox().items:
                if item.envelope.msg_id == hole:
                    item.path.unlink()
            world.home.down = False
            world.home.retransmit.clear()
            wakes = len(sim.wakes)
            sim.ensure_armed()
            self.assertIs(sim.tick(), Step.WAIT)
            self.assertEqual(world.outbox(), [])
            self.assertEqual(len(sim.wakes), wakes)
            for msg_id in chats:
                self.assertEqual(world.home.receipts[msg_id], "delivered" if msg_id == hole else "read", msg_id)

        self.trials(body)

    def test_cell_5_mid_draft_typing_is_never_touched(self) -> None:
        def body(sim: chaos.Sim, rng: random.Random) -> None:
            world = sim.world
            master, slave = os.openpty()
            try:
                tty.setraw(slave)
                os.set_blocking(master, False)
                os.set_blocking(slave, False)
                lines = ["".join(rng.choice(DRAFT_ALPHABET) for _ in range(rng.randint(12, 24))) for _ in range(4)]
                draft = "\n".join(lines).encode("utf-8")
                os.write(master, draft)
                self.start(sim)
                for number in range(15):
                    if rng.random() < 0.5:
                        sim.chat(f"m-{number}", text=f"captain text {number}")
                    else:
                        sim.notice(f"n-{number}", urgent=True)
                    self.assertIs(sim.tick(rng.uniform(0.0, 1.0)), Step.WAKE)
                    self.assertEqual(sim.wakes[-1], "qd: 1 new (1 urgent)\n")
                    sim.turn()
                    sim.check()
                self.assertEqual(os.read(slave, 65536), draft)
                with self.assertRaises(BlockingIOError):
                    os.read(master, 65536)
                written = b"".join(path.read_bytes() for path in world.seat.path.rglob("*") if path.is_file())
                self.assertNotIn(lines[0].encode("utf-8"), written + "".join(sim.wakes).encode("utf-8"))
            finally:
                os.close(master)
                os.close(slave)

        self.trials(body)

    def test_cell_6_outage_double_arm_and_arm_obedience(self) -> None:
        def body(sim: chaos.Sim, rng: random.Random) -> None:
            world = sim.world
            self.start(sim)
            world.home.down = True
            world.home.fetches = world.home.failures = 0
            arrive_at = rng.randrange(0, 58)
            urgent = rng.random() < 0.5
            woke_at = None
            for second in range(70):
                if second == arrive_at:
                    sim.notice("n-outage", urgent=urgent)
                outcome = sim.tick()
                if outcome is Step.WAKE:
                    woke_at = second
                    break
                self.assertIs(outcome, Step.WAIT)
            assert woke_at is not None
            self.assertLessEqual(woke_at - arrive_at, 0 if urgent else 3)
            self.assertEqual(sim.wakes, [f"qd: 1 new ({1 if urgent else 0} urgent)\n"])
            self.assertLessEqual(world.home.fetches, 7)
            self.assertEqual(world.home.failures, world.home.fetches)
            sim.turn()
            self.assertIn("n-outage", world.journal.load().done)
            self.assertEqual(world.outbox(), [])
            world.home.down = False
            self.assertEqual({sim.arm() for _ in range(rng.randint(2, 4))}, {Arm.ALREADY_ARMED})
            self.assertTrue(sim.kill_waiter())
            results = [sim.arm() for _ in range(rng.randint(2, 4))]
            self.assertEqual(results, [Arm.ARMED] + [Arm.ALREADY_ARMED] * (len(results) - 1))
            old = sim.holder()
            assert old is not None
            world.seat.bump_gen()
            world.clock.on_sleep = lambda: sim.drop(old) if old.lock_fd >= 0 and old.step() is Step.STALE else None
            results = [sim.arm() for _ in range(rng.randint(2, 4))]
            world.clock.on_sleep = None
            self.assertEqual(results, [Arm.ARMED] + [Arm.ALREADY_ARMED] * (len(results) - 1))
            self.assertEqual(sum(1 for waiter in world.waiters if waiter.lock_fd >= 0), 1)
            likelihood = rng.choice((0.0, 0.5, 0.9, 1.0))
            for _ in range(6):
                sim.kill_waiter()
                before = sim.continues
                obey = rng.random() < likelihood
                sim.turn(obey=obey)
                self.assertEqual(sim.continues, before + 1)
                self.assertEqual(sim.holder() is not None, obey)
                self.assertEqual(world.seat.arm_failed(), not obey)
                self.assertEqual(self.status(sim)["waiter"] == "down", not obey)
            self.obedience[0] += sim.continues
            self.obedience[1] += sim.arms

        self.trials(body)


class ZeroPtyTest(unittest.TestCase):
    def test_the_package_has_no_pty_typing_or_parent_death_signal_code(self) -> None:
        sources = [*(support.PACKAGE_ROOT / "qd_cli").glob("*.py"), support.QD]
        sources += (support.PACKAGE_ROOT / "agent-hooks").rglob("*.json")
        self.assertGreater(len(sources), 12)
        for path in sources:
            text = path.read_text(encoding="utf-8")
            for token in PTY_TOKENS:
                self.assertNotIn(token, text, f"{path.name} mentions {token}")

    def test_real_waiter_and_hooks_leave_a_terminal_draft_byte_for_byte(self) -> None:
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="qd-draft-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        tty.setraw(slave)
        os.set_blocking(master, False)
        draft = "draft line one\nzweite Zeile é 日本語 🙂\nthird".encode()
        os.write(master, draft)
        start = process_start_time(system_table(), os.getpid())
        assert start is not None
        env = {
            "PATH": os.environ.get("PATH", ""),
            "QD_SEAT": "bot-a",
            "QD_SEAT_DIR": str(tmp / "seat"),
            "QD_OWNER_PID": str(os.getpid()),
            "QD_OWNER_START": start,
        }

        def qd(*args: str, payload: str | None = None) -> str:
            command = [sys.executable, "-B", str(support.QD), *args]
            done = subprocess.run(
                command,
                input=payload,
                stdin=slave if payload is None else None,
                stdout=subprocess.PIPE,
                stderr=slave,
                text=True,
                env=env,
                check=True,
            )
            return done.stdout

        qd("seat", "hook", "SessionStart", payload="{}")
        for number in range(3):
            qd("seat", "enqueue", "--kind", "captain_chat", "--id", f"m-{number}", "--text", "wake up")
            self.assertEqual(qd("seat", "arm", "--poll-s", "0.05"), "qd: 1 new (1 urgent)\n")
            qd("seat", "hook", "PreInvocation", payload='{"invocationNum": 0}')
            qd("reply", "--to", f"m-{number}", "ack")
            qd("seat", "hook", "Stop", payload='{"terminationReason": "NO_TOOL_CALL", "continuationActive": true}')
        os.set_blocking(slave, False)
        self.assertEqual(os.read(slave, 65536), draft)
        with self.assertRaises(BlockingIOError):
            os.read(master, 65536)


if __name__ == "__main__":
    unittest.main()
