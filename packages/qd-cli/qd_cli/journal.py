import os
import pathlib
from collections.abc import Sequence
from dataclasses import dataclass, field

from qd_cli.contracts import ID_PATTERN
from qd_cli.seat_dir import FILE_MODE, FaultHook, no_fault, write_all

TURN_OPEN = "turn_open"
TURN_CLOSE = "turn_close"
OFFER = "offer"
INV_FAILED = "inv_failed"
READ = "read"
DONE = "done"
ANSWER = "answer"
ARITY = {TURN_OPEN: 2, TURN_CLOSE: 2, OFFER: 4, INV_FAILED: 3, READ: 2, DONE: 2, ANSWER: 3}
MAX_FENCES = 3
TORN_SEAL = " ~\n"


class JournalError(Exception):
    pass


@dataclass(frozen=True)
class Offer:
    gen: int
    turn_id: str
    inv_id: str
    msg_id: str


@dataclass
class JournalState:
    open_turns: dict[int, str] = field(default_factory=dict)
    turn_counts: dict[int, int] = field(default_factory=dict)
    offers: list[Offer] = field(default_factory=list)
    failed: set[tuple[int, str]] = field(default_factory=set)
    read: set[tuple[int, str]] = field(default_factory=set)
    done: set[str] = field(default_factory=set)
    answered: dict[str, set[str]] = field(default_factory=dict)

    def apply(self, verb: str, gen: int, args: list[str]) -> None:
        if verb == TURN_OPEN:
            self.open_turns[gen] = args[0]
            self.turn_counts[gen] = self.turn_counts.get(gen, 0) + 1
        elif verb == TURN_CLOSE:
            if self.open_turns.get(gen) == args[0]:
                del self.open_turns[gen]
        elif verb == OFFER:
            self.offers.append(Offer(gen=gen, turn_id=args[0], inv_id=args[1], msg_id=args[2]))
        elif verb == INV_FAILED:
            self.failed.add((gen, args[0]))
        elif verb == READ:
            self.read.add((gen, args[0]))
        elif verb == DONE:
            self.done.add(args[0])
        elif verb == ANSWER:
            self.answered.setdefault(args[0], set()).add(args[1])

    def offered_in(self, gen: int) -> set[str]:
        return {offer.msg_id for offer in self.offers if offer.gen == gen}

    def read_in(self, gen: int) -> set[str]:
        return {msg_id for read_gen, msg_id in self.read if read_gen == gen}

    def read_ids(self) -> set[str]:
        return {msg_id for _, msg_id in self.read}

    def known_ids(self) -> set[str]:
        return self.read_ids() | self.done | set(self.answered) | {offer.msg_id for offer in self.offers}

    def finished(self, offer: Offer) -> bool:
        return (offer.gen, offer.msg_id) in self.read or offer.msg_id in self.done or offer.msg_id in self.answered

    def read_due(self, offer: Offer) -> bool:
        return (
            offer.msg_id in self.answered
            and offer.msg_id not in self.done
            and (offer.gen, offer.msg_id) not in self.read
            and (offer.gen, offer.inv_id) not in self.failed
        )

    def retry_ids(self, gen: int) -> set[str]:
        return {
            offer.msg_id
            for offer in self.offers
            if offer.gen == gen
            and (gen, offer.inv_id) in self.failed
            and not self.finished(offer)
            and self.fences(offer.msg_id, gen) < MAX_FENCES
        }

    def unconfirmed_gens(self, msg_id: str) -> set[int]:
        return {
            offer.gen
            for offer in self.offers
            if offer.msg_id == msg_id and (offer.gen, msg_id) not in self.read and msg_id not in self.done
        }

    def redelivery(self, msg_id: str, gen: int) -> int:
        return len({offer.gen for offer in self.offers if offer.msg_id == msg_id and offer.gen < gen})

    def fences(self, msg_id: str, gen: int) -> int:
        return len({older for older in self.unconfirmed_gens(msg_id) if older < gen})

    def wake_unconfirmed(self, gen: int) -> set[str]:
        return {
            offer.msg_id
            for offer in self.offers
            if offer.gen == gen and not self.finished(offer) and self.fences(offer.msg_id, gen) >= MAX_FENCES
        }


def parse_line(line: str) -> tuple[str, int, list[str]] | None:
    tokens = line.split(" ")
    verb = tokens[0]
    if ARITY.get(verb) != len(tokens) - 1 or not tokens[1].isdecimal() or not tokens[1].isascii():
        return None
    if not all(ID_PATTERN.fullmatch(token) for token in tokens[2:]):
        return None
    return verb, int(tokens[1]), tokens[2:]


def parse_journal(data: bytes) -> JournalState:
    state = JournalState()
    complete = data[: data.rfind(b"\n") + 1]
    for raw in complete.split(b"\n"):
        try:
            parsed = parse_line(raw.decode("utf-8"))
        except UnicodeDecodeError:
            continue
        if parsed is not None:
            state.apply(*parsed)
    return state


class Journal:
    def __init__(self, path: pathlib.Path, fault: FaultHook = no_fault) -> None:
        self.path = path
        self.fault = fault

    def load(self) -> JournalState:
        try:
            return parse_journal(self.path.read_bytes())
        except FileNotFoundError:
            return JournalState()

    def size(self) -> int:
        try:
            return self.path.stat().st_size
        except OSError:
            return 0

    def append(self, verb: str, gen: int, *args: str) -> None:
        self.append_many(verb, gen, [args])

    def append_many(self, verb: str, gen: int, rows: Sequence[Sequence[str]]) -> None:
        lines = [" ".join((verb, str(gen), *args)) for args in rows]
        if not lines:
            return
        if any(parse_line(line) is None for line in lines):
            raise JournalError(f"refusing to journal a malformed {verb} record")
        flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
        descriptor = os.open(self.path, flags, FILE_MODE)
        try:
            size = os.fstat(descriptor).st_size
            torn = size > 0 and os.pread(descriptor, 1, size - 1) != b"\n"
            self.fault(f"journal:{verb}:before")
            write_all(descriptor, ((TORN_SEAL if torn else "") + "\n".join(lines) + "\n").encode("utf-8"))
            self.fault(f"journal:{verb}:written")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        self.fault(f"journal:{verb}:fsynced")
