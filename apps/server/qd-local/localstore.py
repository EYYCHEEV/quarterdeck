import contextlib
import json
import os
import secrets
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from localwire import Json

SCHEMA = """
CREATE TABLE IF NOT EXISTS seats(
    seat_id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL,
    cli_kind TEXT NOT NULL, push_tier TEXT NOT NULL, fleet_ledger_id TEXT,
    created_at INTEGER NOT NULL) STRICT;
CREATE TABLE IF NOT EXISTS seat_tokens(
    seat_id TEXT PRIMARY KEY, token_sha256 TEXT NOT NULL,
    created_at INTEGER NOT NULL) STRICT;
CREATE TABLE IF NOT EXISTS messages(
    id TEXT PRIMARY KEY, seat_id TEXT NOT NULL, sender TEXT NOT NULL,
    text TEXT NOT NULL, quote_json TEXT, attachments_json TEXT NOT NULL,
    answers_json TEXT NOT NULL, forwarded_from_json TEXT,
    client_id TEXT NOT NULL, gen INTEGER NOT NULL, sent_at INTEGER NOT NULL,
    delivered_at INTEGER, read_at INTEGER,
    UNIQUE(seat_id, sender, client_id)) STRICT;
CREATE TABLE IF NOT EXISTS cards(
    global_card_id TEXT PRIMARY KEY, origin_kind TEXT NOT NULL, ledger_id TEXT,
    epoch INTEGER, raw_card_id TEXT, ask_id TEXT, rev INTEGER NOT NULL,
    payload_json TEXT NOT NULL, state TEXT NOT NULL,
    updated_at INTEGER NOT NULL) STRICT;
CREATE TABLE IF NOT EXISTS blobs(
    sha256 TEXT PRIMARY KEY, mime TEXT NOT NULL, size_bytes INTEGER NOT NULL,
    path TEXT NOT NULL, created_at INTEGER NOT NULL) STRICT;
CREATE TABLE IF NOT EXISTS blob_grants(
    realm TEXT NOT NULL, sha256 TEXT NOT NULL, created_at INTEGER NOT NULL,
    PRIMARY KEY(realm, sha256)) STRICT;
CREATE TABLE IF NOT EXISTS stream_events(
    seq INTEGER PRIMARY KEY, boot_epoch INTEGER NOT NULL, kind TEXT NOT NULL,
    entity_id TEXT NOT NULL, created_at INTEGER NOT NULL) STRICT;
CREATE TABLE IF NOT EXISTS preferences(
    key TEXT PRIMARY KEY, value_json TEXT NOT NULL,
    updated_at INTEGER NOT NULL) STRICT;
CREATE TABLE IF NOT EXISTS kv(
    key TEXT PRIMARY KEY, value INTEGER NOT NULL) STRICT
"""
MESSAGE_COLUMNS = (
    "rowid, id, seat_id, sender, text, quote_json, attachments_json, "
    "answers_json, forwarded_from_json, client_id, gen, sent_at, "
    "delivered_at, read_at"
)
CARD_COLUMNS = (
    "global_card_id, origin_kind, ledger_id, epoch, raw_card_id, ask_id, rev, payload_json, state, updated_at"
)
EVENTS_KEPT = 5000
EVENT_BATCH = 200


class StoreRefusedError(RuntimeError):
    pass


class KeyConflictError(Exception):
    pass


class UnknownAnswerError(Exception):
    pass


@dataclass(frozen=True)
class Seat:
    seat_id: str
    name: str
    kind: str
    cli_kind: str
    push_tier: str
    fleet_ledger_id: str | None
    created_at: int


@dataclass(frozen=True)
class Message:
    rowid: int
    id: str
    seat_id: str
    sender: str
    text: str
    quote: Json | None
    attachments: list[Json]
    answers: list[str]
    forwarded_from: Json | None
    client_id: str
    gen: int
    sent_at: int
    delivered_at: int | None
    read_at: int | None


@dataclass(frozen=True)
class Card:
    global_card_id: str
    origin_kind: str
    ledger_id: str | None
    epoch: int | None
    raw_card_id: str | None
    ask_id: str | None
    rev: int
    payload: Json
    state: str
    updated_at: int


@dataclass(frozen=True)
class Blob:
    sha256: str
    mime: str
    size_bytes: int
    path: str
    created_at: int


@dataclass(frozen=True)
class StreamEvent:
    seq: int
    boot_epoch: int
    kind: str
    entity_id: str
    created_at: int


@dataclass(frozen=True)
class ThreadFacts:
    last: Message | None
    total: int
    delivered: int
    read: int
    first_unread: str | None
    seen_id: str | None
    seen_at: int | None
    undelivered_since: int | None
    delivered_unread_since: int | None
    unanswered_since: int | None


@dataclass(frozen=True)
class Draft:
    seat_id: str
    sender: str
    text: str
    client_id: str
    quote: Json | None = None
    attachments: Sequence[Json] = ()
    answers: Sequence[str] = ()
    forwarded_from: Json | None = None
    gen: int = 0


def _packed(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _loaded(packed: str | None) -> Any:
    return None if packed is None else json.loads(packed)


def _message(row: Sequence[Any]) -> Message:
    return Message(
        rowid=row[0],
        id=row[1],
        seat_id=row[2],
        sender=row[3],
        text=row[4],
        quote=_loaded(row[5]),
        attachments=json.loads(row[6]),
        answers=json.loads(row[7]),
        forwarded_from=_loaded(row[8]),
        client_id=row[9],
        gen=row[10],
        sent_at=row[11],
        delivered_at=row[12],
        read_at=row[13],
    )


def _card(row: Sequence[Any]) -> Card:
    return Card(
        global_card_id=row[0],
        origin_kind=row[1],
        ledger_id=row[2],
        epoch=row[3],
        raw_card_id=row[4],
        ask_id=row[5],
        rev=row[6],
        payload=json.loads(row[7]),
        state=row[8],
        updated_at=row[9],
    )


def _connect(path: Path) -> sqlite3.Connection:
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open(path, flags, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise StoreRefusedError("the database must be a plain file of this user")
        os.fchmod(descriptor, 0o600)
    finally:
        os.close(descriptor)
    database = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    database.execute("PRAGMA journal_mode=WAL")
    database.execute("PRAGMA synchronous=FULL")
    database.execute("PRAGMA foreign_keys=ON")
    return database


class LocalStore:
    def __init__(self, home: Path, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self.path = home / "qd.db"
        self._lock = threading.RLock()
        self._changed = threading.Condition()
        self._fresh: int | None = None
        self._newest = 0
        self.boot_epoch = 0
        self._db = _connect(self.path)
        with self._write() as database:
            for statement in SCHEMA.split(";"):
                database.execute(statement)
            database.execute(
                "INSERT INTO kv(key, value) VALUES('boot_epoch', 1) ON CONFLICT(key) DO UPDATE SET value = value + 1"
            )
            self.boot_epoch = int(database.execute("SELECT value FROM kv WHERE key = 'boot_epoch'").fetchone()[0])
            self._emit(database, "reset_required", "boot")
            database.execute(
                "DELETE FROM stream_events WHERE seq <= (SELECT MAX(seq) FROM stream_events) - ?",
                (EVENTS_KEPT,),
            )

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextlib.contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._fresh = None
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")
            fresh, self._fresh = self._fresh, None
        if fresh is not None:
            with self._changed:
                self._newest = max(self._newest, fresh)
                self._changed.notify_all()

    def _rows(self, statement: str, values: Sequence[Any] = ()) -> list[Any]:
        with self._lock:
            return self._db.execute(statement, values).fetchall()

    def _row(self, statement: str, values: Sequence[Any] = ()) -> Any:
        with self._lock:
            return self._db.execute(statement, values).fetchone()

    def _now(self) -> int:
        return int(self.clock())

    def _emit(self, database: sqlite3.Connection, kind: str, entity_id: str) -> None:
        cursor = database.execute(
            "INSERT INTO stream_events(boot_epoch, kind, entity_id, created_at) VALUES(?, ?, ?, ?)",
            (self.boot_epoch, kind, entity_id, self._now()),
        )
        self._fresh = cursor.lastrowid

    def append_event(self, kind: str, entity_id: str) -> None:
        with self._write() as database:
            self._emit(database, kind, entity_id)

    def event(self, seq: int) -> StreamEvent | None:
        row = self._row(
            "SELECT seq, boot_epoch, kind, entity_id, created_at FROM stream_events WHERE seq = ?",
            (seq,),
        )
        return None if row is None else StreamEvent(*row)

    def events_after(self, seq: int) -> list[StreamEvent]:
        rows = self._rows(
            "SELECT seq, boot_epoch, kind, entity_id, created_at FROM stream_events WHERE seq > ? ORDER BY seq LIMIT ?",
            (seq, EVENT_BATCH),
        )
        return [StreamEvent(*row) for row in rows]

    def newest_seq(self) -> int:
        return int(self._row("SELECT COALESCE(MAX(seq), 0) FROM stream_events")[0])

    def wait_beyond(self, seq: int, timeout: float, stop: threading.Event) -> None:
        with self._changed:
            if self._newest <= seq and not stop.is_set():
                self._changed.wait(timeout)

    def wake(self) -> None:
        with self._changed:
            self._changed.notify_all()

    def upsert_seat(self, seat: Seat, token_sha256: str | None = None) -> bool:
        with self._write() as database:
            if token_sha256 is not None:
                minted = database.execute(
                    "INSERT INTO seat_tokens(seat_id, token_sha256, created_at) "
                    "VALUES(?, ?, ?) ON CONFLICT(seat_id) DO NOTHING",
                    (seat.seat_id, token_sha256, self._now()),
                )
                if minted.rowcount == 0:
                    return False
            held = database.execute(
                "SELECT name, kind, cli_kind, push_tier, fleet_ledger_id FROM seats WHERE seat_id = ?",
                (seat.seat_id,),
            ).fetchone()
            wanted = (
                seat.name,
                seat.kind,
                seat.cli_kind,
                seat.push_tier,
                seat.fleet_ledger_id,
            )
            if held == wanted:
                return True
            database.execute(
                "INSERT INTO seats(seat_id, name, kind, cli_kind, push_tier, "
                "fleet_ledger_id, created_at) VALUES(?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(seat_id) DO UPDATE SET name = excluded.name, "
                "kind = excluded.kind, cli_kind = excluded.cli_kind, "
                "push_tier = excluded.push_tier, "
                "fleet_ledger_id = excluded.fleet_ledger_id",
                (seat.seat_id, *wanted, self._now()),
            )
            self._emit(database, "refresh", "chat:" + seat.seat_id)
            return True

    def seat(self, seat_id: str) -> Seat | None:
        row = self._row(
            "SELECT seat_id, name, kind, cli_kind, push_tier, fleet_ledger_id, created_at FROM seats WHERE seat_id = ?",
            (seat_id,),
        )
        return None if row is None else Seat(*row)

    def seats(self) -> list[Seat]:
        rows = self._rows(
            "SELECT seat_id, name, kind, cli_kind, push_tier, fleet_ledger_id, created_at FROM seats ORDER BY seat_id"
        )
        return [Seat(*row) for row in rows]

    def seat_token(self, seat_id: str) -> str | None:
        row = self._row(
            "SELECT COALESCE(token_sha256, '') FROM seats LEFT JOIN seat_tokens USING(seat_id) WHERE seat_id = ?",
            (seat_id,),
        )
        return None if row is None else str(row[0])

    def _advance(self, database: sqlite3.Connection, message_id: str, state: str, at: int) -> bool:
        if state == "delivered":
            cursor = database.execute(
                "UPDATE messages SET delivered_at = MAX(?, sent_at) WHERE id = ? AND delivered_at IS NULL",
                (at, message_id),
            )
        else:
            cursor = database.execute(
                "UPDATE messages SET "
                "read_at = MAX(?, sent_at, COALESCE(delivered_at, 0)), "
                "delivered_at = COALESCE(delivered_at, MAX(?, sent_at)) "
                "WHERE id = ? AND read_at IS NULL",
                (at, at, message_id),
            )
        return cursor.rowcount > 0

    def _addressed(self, database: sqlite3.Connection, seat_id: str, message_id: str) -> bool:
        row = database.execute(
            "SELECT 1 FROM messages WHERE id = ? AND seat_id = ? AND sender = 'captain'",
            (message_id, seat_id),
        ).fetchone()
        return row is not None

    def _insert(self, database: sqlite3.Connection, draft: Draft) -> tuple[str, bool]:
        answers = list(dict.fromkeys(draft.answers))
        if not all(self._addressed(database, draft.seat_id, item) for item in answers):
            raise UnknownAnswerError(draft.client_id)
        identifier = "m" + secrets.token_hex(12)
        now = self._now()
        cursor = database.execute(
            "INSERT INTO messages(id, seat_id, sender, text, quote_json, "
            "attachments_json, answers_json, forwarded_from_json, client_id, "
            "gen, sent_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(seat_id, sender, client_id) DO NOTHING",
            (
                identifier,
                draft.seat_id,
                draft.sender,
                draft.text,
                None if draft.quote is None else _packed(draft.quote),
                _packed(list(draft.attachments)),
                _packed(answers),
                None if draft.forwarded_from is None else _packed(draft.forwarded_from),
                draft.client_id,
                draft.gen,
                now,
            ),
        )
        if cursor.rowcount == 0:
            held = database.execute(
                "SELECT id, text, quote_json, attachments_json, answers_json, forwarded_from_json "
                "FROM messages WHERE seat_id = ? AND sender = ? AND client_id = ?",
                (draft.seat_id, draft.sender, draft.client_id),
            ).fetchone()
            kept = (held[1], _loaded(held[2]), json.loads(held[3]), json.loads(held[4]), _loaded(held[5]))
            if kept != (draft.text, draft.quote, list(draft.attachments), answers, draft.forwarded_from):
                raise KeyConflictError(draft.client_id)
            return str(held[0]), False
        for attachment in draft.attachments:
            database.execute(
                "INSERT INTO blob_grants(realm, sha256, created_at) "
                "VALUES(?, ?, ?) ON CONFLICT(realm, sha256) DO NOTHING",
                ("seat:" + draft.seat_id, attachment["sha256"], now),
            )
        for answered in answers:
            self._advance(database, answered, "read", now)
        self._emit(database, "refresh", "chat:" + draft.seat_id)
        return identifier, True

    def add_message(self, draft: Draft) -> tuple[Message, bool]:
        with self._write() as database:
            identifier, fresh = self._insert(database, draft)
        stored = self.message(identifier)
        if stored is None:
            raise StoreRefusedError("a stored message is missing")
        return stored, fresh

    def message(self, message_id: str) -> Message | None:
        row = self._row(f"SELECT {MESSAGE_COLUMNS} FROM messages WHERE id = ?", (message_id,))
        return None if row is None else _message(row)

    def mark(self, seat_id: str, message_id: str, state: str, at: int) -> bool:
        with self._write() as database:
            if not self._addressed(database, seat_id, message_id):
                return False
            if self._advance(database, message_id, state, min(at, self._now())):
                self._emit(database, "refresh", "chat:" + seat_id)
            return True

    def inbox(self, seat_id: str) -> list[Message]:
        rows = self._rows(
            f"SELECT {MESSAGE_COLUMNS} FROM messages WHERE seat_id = ? "
            "AND sender = 'captain' AND read_at IS NULL ORDER BY rowid",
            (seat_id,),
        )
        return [_message(row) for row in rows]

    def page(
        self,
        seat_id: str,
        *,
        before: int | None = None,
        after: int | None = None,
        limit: int,
    ) -> tuple[list[Message], bool]:
        if after is not None:
            rows = self._rows(
                f"SELECT {MESSAGE_COLUMNS} FROM messages WHERE seat_id = ? AND rowid > ? ORDER BY rowid LIMIT ?",
                (seat_id, after, limit),
            )
            return [_message(row) for row in rows], True
        rows = self._rows(
            f"SELECT {MESSAGE_COLUMNS} FROM messages WHERE seat_id = ? AND rowid < ? ORDER BY rowid DESC LIMIT ?",
            (seat_id, 2**62 if before is None else before, limit + 1),
        )
        older = len(rows) > limit
        return [_message(row) for row in reversed(rows[:limit])], older

    def thread_facts(self, seat_id: str) -> ThreadFacts:
        with self._lock:
            last = self._row(
                f"SELECT {MESSAGE_COLUMNS} FROM messages WHERE seat_id = ? ORDER BY rowid DESC LIMIT 1",
                (seat_id,),
            )
            counts = self._row(
                "SELECT COUNT(*), COUNT(delivered_at), COUNT(read_at), "
                "MAX(CASE WHEN sender = 'captain' THEN rowid END), "
                "MIN(CASE WHEN sender = 'captain' AND delivered_at IS NULL "
                "THEN sent_at END), "
                "MIN(CASE WHEN sender = 'captain' AND read_at IS NULL "
                "THEN delivered_at END) "
                "FROM messages WHERE seat_id = ?",
                (seat_id,),
            )
            first_unread = self._row(
                "SELECT id FROM messages WHERE seat_id = ? AND sender = 'bot' AND rowid > ? ORDER BY rowid LIMIT 1",
                (seat_id, counts[3] or 0),
            )
            seen = self._row(
                "SELECT id, read_at FROM messages WHERE seat_id = ? "
                "AND sender = 'captain' AND read_at IS NOT NULL "
                "ORDER BY rowid DESC LIMIT 1",
                (seat_id,),
            )
            unanswered = self._row(
                "SELECT MIN(sent_at) FROM messages WHERE seat_id = ?1 "
                "AND sender = 'captain' AND id NOT IN ("
                "SELECT answered.value FROM messages AS reply, "
                "json_each(reply.answers_json) AS answered "
                "WHERE reply.seat_id = ?1 AND reply.sender = 'bot')",
                (seat_id,),
            )
        return ThreadFacts(
            last=None if last is None else _message(last),
            total=counts[0],
            delivered=counts[1],
            read=counts[2],
            first_unread=None if first_unread is None else first_unread[0],
            seen_id=None if seen is None else seen[0],
            seen_at=None if seen is None else seen[1],
            undelivered_since=counts[4],
            delivered_unread_since=counts[5],
            unanswered_since=unanswered[0],
        )

    def card(self, global_card_id: str) -> Card | None:
        row = self._row(
            f"SELECT {CARD_COLUMNS} FROM cards WHERE global_card_id = ?",
            (global_card_id,),
        )
        return None if row is None else _card(row)

    def seat_cards(self) -> list[Card]:
        rows = self._rows(f"SELECT {CARD_COLUMNS} FROM cards WHERE origin_kind = 'seat' ORDER BY rowid")
        return [_card(row) for row in rows]

    def save_card(
        self,
        card: Card,
        *,
        fresh_only: bool = False,
        events: Sequence[tuple[str, str]] = (),
        note: Draft | None = None,
    ) -> bool:
        clash = (
            "DO NOTHING"
            if fresh_only
            else (
                "DO UPDATE SET origin_kind = excluded.origin_kind, "
                "ledger_id = excluded.ledger_id, epoch = excluded.epoch, "
                "raw_card_id = excluded.raw_card_id, ask_id = excluded.ask_id, "
                "rev = excluded.rev, payload_json = excluded.payload_json, "
                "state = excluded.state, updated_at = excluded.updated_at"
            )
        )
        with self._write() as database:
            cursor = database.execute(
                f"INSERT INTO cards({CARD_COLUMNS}) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                f"ON CONFLICT(global_card_id) {clash}",
                (
                    card.global_card_id,
                    card.origin_kind,
                    card.ledger_id,
                    card.epoch,
                    card.raw_card_id,
                    card.ask_id,
                    card.rev,
                    _packed(card.payload),
                    card.state,
                    self._now(),
                ),
            )
            if cursor.rowcount == 0:
                return False
            if note is not None:
                with contextlib.suppress(KeyConflictError):
                    self._insert(database, note)
            for kind, entity_id in events:
                self._emit(database, kind, entity_id)
            return True

    def add_blob(self, sha256: str, mime: str, size: int, realm: str) -> Blob:
        now = self._now()
        with self._write() as database:
            database.execute(
                "INSERT INTO blobs(sha256, mime, size_bytes, path, created_at) "
                "VALUES(?, ?, ?, ?, ?) ON CONFLICT(sha256) DO NOTHING",
                (sha256, mime, size, "blobs/" + sha256, now),
            )
            granted = database.execute(
                "INSERT INTO blob_grants(realm, sha256, created_at) "
                "VALUES(?, ?, ?) ON CONFLICT(realm, sha256) DO NOTHING",
                (realm, sha256, now),
            )
            if granted.rowcount > 0:
                self._emit(database, "media", sha256)
        stored = self.blob(sha256)
        if stored is None:
            raise StoreRefusedError("a stored blob is missing")
        return stored

    def blob(self, sha256: str) -> Blob | None:
        row = self._row(
            "SELECT sha256, mime, size_bytes, path, created_at FROM blobs WHERE sha256 = ?",
            (sha256,),
        )
        return None if row is None else Blob(*row)

    def has_grant(self, sha256: str, realm: str | None = None) -> bool:
        if realm is None:
            row = self._row("SELECT 1 FROM blob_grants WHERE sha256 = ? LIMIT 1", (sha256,))
        else:
            row = self._row(
                "SELECT 1 FROM blob_grants JOIN blobs USING(sha256) WHERE realm = ? AND sha256 = ?",
                (realm, sha256),
            )
        return row is not None

    def preference(self, key: str) -> tuple[Any, int] | None:
        row = self._row("SELECT value_json, updated_at FROM preferences WHERE key = ?", (key,))
        return None if row is None else (json.loads(row[0]), int(row[1]))

    def set_preference(self, key: str, value: str) -> None:
        with self._write() as database:
            database.execute(
                "INSERT INTO preferences(key, value_json, updated_at) "
                "VALUES(?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
                "value_json = excluded.value_json, updated_at = excluded.updated_at",
                (key, _packed(value), self._now()),
            )
            self._emit(database, "preferences", f"{key}:{value}")
