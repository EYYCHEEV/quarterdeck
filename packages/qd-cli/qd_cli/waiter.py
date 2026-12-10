import contextlib
import enum
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, TextIO

from qd_cli.delivery import flush_outbox, wake_items
from qd_cli.envelope import KIND_CHAT, STATE_DELIVERED, envelope_from, receipt_envelope
from qd_cli.home import HomeCall, HomeStore, HomeStoreError, RichHome
from qd_cli.hooks import HOOK_MUTEX_WAIT_S, HookContext, reconcile_stops
from qd_cli.journal import Journal
from qd_cli.procinfo import ProcessTable, is_alive, process_start_time, resolve_owner
from qd_cli.seat_dir import LockMeta, SeatBusyError, SeatDir
from qd_cli.sendq import drain

EXIT_BUSY = 75
EXIT_OWNER_STALE = 2
ALREADY_ARMED = "ALREADY_ARMED"
OWNER_STALE = "OWNER_STALE"
DEFAULT_RUNTIME = "agy"


class Clock(Protocol):
    def monotonic(self) -> float: ...

    def time(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def monotonic(self) -> float:
        return time.monotonic()

    def time(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


@dataclass(frozen=True)
class WaiterConfig:
    poll_s: float = 1.0
    beat_s: float = 5.0
    coalesce_s: float = 3.0
    takeover_s: float = 1.5
    takeover_poll_s: float = 0.05
    backoff_min_s: float = 1.0
    backoff_max_s: float = 60.0
    home_wait_s: float = 0.25


class Arm(enum.Enum):
    ARMED = "armed"
    ALREADY_ARMED = "already_armed"
    BUSY = "busy"


class Step(enum.Enum):
    WAIT = "wait"
    WAKE = "wake"
    STALE = "stale"


class Backoff:
    def __init__(self, low: float, high: float) -> None:
        self.low = low
        self.high = high
        self.delay = 0.0
        self.ready_at = 0.0

    def due(self, now: float) -> bool:
        return now >= self.ready_at

    def succeed(self) -> None:
        self.delay = 0.0
        self.ready_at = 0.0

    def fail(self, now: float) -> None:
        self.delay = min(self.high, max(self.low, self.delay * 2))
        self.ready_at = now + self.delay


def wake_line(total: int, urgent: int) -> str:
    return f"qd: {total} new ({urgent} urgent)"


class Waiter:
    def __init__(
        self,
        seat: SeatDir,
        journal: Journal,
        home: HomeStore,
        table: ProcessTable,
        clock: Clock,
        config: WaiterConfig,
        out: TextIO,
        env: Mapping[str, str],
    ) -> None:
        self.seat = seat
        self.journal = journal
        self.home = home
        self.table = table
        self.clock = clock
        self.config = config
        self.out = out
        self.env = env
        self.gen = 0
        self.lock_fd = -1
        self.next_beat = 0.0
        self.routine_since: float | None = None
        self.send_backoff = Backoff(config.backoff_min_s, config.backoff_max_s)
        self.fetch_backoff = Backoff(config.backoff_min_s, config.backoff_max_s)
        self.acked: set[str] = set()
        self.scan_key: tuple[tuple[str, ...], int] | None = None
        self.scan_counts = (0, 0)
        self.pumping: HomeCall[bool] | None = None

    def claim_owner(self) -> bool:
        with self.seat.mutex():
            owner = self.seat.read_owner()
            if owner is not None and is_alive(self.table, owner.pid, owner.start_time):
                return True
            live = resolve_owner(self.table, self.env, DEFAULT_RUNTIME if owner is None else owner.runtime)
            if live is None:
                return False
            self.seat.bump_gen()
            self.seat.write_owner(live)
            return True

    def acquire(self) -> Arm:
        deadline = self.clock.monotonic() + self.config.takeover_s
        while True:
            descriptor = self.seat.try_lock()
            if descriptor is not None:
                break
            holder = self.seat.read_lock_meta()
            same_gen = holder is not None and holder.gen == self.seat.read_gen()
            if holder is not None and same_gen and is_alive(self.table, holder.pid, holder.start_time):
                return Arm.ALREADY_ARMED
            if self.clock.monotonic() >= deadline:
                return Arm.BUSY
            self.clock.sleep(self.config.takeover_poll_s)
        self.lock_fd = descriptor
        self.gen = self.seat.read_gen()
        pid = os.getpid()
        self.seat.write_lock_meta(descriptor, LockMeta(self.gen, pid, process_start_time(self.table, pid) or ""))
        self.seat.clear_arm_failed()
        self.seat.touch_beat()
        self.next_beat = self.clock.monotonic() + self.config.beat_s
        return Arm.ARMED

    def release(self) -> None:
        if self.lock_fd >= 0:
            os.close(self.lock_fd)
            self.lock_fd = -1

    def owner_matches(self) -> bool:
        owner = self.seat.read_owner()
        if owner is None or not is_alive(self.table, owner.pid, owner.start_time):
            return False
        return self.seat.read_gen() == self.gen

    def reconcile_stops(self) -> None:
        if not self.seat.pending_stops():
            return
        context = HookContext(self.seat, self.journal, self.table, self.env, DEFAULT_RUNTIME, int(self.clock.time()))
        with contextlib.suppress(SeatBusyError), self.seat.mutex(HOOK_MUTEX_WAIT_S):
            reconcile_stops(context, self.journal.load())

    def backlog(self) -> tuple[int, int]:
        key = (self.seat.spool_names(), self.journal.size())
        if key != self.scan_key:
            pending = wake_items(self.seat.list_spool(), self.journal.load(), self.gen)
            self.scan_counts = (len(pending), sum(1 for item in pending if item.envelope.urgent))
            self.scan_key = key
        return self.scan_counts

    def check_wake(self, now: float) -> bool:
        total, urgent = self.backlog()
        if total == 0:
            self.routine_since = None
            return False
        if urgent == 0:
            if self.routine_since is None:
                self.routine_since = now
            if now - self.routine_since < self.config.coalesce_s:
                return False
        self.out.write(wake_line(total, urgent) + "\n")
        self.out.flush()
        return True

    def drain_outbox(self, now: float) -> None:
        if not self.send_backoff.due(now):
            return
        settled = flush_outbox(self.seat, self.journal, self.home.send)
        if settled and isinstance(self.home, RichHome):
            settled = drain(self.seat, self.journal, self.home).settled
        if settled:
            self.send_backoff.succeed()
        else:
            self.send_backoff.fail(self.clock.monotonic())

    def queue_delivered(self, msg_id: str, queued: set[str]) -> None:
        self.acked.add(msg_id)
        receipt = receipt_envelope(STATE_DELIVERED, msg_id, self.seat.seat_id, self.gen, int(self.clock.time()))
        if receipt["id"] not in queued:
            self.seat.publish_outbox(receipt)

    def fetch_home(self, now: float) -> bool:
        if not self.fetch_backoff.due(now):
            return False
        try:
            fetched = self.home.fetch()
        except HomeStoreError:
            self.fetch_backoff.fail(self.clock.monotonic())
            return False
        self.fetch_backoff.succeed()
        if not fetched:
            return False
        held = {item.envelope.id for item in self.seat.list_spool().items}
        answered = self.journal.load().answered
        queued = {item.envelope.id for item in self.seat.list_outbox().items}
        published = False
        for raw in fetched:
            envelope = envelope_from(raw)
            if envelope is None or envelope.kind != KIND_CHAT or envelope.id in answered:
                continue
            if envelope.id not in held:
                self.seat.publish_spool(raw)
                held.add(envelope.id)
                published = True
                self.acked.discard(envelope.id)
            if envelope.id not in self.acked:
                self.queue_delivered(envelope.id, queued)
        return published

    def home_cycle(self, now: float) -> bool:
        published = self.fetch_home(now)
        self.drain_outbox(now)
        return published

    def pump_home(self, now: float) -> bool:
        if self.pumping is None:
            if not self.fetch_backoff.due(now) and not self.send_backoff.due(now):
                return False
            self.pumping = HomeCall(lambda: self.home_cycle(now), self.config.home_wait_s)
        if not self.pumping.ready():
            return False
        call, self.pumping = self.pumping, None
        return call.result()

    def step(self) -> Step:
        now = self.clock.monotonic()
        if not self.owner_matches():
            return Step.STALE
        if now >= self.next_beat:
            self.seat.touch_beat()
            self.next_beat = now + self.config.beat_s
        self.reconcile_stops()
        if self.check_wake(now):
            return Step.WAKE
        if self.pump_home(now) and self.check_wake(now):
            return Step.WAKE
        return Step.WAIT

    def run(self) -> int:
        if not self.claim_owner():
            return EXIT_OWNER_STALE
        arm = self.acquire()
        if arm is Arm.ALREADY_ARMED:
            self.out.write(ALREADY_ARMED + "\n")
            self.out.flush()
            return 0
        if arm is Arm.BUSY:
            return EXIT_BUSY
        try:
            while self.step() is Step.WAIT:
                self.clock.sleep(self.config.poll_s)
        finally:
            self.release()
        return 0
