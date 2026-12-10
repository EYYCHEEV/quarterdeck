import contextlib
import fcntl
import json
import os
import pathlib
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass

from qd_cli.contracts import canonical_json
from qd_cli.delivery import flush_outbox, gc_spool, record
from qd_cli.envelope import KIND_REPLY, is_int, is_token, reply_digest
from qd_cli.home import HomeDeferredError, HomeRefusedError, HomeStore, HomeStoreError, RichHome
from qd_cli.journal import ANSWER, REPLY, Journal
from qd_cli.media import attachments_of, blob_path, prune_blobs, sweep_temporaries
from qd_cli.seat_dir import FILE_MODE, PUBLISH_SUFFIX, SeatDir, atomic_publish, publish_order
from qd_cli.wire import KIND_CARD, KIND_MAIL_ACK

QUEUE_KINDS = frozenset({KIND_REPLY, KIND_CARD, KIND_MAIL_ACK})
REASON_CHARS = 200
FLUSH_LOCK = ".flush.lock"
EARLIER_PASS = "on an earlier delivery pass"


@dataclass(frozen=True)
class Queued:
    path: pathlib.Path
    raw: dict[str, object]
    item_id: str
    kind: str


@dataclass(frozen=True)
class FlushResult:
    sent: tuple[str, ...]
    refusals: tuple[tuple[str, str], ...]
    pending: int
    reachable: bool
    settled: bool

    @property
    def refused(self) -> tuple[str, ...]:
        return tuple(item_id for item_id, _ in self.refusals)

    def refusal(self, item_id: str) -> str | None:
        return dict(self.refusals).get(item_id)


def read_queued(path: pathlib.Path, seat_id: str) -> Queued | None:
    try:
        raw = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(raw, dict) or raw.get("seat_id") != seat_id:
        return None
    item_id, kind = raw.get("id"), raw.get("kind")
    if not is_token(item_id) or not isinstance(kind, str) or kind not in QUEUE_KINDS:
        return None
    return Queued(path=path, raw=raw, item_id=str(item_id), kind=kind)


def read_queue(seat: SeatDir) -> tuple[list[Queued], list[Queued]]:
    try:
        names = sorted(
            (name for name in os.listdir(seat.queue) if not name.startswith(".") and name.endswith(PUBLISH_SUFFIX)),
            key=publish_order,
        )
    except FileNotFoundError:
        return [], []
    items: list[Queued] = []
    copies: list[Queued] = []
    seen: set[str] = set()
    for name in names:
        queued = read_queued(seat.queue / name, seat.seat_id)
        if queued is None:
            continue
        if queued.item_id in seen:
            copies.append(queued)
        else:
            seen.add(queued.item_id)
            items.append(queued)
    return items, copies


def find(seat: SeatDir, item_id: str) -> Queued | None:
    return next((item for item in read_queue(seat)[0] if item.item_id == item_id), None)


def publish(seat: SeatDir, item: Mapping[str, object]) -> pathlib.Path:
    data = (canonical_json(dict(item)) + "\n").encode("utf-8")
    return atomic_publish(seat.private_dir(seat.queue), data, seat.fault, seat.clock_ns)


def reply_answers(raw: Mapping[str, object]) -> list[str]:
    answers = raw.get("answers")
    return [msg_id for msg_id in answers if isinstance(msg_id, str)] if isinstance(answers, list) else []


def waiting_answers(seat: SeatDir) -> set[str]:
    return {msg_id for item in read_queue(seat)[0] if item.kind == KIND_REPLY for msg_id in reply_answers(item.raw)}


def deliver(seat: SeatDir, home: RichHome, item: Queued) -> None:
    raw = item.raw
    attachments = attachments_of(raw)
    if attachments:
        stored = [
            (attachment.name, home.put_media(attachment.name, blob_path(seat.queue, attachment.sha256)))
            for attachment in attachments
        ]
        raw = {
            **raw,
            "attachments": [
                {"mime": media.mime, "name": name, "sha256": media.sha256, "size": media.size_bytes}
                for name, media in stored
            ],
        }
    home.send(raw)


def journal_reply(seat: SeatDir, journal: Journal, item: Queued) -> None:
    raw = item.raw
    client_id, gen, body = raw.get("client_id"), raw.get("gen"), raw.get("body")
    if not is_token(client_id) or not is_int(gen) or not isinstance(body, str):
        return
    state = journal.load()
    if client_id not in state.replies:
        record(journal, state, REPLY, int(gen), str(client_id), reply_digest(body, seat.seat_id))
    for msg_id in reply_answers(raw):
        if is_token(msg_id) and client_id not in state.answered.get(msg_id, set()):
            record(journal, state, ANSWER, int(gen), msg_id, str(client_id))
    gc_spool(seat, state)


def settle(seat: SeatDir, journal: Journal, item: Queued) -> None:
    with seat.mutex():
        if item.kind == KIND_REPLY:
            journal_reply(seat, journal, item)
        seat.remove_published(item.path)


def tidy(seat: SeatDir) -> int:
    items, copies = read_queue(seat)
    for copy in copies:
        seat.remove_published(copy.path)
    kept = {attachment.sha256 for item in items for attachment in attachments_of(item.raw)}
    prune_blobs(seat.queue, kept)
    sweep_temporaries(seat.queue, time.time())
    return len(items)


@dataclass(frozen=True)
class Drained:
    sent: tuple[str, ...] = ()
    refusals: tuple[tuple[str, str], ...] = ()
    reachable: bool = True
    deferred: int = 0

    @property
    def settled(self) -> bool:
        return self.reachable and self.deferred == 0


def drain(seat: SeatDir, journal: Journal, home: RichHome) -> Drained:
    sent: list[str] = []
    refusals: list[tuple[str, str]] = []
    deferred = 0
    for item in read_queue(seat)[0]:
        try:
            deliver(seat, home, item)
        except HomeRefusedError as refusal:
            with seat.mutex():
                seat.set_aside(item.path)
            refusals.append((item.item_id, " ".join(str(refusal).split())[:REASON_CHARS]))
            continue
        except HomeDeferredError:
            deferred += 1
            continue
        except HomeStoreError:
            return Drained(tuple(sent), tuple(refusals), False, deferred)
        settle(seat, journal, item)
        sent.append(item.item_id)
    return Drained(tuple(sent), tuple(refusals), True, deferred)


@contextlib.contextmanager
def flush_turn(seat: SeatDir) -> Iterator[None]:
    flags = os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open(seat.private_dir(seat.queue) / FLUSH_LOCK, flags, FILE_MODE)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def flush(seat: SeatDir, journal: Journal, home: HomeStore) -> FlushResult:
    if not isinstance(home, RichHome):
        return flush_once(seat, journal, home)
    with flush_turn(seat):
        return flush_once(seat, journal, home)


def flush_queue(seat: SeatDir, journal: Journal, home: RichHome) -> FlushResult:
    with flush_turn(seat):
        drained = drain(seat, journal, home)
        with seat.mutex():
            pending = tidy(seat)
    return FlushResult(drained.sent, drained.refusals, pending, drained.reachable, drained.settled)


def refusal_of(seat: SeatDir, flushed: FlushResult, item_id: str, published: pathlib.Path | None) -> str | None:
    refusal = flushed.refusal(item_id)
    if refusal is None and published is not None and (seat.refused / published.name).exists():
        return EARLIER_PASS
    return refusal


def flush_once(seat: SeatDir, journal: Journal, home: HomeStore) -> FlushResult:
    down: list[str] = []

    def send(item: Mapping[str, object]) -> None:
        try:
            home.send(item)
        except (HomeDeferredError, HomeRefusedError):
            raise
        except HomeStoreError as error:
            down.append(str(error))
            raise

    complete = flush_outbox(seat, journal, send)
    drained = Drained(reachable=not down)
    if drained.reachable and isinstance(home, RichHome):
        drained = drain(seat, journal, home)
    with seat.mutex():
        pending = tidy(seat) + len(seat.list_outbox().items)
    return FlushResult(
        sent=drained.sent,
        refusals=drained.refusals,
        pending=pending,
        reachable=drained.reachable,
        settled=complete and drained.settled,
    )
