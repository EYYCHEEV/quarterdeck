import dataclasses
import io
import json
import os
import pathlib
import shutil
import tempfile
import threading
import unittest
from collections.abc import Callable, Mapping

from qd_cli.envelope import KIND_RECEIPT, chat_envelope, notice_envelope
from qd_cli.home import HomeStoreError
from qd_cli.hooks import HookContext, run_hook
from qd_cli.journal import Journal
from qd_cli.procinfo import OWNER_PID_ENV, OWNER_START_ENV, ProcessRow
from qd_cli.seat_dir import FaultHook, SeatDir, no_fault
from qd_cli.waiter import Waiter, WaiterConfig

PACKAGE_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO_ROOT = PACKAGE_ROOT.parents[1]
QD = PACKAGE_ROOT / "bin" / "qd"
EPOCH = 1_796_847_000
RANK = {"sent": 1, "delivered": 2, "read": 3}
LEDGER = "00000000-0000-4000-8000-000000000001"
TRANSCRIPT_WRAP = (
    "<SYSTEM_MESSAGE>\nThe following system message was injected by a PreInvocation hook:\n{text}\n</SYSTEM_MESSAGE>"
)
PATIENT_HOME_S = 60.0


class SimulatedCrash(BaseException):
    pass


REPORT_THREAD_CRASH = threading.excepthook


def report_real_thread_crashes(crash: threading.ExceptHookArgs) -> None:
    if not issubclass(crash.exc_type, SimulatedCrash):
        REPORT_THREAD_CRASH(crash)


threading.excepthook = report_real_thread_crashes


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []
        self.on_sleep: Callable[[], None] | None = None

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return EPOCH + self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self.on_sleep is not None:
            self.on_sleep()


class FakeTable:
    def __init__(self) -> None:
        self.rows: dict[int, ProcessRow] = {}
        self.spawn(os.getpid(), parent=1, name="python3", start="self")

    def row(self, pid: int) -> ProcessRow | None:
        return self.rows.get(pid)

    def spawn(self, pid: int, parent: int = 1, name: str = "agy", start: str = "100") -> None:
        self.rows[pid] = ProcessRow(parent=parent, start_time=start, name=name)

    def kill(self, pid: int) -> None:
        self.rows.pop(pid, None)


class HomeModel:
    def __init__(self) -> None:
        self.down = False
        self.receipts: dict[str, str] = {}
        self.history: dict[str, list[str]] = {}
        self.owed: set[str] = set()
        self.messages: dict[str, dict[str, object]] = {}
        self.replies: dict[str, dict[str, object]] = {}
        self.retransmit: set[str] = set()
        self.fetches = 0
        self.sends = 0
        self.failures = 0
        self.fault: FaultHook = no_fault

    def captain_sends(self, msg_id: str, text: str = "hello") -> dict[str, object]:
        envelope = chat_envelope(msg_id, "captain", text, EPOCH)
        self.messages[msg_id] = envelope
        self.advance(msg_id, "sent")
        self.owed.add(msg_id)
        return envelope

    def advance(self, msg_id: str, state: str) -> None:
        current = self.receipts.get(msg_id)
        if current is None or RANK[state] > RANK[current]:
            self.receipts[msg_id] = state
            self.history.setdefault(msg_id, []).append(state)

    def fetch(self) -> list[dict[str, object]]:
        self.fetches += 1
        if self.down:
            self.failures += 1
            raise HomeStoreError("home store is down")
        return [
            envelope
            for msg_id, envelope in self.messages.items()
            if self.receipts[msg_id] == "sent" or msg_id in self.retransmit
        ]

    def send(self, item: Mapping[str, object]) -> None:
        self.sends += 1
        if self.down:
            self.failures += 1
            raise HomeStoreError("home store is down")
        self.fault("home:send:before")
        if item["kind"] == KIND_RECEIPT:
            self.advance(str(item["msg_id"]), str(item["state"]))
        else:
            self.replies[str(item["client_id"])] = dict(item)
            answers = item["answers"]
            for msg_id in answers if isinstance(answers, list) else []:
                self.advance(msg_id, "read")
                self.owed.discard(msg_id)
        self.fault("home:send:applied")


class SeatCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="qd-seat-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.world = World(self.tmp)


class World:
    def __init__(self, tmp: pathlib.Path, fault: FaultHook = no_fault, seat_id: str = "bot-a") -> None:
        self.tmp = tmp
        self.clock = FakeClock()
        self.table = FakeTable()
        self.home = HomeModel()
        self.transcript = tmp / "transcript.jsonl"
        self.runtime_pid = 5000
        self.runtime_start = "boot-1"
        self.table.spawn(self.runtime_pid, start=self.runtime_start)
        self.seat = SeatDir(tmp / "seats" / seat_id, seat_id, fault)
        self.journal = Journal(self.seat.journal_path, fault)
        self.seat.init()
        self.steps = 0
        self.waiters: list[Waiter] = []

    def reopen(self, fault: FaultHook = no_fault) -> None:
        self.seat = SeatDir(self.seat.path, self.seat.seat_id, fault)
        self.journal = Journal(self.seat.journal_path, fault)

    def owner_env(self) -> dict[str, str]:
        return {OWNER_PID_ENV: str(self.runtime_pid), OWNER_START_ENV: self.runtime_start}

    def context(self) -> HookContext:
        return HookContext(self.seat, self.journal, self.table, self.owner_env(), "agy", int(self.clock.time()))

    def deliver(self, reply: Mapping[str, object], status: str | None = "DONE") -> None:
        steps = reply.get("injectSteps", [])
        with self.transcript.open("a", encoding="utf-8") as handle:
            for step in steps if isinstance(steps, list) else []:
                self.steps += 1
                text = step["systemMessage"]["systemMessage"]
                row = {
                    "step_index": self.steps,
                    "source": "SYSTEM_SDK",
                    "type": "SYSTEM_MESSAGE",
                    "content": TRANSCRIPT_WRAP.format(text=text),
                }
                if status is not None:
                    row["status"] = status
                handle.write(json.dumps(row) + "\n")

    def payload(self, **extra: object) -> dict[str, object]:
        return {"transcriptPath": str(self.transcript), **extra}

    def session_start(self) -> dict[str, object]:
        return run_hook("SessionStart", self.context(), self.payload())

    def pre(self, inv: int = 0, deliver: bool = True) -> dict[str, object]:
        reply = run_hook("PreInvocation", self.context(), self.payload(invocationNum=inv))
        if deliver:
            self.deliver(reply)
        return reply

    def post(self, inv: int = 0) -> dict[str, object]:
        return run_hook("PostInvocation", self.context(), self.payload(invocationNum=inv))

    def stop(
        self,
        reason: str = "NO_TOOL_CALL",
        continuation: bool = False,
        execution: int = 0,
        fully_idle: bool = True,
    ) -> dict[str, object]:
        payload = self.payload(
            terminationReason=reason, continuationActive=continuation, executionNum=execution, fullyIdle=fully_idle
        )
        return run_hook("Stop", self.context(), payload)

    def restart_runtime(self) -> None:
        self.table.kill(self.runtime_pid)
        self.runtime_pid += 1
        self.runtime_start = f"boot-{self.runtime_pid}"
        self.table.spawn(self.runtime_pid, start=self.runtime_start)

    def chat(self, msg_id: str, text: str = "hello") -> None:
        self.seat.publish_spool(chat_envelope(msg_id, "captain", text, EPOCH))

    def notice(self, msg_id: str, urgent: bool = False, summary: str = "Decision needed") -> None:
        self.seat.publish_spool(notice_envelope(msg_id, summary, urgent, EPOCH, "main", "a42", "hold_opened", LEDGER))

    def waiter(self, config: WaiterConfig | None = None, home_wait_s: float = PATIENT_HOME_S) -> Waiter:
        patient = dataclasses.replace(config or WaiterConfig(), home_wait_s=home_wait_s)
        made = Waiter(
            self.seat, self.journal, self.home, self.table, self.clock, patient, io.StringIO(), self.owner_env()
        )
        self.waiters.append(made)
        return made

    def release_waiters(self) -> None:
        for made in self.waiters:
            made.release()
        self.waiters.clear()

    def lines(self) -> list[str]:
        try:
            return self.seat.journal_path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []

    def spool_ids(self) -> list[str]:
        return [item.envelope.id for item in self.seat.list_spool().items]

    def outbox(self) -> list[dict[str, object]]:
        return [item.envelope.raw for item in self.seat.list_outbox().items]


def printed(waiter: Waiter) -> str:
    out = waiter.out
    return out.getvalue() if isinstance(out, io.StringIO) else ""
