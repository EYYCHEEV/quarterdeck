from collections.abc import Container
from dataclasses import dataclass

from qd_cli.delivery import recover_answers, resolved
from qd_cli.envelope import (
    KIND_CHAT,
    KIND_NOTICE,
    STATE_DELIVERED,
    Envelope,
    envelope_from,
    int_of,
    receipt_envelope,
)
from qd_cli.fsutil import sha256_hex
from qd_cli.home import HomeStore, HomeStoreError, RichHome
from qd_cli.journal import Journal, JournalState
from qd_cli.seat_dir import SeatDir
from qd_cli.sendq import FlushResult, find, flush, publish, refusal_of, waiting_answers
from qd_cli.wire import KIND_MAIL_ACK, MAIL_ACK_FORMAT

TIERS = ("A", "B", "C")
PULL_TIERS = frozenset({"B", "C"})
MAX_MAIL_ID = 998


class ReceiptError(Exception):
    pass


@dataclass(frozen=True)
class InboxEntry:
    msg_id: str
    kind: str
    sender: str
    text: str
    at_unix: int
    urgent: bool
    read: bool
    reply_queued: bool
    forwarded_from: dict[str, object] | None = None

    def as_json(self) -> dict[str, object]:
        entry: dict[str, object] = {
            "at_unix": self.at_unix,
            "kind": self.kind,
            "msg_id": self.msg_id,
            "read": self.read,
            "reply_queued": self.reply_queued,
            "sender": self.sender,
            "text": self.text,
            "urgent": self.urgent,
        }
        if self.forwarded_from is not None:
            entry["forwardedFrom"] = self.forwarded_from
        return entry


@dataclass(frozen=True)
class InboxResult:
    entries: tuple[InboxEntry, ...]
    delivered: tuple[str, ...]
    flush: FlushResult


@dataclass(frozen=True)
class SyncResult:
    pulled: bool
    spooled: tuple[str, ...]
    flush: FlushResult

    @property
    def reachable(self) -> bool:
        return self.pulled and self.flush.reachable


def inbox_entry(envelope: Envelope, read_ids: set[str], waiting: set[str]) -> InboxEntry:
    stamp = "created_at_unix" if envelope.kind == KIND_NOTICE else "sent_at_unix"
    return InboxEntry(
        msg_id=envelope.id,
        kind=envelope.kind,
        sender=envelope.sender,
        text=envelope.text,
        at_unix=int_of(envelope.raw, stamp),
        urgent=envelope.urgent,
        read=envelope.id in read_ids,
        reply_queued=envelope.id in waiting,
        forwarded_from=envelope.forwarded_from,
    )


def fetched_chats(home: HomeStore) -> list[dict[str, object]]:
    try:
        return home.fetch()
    except HomeStoreError:
        return []


def spool_new(seat: SeatDir, state: JournalState, fetched: list[dict[str, object]]) -> list[str]:
    held = {item.envelope.id for item in seat.list_spool().items}
    spooled = []
    for raw in fetched:
        envelope = envelope_from(raw)
        if envelope is None or envelope.kind != KIND_CHAT or envelope.id in held or envelope.id in state.answered:
            continue
        seat.publish_spool(raw)
        held.add(envelope.id)
        spooled.append(envelope.id)
    return spooled


def queue_delivered(seat: SeatDir, state: JournalState, at_unix: int, only: Container[str] | None = None) -> list[str]:
    gen = seat.read_gen()
    read_ids = {msg_id for _, msg_id in state.read}
    queued = {item.envelope.id for item in seat.list_outbox().items}
    delivered = []
    for item in seat.list_spool().items:
        envelope = item.envelope
        if envelope.kind != KIND_CHAT or resolved(envelope, state) or envelope.id in read_ids:
            continue
        if only is not None and envelope.id not in only:
            continue
        receipt = receipt_envelope(STATE_DELIVERED, envelope.id, seat.seat_id, gen, at_unix)
        if receipt["id"] not in queued:
            seat.publish_outbox(receipt)
            delivered.append(envelope.id)
    return delivered


def inbox(seat: SeatDir, journal: Journal, home: HomeStore, tier: str, at_unix: int) -> InboxResult:
    pulling = tier in PULL_TIERS
    fetched = fetched_chats(home) if pulling else []
    with seat.mutex():
        state = journal.load()
        recover_answers(seat, journal, state)
        spool_new(seat, state, fetched)
        delivered = queue_delivered(seat, state, at_unix) if pulling else []
    flushed = flush(seat, journal, home)
    with seat.mutex():
        state = journal.load()
        read_ids = {msg_id for _, msg_id in state.read}
        waiting = waiting_answers(seat)
        entries = tuple(
            inbox_entry(item.envelope, read_ids, waiting)
            for item in seat.list_spool().items
            if not resolved(item.envelope, state)
        )
    return InboxResult(entries=entries, delivered=tuple(delivered), flush=flushed)


def sync(seat: SeatDir, journal: Journal, home: HomeStore, at_unix: int) -> SyncResult:
    try:
        fetched, pulled = home.fetch(), True
    except HomeStoreError:
        fetched, pulled = [], False
    with seat.mutex():
        state = journal.load()
        recover_answers(seat, journal, state)
        spooled = spool_new(seat, state, fetched)
        queue_delivered(seat, state, at_unix, spooled)
    return SyncResult(pulled=pulled, spooled=tuple(spooled), flush=flush(seat, journal, home))


def ack(seat: SeatDir, journal: Journal, home: RichHome, mail_id: str, at_unix: int) -> str:
    if not mail_id or len(mail_id) > MAX_MAIL_ID or any(ord(char) <= 32 or ord(char) == 127 for char in mail_id):
        raise ReceiptError("the mail id must be one token without spaces")
    ack_id = f"mail-ack-{sha256_hex(mail_id.encode('utf-8'))[:32]}"
    with seat.mutex():
        if any(item.envelope.id == mail_id for item in seat.list_spool().items):
            raise ReceiptError(f"{mail_id} is a seat message, not bot mail; answer Captain chat with qd reply --to")
        queued = find(seat, ack_id)
        if queued is not None:
            published = queued.path
        else:
            published = publish(
                seat,
                {
                    "at_unix": at_unix,
                    "format": MAIL_ACK_FORMAT,
                    "id": ack_id,
                    "kind": KIND_MAIL_ACK,
                    "mail_id": mail_id,
                    "seat_id": seat.seat_id,
                },
            )
    refusal = refusal_of(seat, flush(seat, journal, home), ack_id, published)
    if refusal is not None:
        raise ReceiptError(f"the home store refused this acknowledgement ({refusal}); it is kept under refused/")
    return ack_id
