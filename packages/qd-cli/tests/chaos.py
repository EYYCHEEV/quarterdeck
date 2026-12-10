import collections
import shutil
import unittest

import support
from qd_cli.envelope import KIND_CHAT, KIND_NOTICE, KIND_REPLY
from qd_cli.hooks import transcript_invocations
from qd_cli.journal import DONE, INV_FAILED, INV_OK, OFFER, READ, parse_line
from qd_cli.reply import owed, reply
from qd_cli.seat_dir import FaultHook
from qd_cli.waiter import Arm, Step, Waiter, WaiterConfig

SETTLE_ROUNDS = 60
TICKS_PER_ROUND = 8
COLD_RESTART_EVERY = 6


class Sim:
    def __init__(self, world: support.World, case: unittest.TestCase) -> None:
        self.world = world
        self.case = case
        self.local: dict[str, str] = {}
        self.manual: set[str] = set()
        self.max_gen = 0
        self.reply_count = 0
        self.wakes: list[str] = []
        self.continues = 0
        self.arms = 0

    def close(self) -> None:
        self.world.release_waiters()
        shutil.rmtree(self.world.tmp, ignore_errors=True)

    def use_fault(self, fault: FaultHook) -> None:
        self.world.reopen(fault)
        self.world.home.fault = fault
        for waiter in self.world.waiters:
            waiter.seat = self.world.seat
            waiter.journal = self.world.journal

    def chat(self, msg_id: str, text: str = "hello") -> None:
        self.world.chat(msg_id, text)
        self.local[msg_id] = KIND_CHAT

    def notice(self, msg_id: str, urgent: bool = False) -> None:
        self.world.notice(msg_id, urgent)
        self.local[msg_id] = KIND_NOTICE

    def holder(self) -> Waiter | None:
        return next((waiter for waiter in self.world.waiters if waiter.lock_fd >= 0), None)

    def drop(self, waiter: Waiter) -> None:
        waiter.release()
        if waiter in self.world.waiters:
            self.world.waiters.remove(waiter)

    def kill_waiter(self) -> bool:
        holder = self.holder()
        if holder is not None:
            self.drop(holder)
        return holder is not None

    def arm(self, config: WaiterConfig | None = None) -> Arm:
        waiter = self.world.waiter(config)
        try:
            outcome = waiter.acquire()
        except support.SimulatedCrash:
            self.drop(waiter)
            raise
        if outcome is not Arm.ARMED:
            self.drop(waiter)
        return outcome

    def ensure_armed(self, config: WaiterConfig | None = None) -> None:
        holder = self.holder()
        if holder is not None and holder.gen != self.world.seat.read_gen():
            self.tick(0.0)
            holder = self.holder()
        if holder is None:
            self.arm(config)

    def tick(self, seconds: float = 1.0) -> Step | None:
        holder = self.holder()
        outcome = None
        if holder is not None:
            try:
                outcome = holder.step()
            except support.SimulatedCrash:
                self.drop(holder)
                raise
            if outcome is not Step.WAIT:
                if outcome is Step.WAKE:
                    self.wakes.append(support.printed(holder))
                self.drop(holder)
        self.world.clock.sleep(seconds)
        return outcome

    def seen_by_model(self) -> set[str]:
        present = transcript_invocations(str(self.world.transcript))
        return {
            offer.msg_id
            for offer in self.world.journal.load().offers
            if offer.msg_id in present.get((offer.gen, offer.inv_id), ())
        }

    def answer_owed(self) -> None:
        seen = self.seen_by_model()
        for msg_id in owed(self.world.seat, self.world.journal):
            if msg_id in seen:
                self.reply([msg_id])

    def reply(self, to: list[str] | None) -> tuple[str, ...]:
        self.reply_count += 1
        world = self.world
        client_id = f"c-{self.reply_count}"
        return reply(world.seat, world.journal, world.home, "ok", to, client_id, int(world.clock.time())).answers

    def finish(self, reason: str = "NO_TOOL_CALL", obey: bool = True) -> None:
        answer = self.world.stop(reason=reason)
        if answer.get("decision") != "continue":
            return
        self.continues += 1
        self.world.pre()
        if obey:
            self.ensure_armed()
            self.arms += 1
        self.world.post()
        self.answer_owed()
        self.world.stop(continuation=True)

    def turn(self, invocations: int = 1, deliver: bool = True, reason: str = "NO_TOOL_CALL", obey: bool = True) -> None:
        for inv in range(invocations):
            self.world.pre(inv=inv, deliver=deliver)
            self.world.post(inv=inv)
        if reason == "NO_TOOL_CALL":
            self.answer_owed()
        self.finish(reason, obey)

    def quiet(self) -> bool:
        home = self.world.home
        delivered = all(state == "read" for state in home.receipts.values())
        return not self.world.spool_ids() and not self.world.outbox() and delivered and not home.owed

    def settle(self) -> None:
        self.world.home.down = False
        for round_number in range(SETTLE_ROUNDS):
            if self.quiet():
                return
            if round_number % COLD_RESTART_EVERY == COLD_RESTART_EVERY - 1:
                self.world.restart_runtime()
                self.world.session_start()
            self.ensure_armed()
            for _ in range(TICKS_PER_ROUND):
                if self.tick() is Step.WAKE:
                    break
            self.turn()
            self.check()
        self.case.fail(f"the seat did not settle: spool {self.world.spool_ids()} outbox {self.world.outbox()}")

    def check(self) -> None:
        world = self.world
        case = self.case
        state = world.journal.load()
        view = world.seat.list_spool()
        spooled = {item.envelope.id for item in view.items}
        present = transcript_invocations(str(world.transcript))
        gen = world.seat.read_gen()
        case.assertGreaterEqual(gen, self.max_gen, "gen went backwards")
        self.max_gen = gen
        case.assertLessEqual(sum(1 for waiter in world.waiters if waiter.lock_fd >= 0), 1, "two lock holders")
        case.assertEqual(view.invalid, 0, "a partly written envelope became visible")
        delivered = {msg_id for msg_id, receipt in world.home.receipts.items() if receipt != "sent"}
        for msg_id in delivered | {msg_id for msg_id, kind in self.local.items() if kind == KIND_CHAT}:
            case.assertTrue(msg_id in spooled or msg_id in state.answered, f"lost captain chat {msg_id}")
        for msg_id, kind in self.local.items():
            if kind == KIND_NOTICE:
                case.assertTrue(msg_id in spooled or msg_id in state.done, f"lost fleet notice {msg_id}")
        offered = collections.Counter((offer.gen, offer.msg_id) for offer in state.offers)
        case.assertEqual([key for key, count in offered.items() if count > 1], [], "offered twice in one gen")
        self.check_journal_order(present)
        replies = self.replies_by_client()
        for msg_id, clients in state.answered.items():
            for client_id in clients:
                case.assertIn(msg_id, replies.get(client_id, ()), f"answer {msg_id} without a durable reply")
        home_answers = {msg_id for item in world.home.replies.values() for msg_id in self.answers_of(item)}
        confirmed = {
            offer.msg_id for offer in state.offers if offer.msg_id in present.get((offer.gen, offer.inv_id), ())
        }
        for msg_id, history in world.home.history.items():
            case.assertEqual(history, sorted(history, key=support.RANK.__getitem__), f"receipt regressed for {msg_id}")
            if world.home.receipts[msg_id] == "read":
                evidence = msg_id in confirmed or msg_id in home_answers or msg_id in self.manual
                case.assertTrue(evidence, f"home store shows Read for {msg_id} without a confirmed handoff")
            if msg_id not in world.home.owed:
                case.assertIn(msg_id, home_answers, f"owed cleared for {msg_id} without a reply naming it")

    def answers_of(self, item: dict[str, object]) -> list[str]:
        answers = item.get("answers")
        return [str(answer) for answer in answers] if isinstance(answers, list) else []

    def replies_by_client(self) -> dict[str, list[str]]:
        found = {client_id: self.answers_of(item) for client_id, item in self.world.home.replies.items()}
        for item in self.world.seat.list_outbox().items:
            if item.envelope.kind == KIND_REPLY:
                found.setdefault(item.envelope.client_id, []).extend(item.envelope.answers)
        return found

    def check_journal_order(self, present: dict[tuple[int, str], set[str]]) -> None:
        offers: dict[tuple[int, str], str] = {}
        completed: set[tuple[int, str]] = set()
        failed: set[tuple[int, str]] = set()
        done: set[str] = set()
        for line in self.world.lines():
            parsed = parse_line(line)
            if parsed is None:
                continue
            verb, gen, args = parsed
            if verb == OFFER:
                self.case.assertNotIn(args[2], done, f"a done notice was offered again: {line}")
                offers[(gen, args[2])] = args[1]
            elif verb == INV_OK:
                completed.add((gen, args[0]))
            elif verb == INV_FAILED:
                failed.add((gen, args[0]))
            elif verb in {READ, DONE} and args[0] not in self.manual:
                inv_id = offers.get((gen, args[0]))
                self.case.assertIsNotNone(inv_id, f"{line} without an offer in that gen")
                handed = present.get((gen, str(inv_id)), ())
                self.case.assertIn(args[0], handed, f"{line} without the handoff in the transcript")
                self.case.assertIn((gen, inv_id), completed, f"{line} before its invocation completed normally")
                self.case.assertNotIn((gen, inv_id), failed, f"{line} after its invocation failed")
                if verb == DONE:
                    done.add(args[0])


def crash_at(index: int) -> FaultHook:
    count = 0

    def fault(name: str) -> None:
        nonlocal count
        count += 1
        if count - 1 == index:
            raise support.SimulatedCrash(name)

    return fault
