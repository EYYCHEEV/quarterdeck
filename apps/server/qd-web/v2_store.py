import contextlib
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from media_store import backends as media

FLEET_FORMAT = "fleet/1"
THEMES = ("system", "light", "dark")
DEFAULT_THEME = "system"
LIFECYCLES = frozenset({"running", "paused", "restarting", "down", "moved"})
DOWN_LIFECYCLES = frozenset({"down", "paused", "moved"})
MACHINE_STATES = ("connected", "syncing", "stale", "offline")
LEDGER_STATES = (
    "claimed_twice",
    "mismatch",
    "down",
    "restarting",
    "offline",
    "stale",
    "syncing",
    "current",
)
TERMINAL_STATES = frozenset({"applied", "superseded", "already_resolved", "expired", "voided", "rejected"})
SETTLING_STATES = TERMINAL_STATES | {"unverifiable"}
RESOLVING_STATES = frozenset({"applied", "already_resolved"})
FENCED_KINDS = frozenset({"card_resolve", "rank_edit"})
FETCH_KIND = "fetch_proof"
COMMAND_KINDS = FENCED_KINDS | {FETCH_KIND}
CREDENTIAL_KINDS = frozenset({"plain", "commander", "machine"})
SEAT_KINDS = frozenset({"plain", "commander"})
PUSH_TIERS = frozenset({"A", "B", "C"})
RECEIPT_STATES = frozenset({"delivered", "read"})
STALE_AFTER = 45
OFFLINE_AFTER = 180
STREAM_GRACE = 10
COMMAND_TTL = 30
UNSUPPORTED = "unsupported_format"
REWOUND = "history_rewound"
DIVERGED = "digest_diverged"
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
HEX_64 = re.compile(r"[0-9a-f]{64}")
ASK_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,28}")
RAW_CARD_ID = re.compile(r"[A-Za-z0-9._-]{1,80}")
SEAT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
MACHINE_UID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
MESSAGE_ID = re.compile(r"[\x21-\x7e]{1,256}")
NONCE = re.compile(r"[A-Za-z0-9_-]{8,80}")
TOKEN_PREFIX = "qdb_"
SNAPSHOT_KEYS = frozenset(
    {
        "format",
        "ledger_id",
        "epoch",
        "seq",
        "fleet",
        "lifecycle",
        "grace_until",
        "moved_to",
        "commander",
        "health",
        "asks",
        "closed_recent",
        "digest",
    }
)
ASK_KEYS = frozenset(
    {
        "id",
        "title",
        "project",
        "stage",
        "stage_name",
        "lifecycle",
        "door",
        "waiting_on",
        "stage_entered_at",
        "sort",
    }
)
CARD_KEYS = frozenset(
    {
        "raw_card_id",
        "rev",
        "effect",
        "offer_hash",
        "what_changed",
        "options",
        "proof",
        "risk",
    }
)
PROJECT_COUNTS = {
    "active": "active",
    "waiting": "waiting",
    "stalled": "stalled",
    "done": "done",
}
STATE_SCHEMA = (
    (
        "CREATE TABLE IF NOT EXISTS bot_credentials("
        "credential_id TEXT PRIMARY KEY, token_sha256 TEXT NOT NULL UNIQUE, "
        "kind TEXT NOT NULL, seat_id TEXT, realm TEXT, machine_uid TEXT, "
        "push_tier TEXT NOT NULL, label TEXT NOT NULL, created_at INTEGER NOT NULL, "
        "revoked_at INTEGER) STRICT"
    ),
    (
        "CREATE TABLE IF NOT EXISTS machines("
        "machine_uid TEXT PRIMARY KEY, label TEXT NOT NULL, session_nonce TEXT, "
        "session_started_at INTEGER, heard_at INTEGER, "
        "stream_open INTEGER NOT NULL DEFAULT 0, stream_closed_at INTEGER, "
        "fenced_at INTEGER, created_at INTEGER NOT NULL) STRICT"
    ),
    (
        "CREATE TABLE IF NOT EXISTS ledger_bindings("
        "ledger_id TEXT PRIMARY KEY, machine_uid TEXT NOT NULL, "
        "highest_seen_epoch INTEGER NOT NULL, highest_seen_seq INTEGER NOT NULL, "
        "highest_seen_digest TEXT NOT NULL, mismatch_reason TEXT, "
        "session_nonce TEXT, assigned_epoch INTEGER, "
        "updated_at INTEGER NOT NULL) STRICT"
    ),
    (
        "CREATE TABLE IF NOT EXISTS ledger_claimers("
        "ledger_id TEXT NOT NULL, machine_uid TEXT NOT NULL, "
        "claimed_at INTEGER NOT NULL, "
        "PRIMARY KEY(ledger_id, machine_uid)) STRICT"
    ),
    (
        "CREATE TABLE IF NOT EXISTS chat_receipts("
        "seat_id TEXT NOT NULL, msg_id TEXT NOT NULL, delivered_at INTEGER, "
        "read_at INTEGER, answered_at INTEGER, PRIMARY KEY(seat_id, msg_id)) STRICT"
    ),
    (
        "CREATE TABLE IF NOT EXISTS pending_commands("
        "request_key TEXT PRIMARY KEY, command_kind TEXT NOT NULL, "
        "machine_uid TEXT NOT NULL, ledger_id TEXT NOT NULL, epoch INTEGER NOT NULL, "
        "ask_id TEXT NOT NULL, raw_card_id TEXT, payload_sha256 TEXT NOT NULL, "
        "payload_json TEXT NOT NULL, envelope_json TEXT NOT NULL, fence_json TEXT, "
        "fence_sig TEXT, expires_at_unix INTEGER NOT NULL, "
        "created_at INTEGER NOT NULL, fence_dispatched_at INTEGER) STRICT"
    ),
    (
        "CREATE TABLE IF NOT EXISTS answer_receipts("
        "request_key TEXT PRIMARY KEY, command_kind TEXT NOT NULL, "
        "ledger_id TEXT NOT NULL, epoch INTEGER NOT NULL, ask_id TEXT NOT NULL, "
        "raw_card_id TEXT, payload_sha256 TEXT NOT NULL, payload_json TEXT NOT NULL, "
        "answer_state TEXT NOT NULL, detail_json TEXT NOT NULL, recorded_at_unix INTEGER NOT NULL) STRICT"
    ),
    (
        "CREATE TABLE IF NOT EXISTS preferences("
        "key TEXT PRIMARY KEY, value_json TEXT NOT NULL, "
        "updated_at INTEGER NOT NULL) STRICT"
    ),
)
PROJECTION_SCHEMA = (
    (
        "CREATE TABLE IF NOT EXISTS fleet_snapshots("
        "ledger_id TEXT PRIMARY KEY, machine_uid TEXT NOT NULL, epoch INTEGER NOT NULL, "
        "seq INTEGER NOT NULL, digest TEXT NOT NULL, fleet TEXT NOT NULL, "
        "lifecycle TEXT NOT NULL, grace_until INTEGER, commander_json TEXT NOT NULL, "
        "health_json TEXT NOT NULL, installed_at INTEGER NOT NULL) STRICT"
    ),
    (
        "CREATE TABLE IF NOT EXISTS fleet_asks("
        "ledger_id TEXT NOT NULL, epoch INTEGER NOT NULL, ask_id TEXT NOT NULL, "
        "position INTEGER NOT NULL, ask_json TEXT NOT NULL, "
        "PRIMARY KEY(ledger_id, ask_id)) STRICT"
    ),
    (
        "CREATE TABLE IF NOT EXISTS fleet_cards("
        "global_card_id TEXT PRIMARY KEY, ledger_id TEXT NOT NULL, "
        "epoch INTEGER NOT NULL, ask_id TEXT NOT NULL, raw_card_id TEXT NOT NULL, "
        "rev INTEGER NOT NULL, offer_hash TEXT NOT NULL, "
        "card_json TEXT NOT NULL) STRICT"
    ),
)
BINDING_SELECT = (
    "SELECT b.ledger_id, b.machine_uid, b.highest_seen_epoch, "
    "b.highest_seen_seq, b.highest_seen_digest, "
    "(SELECT c.machine_uid FROM ledger_claimers c WHERE c.ledger_id = b.ledger_id "
    "ORDER BY c.claimed_at, c.rowid LIMIT 1), "
    "b.mismatch_reason, b.session_nonce, b.assigned_epoch FROM ledger_bindings b"
)
PENDING_SELECT = (
    "SELECT request_key, command_kind, machine_uid, ledger_id, epoch, ask_id, "
    "raw_card_id, payload_sha256, payload_json, envelope_json, fence_json, "
    "expires_at_unix, created_at FROM pending_commands"
)
RECEIPT_SELECT = (
    "SELECT request_key, command_kind, ledger_id, epoch, ask_id, "
    "raw_card_id, payload_sha256, answer_state, detail_json FROM answer_receipts"
)

Notify = Callable[[str, dict[str, object]], None]
AnswerKey = tuple[str, int, str, int, str]


class StoreRefusedError(ValueError):
    pass


@dataclass(frozen=True)
class Binding:
    ledger_id: str
    machine_uid: str
    epoch: int
    seq: int
    digest: str
    claimed_twice_by: str | None = None
    mismatch_reason: str | None = None
    session_nonce: str | None = None
    assigned_epoch: int | None = None


@dataclass(frozen=True)
class Decision:
    outcome: str
    reason: str = ""


@dataclass(frozen=True)
class Marks:
    delivered_at: int | None = None
    read_at: int | None = None
    answered_at: int | None = None

    @property
    def state(self) -> str:
        if self.read_at is not None:
            return "read"
        return "sent" if self.delivered_at is None else "delivered"


@dataclass(frozen=True)
class Credential:
    credential_id: str
    kind: str
    seat_id: str | None
    realm: str | None
    machine_uid: str | None
    push_tier: str
    label: str


@dataclass(frozen=True)
class Blob:
    sha256: str
    mime: str
    size_bytes: int
    realm: str
    path: str | None


@dataclass(frozen=True)
class Receipt:
    request_key: str
    command_kind: str
    ledger_id: str
    epoch: int
    ask_id: str
    raw_card_id: str | None
    payload_sha256: str
    answer_state: str
    detail: dict[str, object]


@dataclass(frozen=True)
class Pending:
    request_key: str
    command_kind: str
    machine_uid: str
    ledger_id: str
    epoch: int
    ask_id: str
    raw_card_id: str | None
    payload_sha256: str
    payload: dict[str, object]
    envelope: dict[str, object]
    fence: dict[str, object] | None
    expires_at_unix: int
    created_at: int


@dataclass(frozen=True)
class Ingest:
    outcome: str
    reason: str
    ledger_id: str
    ledger_state: str
    epoch: int
    seq: int
    fences: tuple[dict[str, object], ...] = ()

    def acknowledgement(self) -> dict[str, object]:
        return {
            "outcome": self.outcome,
            "reason": self.reason,
            "ledgerId": self.ledger_id,
            "ledgerState": self.ledger_state,
            "highestSeen": {"epoch": self.epoch, "seq": self.seq},
            "fences": list(self.fences),
        }


def canonical_json(value: object) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def snapshot_digest(snapshot: Mapping[str, object]) -> str:
    body = {name: value for name, value in snapshot.items() if name != "digest"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def as_int(value: object) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise StoreRefusedError("an integer is required")


def as_text(value: object) -> str:
    if isinstance(value, str):
        return value
    raise StoreRefusedError("a string is required")


def iso_time(moment: int | None) -> str | None:
    if moment is None:
        return None
    stamp = datetime.fromtimestamp(moment, UTC).isoformat(timespec="seconds")
    return stamp.replace("+00:00", "Z")


def grace_seconds(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return 0
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return int(parsed.timestamp())
    return 0


def machine_state(
    now: float,
    heard_at: int | None,
    stream_open: bool,
    stream_closed_at: int | None,
    session_started_at: int | None,
) -> str:
    if heard_at is None:
        return "offline"
    silent = now - heard_at
    session_active = session_started_at is not None and (
        stream_closed_at is None or session_started_at >= stream_closed_at
    )
    if not stream_open and session_active and silent < STALE_AFTER:
        return "syncing"
    if silent > OFFLINE_AFTER:
        return "offline"
    if not stream_open and (stream_closed_at is None or now - stream_closed_at > STREAM_GRACE):
        return "offline"
    if silent >= STALE_AFTER:
        return "stale"
    return "connected" if stream_open else "syncing"


def restart_grace(lifecycle: str | None, grace_until: int | None, now: float) -> bool:
    return lifecycle == "restarting" and grace_until is not None and now < grace_until


def waiter_down_since(lifecycle: str | None, health: Mapping[str, object]) -> str | None:
    since = health.get("since")
    if lifecycle != "running" or health.get("commander_waiter") != "down" or not isinstance(since, str):
        return None
    return since


def ledger_state(
    *,
    claimed_twice: bool,
    mismatch: bool,
    lifecycle: str | None,
    grace_until: int | None,
    now: float,
    machine: str,
    installed: bool,
    fences_pending: bool,
) -> str:
    if claimed_twice:
        return "claimed_twice"
    if mismatch:
        return "mismatch"
    if lifecycle in DOWN_LIFECYCLES:
        return "down"
    if lifecycle == "restarting":
        return "restarting" if restart_grace(lifecycle, grace_until, now) else "down"
    if machine != "connected":
        return machine
    if not installed or fences_pending:
        return "syncing"
    return "current" if lifecycle == "running" else "mismatch"


def ingest_decision(
    binding: Binding | None,
    machine_uid: str,
    session_nonce: str,
    epoch: int,
    seq: int,
    digest: str,
) -> Decision:
    if binding is None:
        return Decision("bind")
    if binding.machine_uid != machine_uid:
        return Decision("claimed_twice", "second_machine")
    if binding.claimed_twice_by is not None:
        return Decision("claimed_twice", "awaiting_fence")
    if binding.mismatch_reason not in (None, UNSUPPORTED):
        assigned = binding.assigned_epoch
        if assigned is not None and epoch >= assigned:
            return Decision("advance", "epoch_assigned")
        return Decision("mismatch", str(binding.mismatch_reason))
    seen = (epoch, seq)
    high = (binding.epoch, binding.seq)
    if seen < high:
        if binding.session_nonce != session_nonce:
            return Decision("mismatch", REWOUND)
        return Decision("late")
    if seen == high:
        if digest != binding.digest:
            return Decision("mismatch", DIVERGED)
        return Decision("refresh")
    return Decision("advance")


def advance_marks(marks: Marks, state: str, at: int) -> Marks:
    delivered = marks.delivered_at
    read = marks.read_at
    answered = marks.answered_at
    if delivered is None:
        delivered = at
    if state in ("read", "answered") and read is None:
        read = max(at, delivered)
    if state == "answered" and answered is None and read is not None:
        answered = max(at, read)
    return Marks(delivered, read, answered)


def _texts(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _objects(value: object, keys: frozenset[str]) -> bool:
    return isinstance(value, list) and all(isinstance(item, dict) and keys <= set(item) for item in value)


def _card_problem(card: object) -> bool:
    if not isinstance(card, dict) or not set(card) >= CARD_KEYS:
        return True
    raw = card["raw_card_id"]
    offer = card["offer_hash"]
    proofs = card["proof"]
    return (
        not isinstance(raw, str)
        or RAW_CARD_ID.fullmatch(raw) is None
        or not is_int(card["rev"])
        or not isinstance(card["effect"], str)
        or not isinstance(offer, str)
        or HEX_64.fullmatch(offer) is None
        or not _texts(card["what_changed"])
        or not _objects(card["options"], frozenset({"key", "label", "door"}))
        or not _objects(proofs, frozenset({"kind", "label", "sha256", "bytes", "verified"}))
        or not _objects(card["risk"], frozenset({"axis", "level", "source", "detail"}))
    )


def _ask_problem(ask: object) -> bool:
    if not isinstance(ask, dict) or not set(ask) >= ASK_KEYS:
        return True
    identifier = ask["id"]
    sort = ask["sort"]
    return (
        not isinstance(identifier, str)
        or ASK_ID.fullmatch(identifier) is None
        or not all(isinstance(ask[name], str) for name in ("title", "project", "stage_name", "lifecycle", "door"))
        or not isinstance(ask["waiting_on"], str)
        or not is_int(ask["stage"])
        or not isinstance(sort, list)
        or len(sort) != 4
        or not all(is_int(item) for item in sort)
        or ("card" in ask and ask["card"] is not None and _card_problem(ask["card"]))
    )


def snapshot_problem(snapshot: Mapping[str, object]) -> str | None:
    if snapshot.get("format") != FLEET_FORMAT:
        return UNSUPPORTED
    if set(snapshot) != SNAPSHOT_KEYS:
        return "invalid"
    ledger_id = snapshot["ledger_id"]
    commander = snapshot["commander"]
    asks = snapshot["asks"]
    digest = snapshot["digest"]
    if (
        not isinstance(ledger_id, str)
        or UUID.fullmatch(ledger_id) is None
        or not is_int(snapshot["epoch"])
        or not is_int(snapshot["seq"])
        or as_int(snapshot["epoch"]) < 0
        or as_int(snapshot["seq"]) < 0
        or not isinstance(snapshot["fleet"], str)
        or snapshot["lifecycle"] not in LIFECYCLES
        or not isinstance(commander, dict)
        or not isinstance(commander.get("seat_id"), str)
        or commander.get("home") not in ("local", "hosted")
        or not isinstance(snapshot["health"], dict)
        or not isinstance(snapshot["closed_recent"], list)
        or not isinstance(asks, list)
        or any(_ask_problem(ask) for ask in asks)
        or len({ask["id"] for ask in asks}) != len(asks)
    ):
        return "invalid"
    if not isinstance(digest, str) or digest != snapshot_digest(snapshot):
        return "bad_digest"
    return None


def listed_proofs(snapshot: Mapping[str, object]) -> list[media.ManifestEntry]:
    entries: list[media.ManifestEntry] = []
    asks = snapshot["asks"]
    for ask in asks if isinstance(asks, list) else []:
        card = ask.get("card") if isinstance(ask, dict) else None
        proofs = card.get("proof") if isinstance(card, dict) else None
        for proof in proofs if isinstance(proofs, list) else []:
            sha256, size, label = proof.get("sha256"), proof.get("bytes"), proof.get("label")
            if (
                isinstance(sha256, str)
                and HEX_64.fullmatch(sha256) is not None
                and is_int(size)
                and as_int(size) >= 0
                and isinstance(label, str)
            ):
                entries.append(media.ManifestEntry(sha256, as_int(size), label))
    return entries


def fleet_card_id(ledger_id: str, epoch: int, raw_card_id: str) -> str:
    return f"fleet:{ledger_id}:{epoch}:{raw_card_id}"


def ask_global_id(ledger_id: str, epoch: int, ask_id: str) -> str:
    return f"{ledger_id}:{epoch}:{ask_id}"


def _open(path: Path, schema: Sequence[str]) -> sqlite3.Connection:
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    os.close(descriptor)
    os.chmod(path, 0o600)
    connection = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=FULL")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=5000")
    for statement in schema:
        connection.execute(statement)
    return connection


def _loaded(text: object) -> dict[str, object]:
    value = json.loads(str(text))
    if not isinstance(value, dict):
        raise StoreRefusedError("stored document is not an object")
    return value


def _optional_int(value: object) -> int | None:
    return None if value is None else int(str(value))


def _optional_text(value: object) -> str | None:
    return None if value is None else str(value)


class V2Store:
    def __init__(
        self,
        state_path: str | os.PathLike[str],
        projection_path: str | os.PathLike[str],
        *,
        clock: Callable[[], float] = time.time,
        notify: Notify | None = None,
    ) -> None:
        self.state_path = Path(state_path)
        self.projection_path = Path(projection_path)
        self._clock = clock
        self._notify = notify
        self._state_lock = threading.RLock()
        self._projection_lock = threading.RLock()
        self._state = _open(self.state_path, STATE_SCHEMA)
        self.catalog = media.MediaCatalog(self.state_path)
        self._projection = _open(self.projection_path, PROJECTION_SCHEMA)
        self._watched: dict[str, str] = {}

    def close(self) -> None:
        with self._state_lock, self._projection_lock:
            self._state.close()
            self.catalog.close()
            self._projection.close()

    def set_notify(self, notify: Notify | None) -> None:
        self._notify = notify

    def _now(self) -> int:
        return int(self._clock())

    def _ledger_states(self) -> dict[str, str]:
        return {
            str(row[0]): self.ledger_status(str(row[0]))
            for row in self._state_rows("SELECT ledger_id FROM ledger_bindings ORDER BY ledger_id")
        }

    def _announce(self, states: dict[str, str]) -> None:
        self._watched = states
        if self._notify is not None:
            self._notify("fleets", {})

    def _emit(self, kind: str, data: dict[str, object]) -> None:
        if kind == "fleets":
            self._announce(self._ledger_states())
        elif self._notify is not None:
            self._notify(kind, data)

    def watch_states(self) -> bool:
        states = self._ledger_states()
        if states == self._watched:
            return False
        self._announce(states)
        return True

    @contextlib.contextmanager
    def _write_state(self) -> Iterator[sqlite3.Connection]:
        with self._state_lock:
            self._state.execute("BEGIN IMMEDIATE")
            try:
                yield self._state
            except BaseException:
                self._state.execute("ROLLBACK")
                raise
            self._state.execute("COMMIT")

    @contextlib.contextmanager
    def _write_projection(self) -> Iterator[sqlite3.Connection]:
        with self._projection_lock:
            self._projection.execute("BEGIN IMMEDIATE")
            try:
                yield self._projection
            except BaseException:
                self._projection.execute("ROLLBACK")
                raise
            self._projection.execute("COMMIT")

    def _state_rows(self, statement: str, *values: object) -> list[tuple[object, ...]]:
        with self._state_lock:
            return list(self._state.execute(statement, values))

    def _projection_rows(self, statement: str, *values: object) -> list[tuple[object, ...]]:
        with self._projection_lock:
            return list(self._projection.execute(statement, values))

    def drop_projection(self) -> None:
        with self._projection_lock:
            self._projection.close()
            for suffix in ("", "-wal", "-shm"):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(str(self.projection_path) + suffix)
            self._projection = _open(self.projection_path, PROJECTION_SCHEMA)
        self._emit("fleets", {})

    def mint_credential(
        self,
        kind: str,
        *,
        label: str,
        seat_id: str | None = None,
        machine_uid: str | None = None,
        push_tier: str = "B",
    ) -> tuple[str, str]:
        if kind not in CREDENTIAL_KINDS or push_tier not in PUSH_TIERS or not label:
            raise StoreRefusedError("credential scope is invalid")
        realm: str | None = None
        if kind == "machine":
            if seat_id is not None or machine_uid is None or MACHINE_UID.fullmatch(machine_uid) is None:
                raise StoreRefusedError("credential scope is invalid")
        else:
            if machine_uid is not None or seat_id is None or SEAT_ID.fullmatch(seat_id) is None:
                raise StoreRefusedError("credential scope is invalid")
            realm = f"seat:{seat_id}"
        credential_id = secrets.token_hex(8)
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        now = self._now()
        with self._write_state() as state:
            state.execute(
                "INSERT INTO bot_credentials VALUES(?,?,?,?,?,?,?,?,?,NULL)",
                (
                    credential_id,
                    digest,
                    kind,
                    seat_id,
                    realm,
                    machine_uid,
                    push_tier,
                    label,
                    now,
                ),
            )
            if machine_uid is not None:
                state.execute(
                    "INSERT INTO machines(machine_uid, label, created_at) "
                    "VALUES(?,?,?) ON CONFLICT(machine_uid) DO UPDATE SET "
                    "label = excluded.label, fenced_at = NULL",
                    (machine_uid, label, now),
                )
        return credential_id, token

    def revoke_credential(self, credential_id: str) -> bool:
        with self._write_state() as state:
            changed = state.execute(
                "UPDATE bot_credentials SET revoked_at = ? WHERE credential_id = ? AND revoked_at IS NULL",
                (self._now(), credential_id),
            ).rowcount
        return changed == 1

    def authenticate(self, token: str) -> Credential | None:
        if not token.startswith(TOKEN_PREFIX) or not token.isascii():
            return None
        digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        rows = self._state_rows(
            "SELECT credential_id, kind, seat_id, realm, machine_uid, push_tier, "
            "label FROM bot_credentials WHERE token_sha256 = ? "
            "AND revoked_at IS NULL",
            digest,
        )
        if not rows:
            return None
        row = rows[0]
        return Credential(
            str(row[0]),
            str(row[1]),
            _optional_text(row[2]),
            _optional_text(row[3]),
            _optional_text(row[4]),
            str(row[5]),
            str(row[6]),
        )

    def credentials(self) -> list[dict[str, object]]:
        rows = self._state_rows(
            "SELECT credential_id, kind, seat_id, realm, machine_uid, push_tier, "
            "label, created_at, revoked_at FROM bot_credentials "
            "ORDER BY created_at, credential_id"
        )
        return [
            {
                "credentialId": row[0],
                "kind": row[1],
                "seatId": row[2],
                "realm": row[3],
                "machineUid": row[4],
                "pushTier": row[5],
                "label": row[6],
                "createdAt": row[7],
                "revokedAt": row[8],
            }
            for row in rows
        ]

    def enrolment(self, seat_id: str) -> tuple[str, int] | None:
        rows = self._state_rows(
            "SELECT push_tier, (SELECT MIN(created_at) FROM bot_credentials "
            "WHERE seat_id = ?1) FROM bot_credentials WHERE seat_id = ?1 "
            "AND revoked_at IS NULL ORDER BY created_at DESC LIMIT 1",
            seat_id,
        )
        return (str(rows[0][0]), int(str(rows[0][1]))) if rows else None

    def heard(self, machine_uid: str) -> None:
        with self._write_state() as state:
            state.execute(
                "UPDATE machines SET heard_at = ? WHERE machine_uid = ?",
                (self._now(), machine_uid),
            )

    def stream_opened(self, machine_uid: str) -> None:
        with self._write_state() as state:
            state.execute(
                "UPDATE machines SET stream_open = stream_open + 1, heard_at = ? WHERE machine_uid = ?",
                (self._now(), machine_uid),
            )
        self._emit("fleets", {})

    def stream_closed(self, machine_uid: str) -> None:
        with self._write_state() as state:
            state.execute(
                "UPDATE machines SET stream_open = MAX(stream_open - 1, 0), stream_closed_at = ?, "
                "session_started_at = NULL WHERE machine_uid = ?",
                (self._now(), machine_uid),
            )
        self._emit("fleets", {})

    def reset_streams(self) -> None:
        with self._write_state() as state:
            state.execute(
                "UPDATE machines SET stream_open = 0, stream_closed_at = ?, session_started_at = NULL "
                "WHERE stream_open > 0",
                (self._now(),),
            )

    def fence_machine(self, machine_uid: str) -> dict[str, object]:
        now = self._now()
        disowned: list[str] = []
        with self._write_state() as state:
            known = state.execute("SELECT 1 FROM machines WHERE machine_uid = ?", (machine_uid,)).fetchone()
            if known is None:
                raise StoreRefusedError("machine is unknown")
            state.execute(
                "UPDATE machines SET fenced_at = ?, stream_open = 0, stream_closed_at = ?, "
                "session_started_at = NULL WHERE machine_uid = ?",
                (now, now, machine_uid),
            )
            revoked = state.execute(
                "UPDATE bot_credentials SET revoked_at = ? WHERE machine_uid = ? AND revoked_at IS NULL",
                (now, machine_uid),
            ).rowcount
            owned = state.execute(BINDING_SELECT + " WHERE b.machine_uid = ?", (machine_uid,)).fetchall()
            heirs = [
                (binding.ledger_id, binding.claimed_twice_by)
                for binding in map(self._binding, owned)
                if binding.claimed_twice_by is not None
            ]
            for ledger_id, heir in heirs:
                state.execute(
                    "UPDATE ledger_bindings SET machine_uid = ?, "
                    "session_nonce = NULL, updated_at = ? WHERE ledger_id = ?",
                    (heir, now, ledger_id),
                )
                state.execute(
                    "DELETE FROM ledger_claimers WHERE ledger_id = ? AND machine_uid = ?",
                    (ledger_id, heir),
                )
                disowned.extend(self._disown_commands(state, ledger_id, now))
            released = state.execute(
                "SELECT COUNT(*) FROM ledger_claimers c WHERE c.machine_uid = ?1 "
                "AND NOT EXISTS (SELECT 1 FROM ledger_claimers o "
                "WHERE o.ledger_id = c.ledger_id AND o.machine_uid != ?1)",
                (machine_uid,),
            ).fetchone()[0]
            state.execute("DELETE FROM ledger_claimers WHERE machine_uid = ?", (machine_uid,))
        for request_key in disowned:
            self._emit("answer", {"requestKey": request_key, "answerState": "unverifiable"})
        self._emit("fleets", {})
        return {
            "machineUid": machine_uid,
            "revokedCredentials": revoked,
            "releasedLedgers": released,
            "movedLedgers": len(heirs),
        }

    def assign_epoch(self, ledger_id: str) -> int:
        with self._write_state() as state:
            row = state.execute(
                "SELECT highest_seen_epoch, assigned_epoch FROM ledger_bindings WHERE ledger_id = ?",
                (ledger_id,),
            ).fetchone()
            if row is None:
                raise StoreRefusedError("ledger is unknown")
            assigned = max(int(row[0]), int(row[1] or 0)) + 1
            state.execute(
                "UPDATE ledger_bindings SET assigned_epoch = ?, updated_at = ? WHERE ledger_id = ?",
                (assigned, self._now(), ledger_id),
            )
        return assigned

    def binding(self, ledger_id: str) -> Binding | None:
        rows = self._state_rows(BINDING_SELECT + " WHERE b.ledger_id = ?", ledger_id)
        return self._binding(rows[0]) if rows else None

    @staticmethod
    def _binding(row: tuple[object, ...]) -> Binding:
        return Binding(
            str(row[0]),
            str(row[1]),
            int(str(row[2])),
            int(str(row[3])),
            str(row[4]),
            _optional_text(row[5]),
            _optional_text(row[6]),
            _optional_text(row[7]),
            _optional_int(row[8]),
        )

    def _note_session(self, state: sqlite3.Connection, machine_uid: str, nonce: str, now: int) -> None:
        state.execute(
            "UPDATE machines SET heard_at = ?, "
            "session_started_at = CASE WHEN session_nonce IS ? "
            "THEN session_started_at ELSE ? END, session_nonce = ? "
            "WHERE machine_uid = ?",
            (now, nonce, now, nonce, machine_uid),
        )

    def _flag_unsupported(self, machine_uid: str, snapshot: Mapping[str, object]) -> Ingest:
        ledger_id = snapshot.get("ledger_id")
        if not isinstance(ledger_id, str):
            return Ingest("mismatch", UNSUPPORTED, "", "mismatch", 0, 0)
        now = self._now()
        with self._write_state() as state:
            bound = state.execute(
                "SELECT machine_uid, highest_seen_epoch, highest_seen_seq FROM ledger_bindings WHERE ledger_id = ?",
                (ledger_id,),
            ).fetchone()
            if bound is None:
                return Ingest("mismatch", UNSUPPORTED, ledger_id, "mismatch", 0, 0)
            outcome = "mismatch" if bound[0] == machine_uid else "claimed_twice"
            if outcome == "claimed_twice":
                state.execute(
                    "INSERT OR IGNORE INTO ledger_claimers VALUES(?,?,?)",
                    (ledger_id, machine_uid, now),
                )
            else:
                state.execute(
                    "UPDATE ledger_bindings SET mismatch_reason = ?, "
                    "updated_at = ? WHERE ledger_id = ? "
                    "AND mismatch_reason IS NULL AND NOT EXISTS "
                    "(SELECT 1 FROM ledger_claimers c "
                    "WHERE c.ledger_id = ledger_bindings.ledger_id)",
                    (UNSUPPORTED, now, ledger_id),
                )
        return Ingest(outcome, UNSUPPORTED, ledger_id, outcome, int(bound[1]), int(bound[2]))

    def ingest_snapshot(
        self,
        machine_uid: str,
        session_nonce: str,
        snapshot: Mapping[str, object],
    ) -> Ingest:
        if NONCE.fullmatch(session_nonce) is None:
            raise StoreRefusedError("session nonce is invalid")
        problem = snapshot_problem(snapshot)
        if problem == UNSUPPORTED:
            refused = self._flag_unsupported(machine_uid, snapshot)
            self._emit("fleets", {})
            return refused
        if problem is not None:
            raise StoreRefusedError(f"snapshot is {problem}")
        ledger_id = as_text(snapshot["ledger_id"])
        epoch = as_int(snapshot["epoch"])
        seq = as_int(snapshot["seq"])
        digest = as_text(snapshot["digest"])
        now = self._now()
        with self._write_state() as state:
            row = state.execute(BINDING_SELECT + " WHERE b.ledger_id = ?", (ledger_id,)).fetchone()
            binding = None if row is None else self._binding(row)
            decision = ingest_decision(binding, machine_uid, session_nonce, epoch, seq, digest)
            self._note_session(state, machine_uid, session_nonce, now)
            new_session = binding is None or binding.session_nonce != session_nonce
            if decision.outcome == "bind":
                state.execute(
                    "INSERT INTO ledger_bindings VALUES(?,?,?,?,?,NULL,?,NULL,?)",
                    (ledger_id, machine_uid, epoch, seq, digest, session_nonce, now),
                )
            elif decision.reason == "second_machine":
                state.execute(
                    "INSERT OR IGNORE INTO ledger_claimers VALUES(?,?,?)",
                    (ledger_id, machine_uid, now),
                )
            elif decision.outcome == "mismatch":
                state.execute(
                    "UPDATE ledger_bindings SET mismatch_reason = ?, updated_at = ? WHERE ledger_id = ?",
                    (decision.reason, now, ledger_id),
                )
            elif decision.outcome == "refresh":
                state.execute(
                    "UPDATE ledger_bindings SET session_nonce = ?, "
                    "mismatch_reason = NULL, updated_at = ? WHERE ledger_id = ?",
                    (session_nonce, now, ledger_id),
                )
            elif decision.outcome == "advance":
                state.execute(
                    "UPDATE ledger_bindings SET highest_seen_epoch = ?, "
                    "highest_seen_seq = ?, highest_seen_digest = ?, "
                    "session_nonce = ?, mismatch_reason = NULL, "
                    "assigned_epoch = NULL, updated_at = ? WHERE ledger_id = ?",
                    (epoch, seq, digest, session_nonce, now, ledger_id),
                )
            fences: tuple[dict[str, object], ...] = ()
            if decision.outcome in ("bind", "refresh", "advance"):
                fences = self._due_fences(state, ledger_id, now, new_session)
        installing = decision.outcome in ("bind", "advance") or (
            decision.outcome == "refresh" and self._installed(ledger_id) != (machine_uid, epoch, seq, digest)
        )
        if installing:
            self._install(machine_uid, snapshot, now)
            self.catalog.sync_manifest(ledger_id, listed_proofs(snapshot))
        if decision.outcome in ("bind", "refresh", "advance"):
            self.settle_fetches(now, ledger_id)
        seen = self.binding(ledger_id)
        frozen = None if binding is None else (binding.claimed_twice_by, binding.mismatch_reason)
        if (
            installing
            or seen is None
            or frozen
            != (
                seen.claimed_twice_by,
                seen.mismatch_reason,
            )
        ):
            self._emit("fleets", {})
        return Ingest(
            decision.outcome,
            decision.reason,
            ledger_id,
            self.ledger_status(ledger_id),
            epoch if seen is None else seen.epoch,
            seq if seen is None else seen.seq,
            fences,
        )

    def _due_fences(
        self,
        state: sqlite3.Connection,
        ledger_id: str,
        now: int,
        new_session: bool,
    ) -> tuple[dict[str, object], ...]:
        rows = state.execute(
            "SELECT request_key, fence_json, expires_at_unix FROM pending_commands "
            "WHERE ledger_id = ? AND fence_json IS NOT NULL ORDER BY created_at",
            (ledger_id,),
        ).fetchall()
        due = [row for row in rows if new_session or int(row[2]) <= now]
        for row in due:
            state.execute(
                "UPDATE pending_commands SET fence_dispatched_at = ? WHERE request_key = ?",
                (now, row[0]),
            )
        return tuple(_loaded(row[1]) for row in due)

    def _installed(self, ledger_id: str) -> tuple[str, int, int, str] | None:
        rows = self._projection_rows(
            "SELECT machine_uid, epoch, seq, digest FROM fleet_snapshots WHERE ledger_id = ?",
            ledger_id,
        )
        if not rows:
            return None
        return str(rows[0][0]), int(str(rows[0][1])), int(str(rows[0][2])), str(rows[0][3])

    def _install(self, machine_uid: str, snapshot: Mapping[str, object], now: int) -> None:
        ledger_id = as_text(snapshot["ledger_id"])
        epoch = as_int(snapshot["epoch"])
        asks = snapshot["asks"]
        if not isinstance(asks, list):
            raise StoreRefusedError("snapshot is invalid")
        with self._write_projection() as projection:
            for table in (
                "DELETE FROM fleet_snapshots WHERE ledger_id = ?",
                "DELETE FROM fleet_asks WHERE ledger_id = ?",
                "DELETE FROM fleet_cards WHERE ledger_id = ?",
            ):
                projection.execute(table, (ledger_id,))
            projection.execute(
                "INSERT INTO fleet_snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ledger_id,
                    machine_uid,
                    epoch,
                    as_int(snapshot["seq"]),
                    as_text(snapshot["digest"]),
                    as_text(snapshot["fleet"]),
                    as_text(snapshot["lifecycle"]),
                    grace_seconds(snapshot["grace_until"]),
                    canonical_json(snapshot["commander"]),
                    canonical_json(snapshot["health"]),
                    now,
                ),
            )
            for position, ask in enumerate(asks):
                card = ask.get("card")
                body = {name: value for name, value in ask.items() if name != "card"}
                projection.execute(
                    "INSERT INTO fleet_asks VALUES(?,?,?,?,?)",
                    (ledger_id, epoch, ask["id"], position, canonical_json(body)),
                )
                if card is not None:
                    projection.execute(
                        "INSERT INTO fleet_cards VALUES(?,?,?,?,?,?,?,?)",
                        (
                            fleet_card_id(ledger_id, epoch, card["raw_card_id"]),
                            ledger_id,
                            epoch,
                            ask["id"],
                            card["raw_card_id"],
                            card["rev"],
                            card["offer_hash"],
                            canonical_json(card),
                        ),
                    )

    def _machine_rows(self) -> list[tuple[object, ...]]:
        return self._state_rows(
            "SELECT machine_uid, label, heard_at, stream_open, stream_closed_at, "
            "session_started_at, fenced_at FROM machines ORDER BY label, machine_uid"
        )

    @staticmethod
    def _machine_state(row: tuple[object, ...], now: float) -> str:
        if row[6] is not None:
            return "offline"
        return machine_state(
            now,
            _optional_int(row[2]),
            int(str(row[3])) > 0,
            _optional_int(row[4]),
            _optional_int(row[5]),
        )

    def _ledger_facts(self, binding: Binding, machine: str, now: float) -> tuple[str, dict[str, object] | None]:
        rows = self._projection_rows(
            "SELECT epoch, seq, digest, fleet, lifecycle, grace_until, "
            "commander_json, machine_uid FROM fleet_snapshots WHERE ledger_id = ?",
            binding.ledger_id,
        )
        installed: dict[str, object] | None = None
        lifecycle: str | None = None
        grace: int | None = None
        current = False
        if rows:
            row = rows[0]
            lifecycle = str(row[4])
            grace = _optional_int(row[5])
            installed = {
                "epoch": int(str(row[0])),
                "seq": int(str(row[1])),
                "fleet": str(row[3]),
                "commander": _loaded(row[6]),
            }
            current = binding.session_nonce is not None and (
                str(row[7]),
                int(str(row[0])),
                int(str(row[1])),
                str(row[2]),
            ) == (binding.machine_uid, binding.epoch, binding.seq, binding.digest)
        fences = self._state_rows(
            "SELECT 1 FROM pending_commands WHERE ledger_id = ? AND fence_dispatched_at IS NOT NULL LIMIT 1",
            binding.ledger_id,
        )
        state = ledger_state(
            claimed_twice=binding.claimed_twice_by is not None,
            mismatch=binding.mismatch_reason is not None,
            lifecycle=lifecycle,
            grace_until=grace,
            now=now,
            machine=machine,
            installed=current,
            fences_pending=bool(fences),
        )
        return state, installed

    def ledger_status(self, ledger_id: str) -> str:
        binding = self.binding(ledger_id)
        if binding is None:
            return "offline"
        now = self._clock()
        machine = "offline"
        for row in self._machine_rows():
            if row[0] == binding.machine_uid:
                machine = self._machine_state(row, now)
        return self._ledger_facts(binding, machine, now)[0]

    def owner(self, ledger_id: str) -> str | None:
        binding = self.binding(ledger_id)
        return None if binding is None else binding.machine_uid

    def machine_ledgers(self, machine_uid: str) -> list[str]:
        rows = self._state_rows(
            "SELECT ledger_id FROM ledger_bindings WHERE machine_uid = ? ORDER BY ledger_id",
            machine_uid,
        )
        return [str(row[0]) for row in rows]

    def _answers(self) -> dict[AnswerKey, dict[str, object]]:
        found: dict[AnswerKey, dict[str, object]] = {}
        ranks: dict[AnswerKey, tuple[bool, int, int, str]] = {}
        for row in self._state_rows(
            "SELECT ledger_id, epoch, payload_json, request_key, command_kind, "
            "'unknown', '{}', created_at, 1 FROM pending_commands "
            "WHERE command_kind = 'card_resolve' UNION ALL "
            "SELECT ledger_id, epoch, payload_json, request_key, command_kind, "
            "answer_state, detail_json, recorded_at_unix, 0 FROM answer_receipts "
            "WHERE command_kind = 'card_resolve'"
        ):
            payload = _loaded(row[2])
            key = (
                str(row[0]),
                int(str(row[1])),
                as_text(payload["raw_card_id"]),
                as_int(payload["rev"]),
                as_text(payload["offer_hash"]),
            )
            rank = (row[5] in RESOLVING_STATES, int(str(row[7])), int(str(row[8])), str(row[3]))
            if key in ranks and rank < ranks[key]:
                continue
            ranks[key] = rank
            found[key] = {
                "requestKey": row[3],
                "commandKind": row[4],
                "answerState": row[5],
                "detail": _loaded(row[6]),
                "at": row[7],
            }
        return found

    def _waiters(self) -> dict[str, tuple[str, str]]:
        found: dict[str, tuple[str, str]] = {}
        for row in self._projection_rows(
            "SELECT ledger_id, lifecycle, commander_json, health_json FROM fleet_snapshots ORDER BY ledger_id"
        ):
            since = waiter_down_since(str(row[1]), _loaded(row[3]))
            if since is not None:
                found[str(row[0])] = (as_text(_loaded(row[2])["seat_id"]), since)
        return found

    def waiters_down(self) -> dict[str, str]:
        down: dict[str, str] = {}
        for seat_id, since in self._waiters().values():
            down.setdefault(seat_id, since)
        return down

    def fleets(self, seat_cards: Sequence[tuple[str, int]] = ()) -> dict[str, list[dict[str, object]]]:
        now = self._clock()
        bindings = [self._binding(row) for row in self._state_rows(BINDING_SELECT + " ORDER BY b.ledger_id")]
        answers = self._answers()
        granted = {(str(row[0]), str(row[1])) for row in self._state_rows("SELECT realm, sha256 FROM blob_grants")}
        waiters = self._waiters()
        machines: list[dict[str, object]] = []
        asks: list[dict[str, object]] = []
        cards: list[dict[str, object]] = []
        queue: list[dict[str, object]] = []
        projects: dict[str, dict[str, object]] = {}
        for row in self._machine_rows():
            machine_uid = str(row[0])
            label = str(row[1])
            status = self._machine_state(row, now)
            ledgers: list[dict[str, object]] = []
            for binding in bindings:
                if binding.machine_uid != machine_uid:
                    continue
                state, installed = self._ledger_facts(binding, status, now)
                actionable = 0
                if installed is not None:
                    known = len(cards)
                    actionable = self._collect(
                        binding.ledger_id,
                        machine_uid,
                        label,
                        state,
                        installed,
                        answers,
                        granted,
                        asks,
                        cards,
                        queue,
                        projects,
                    )
                    for card in cards[known:]:
                        card["asOf"] = iso_time(_optional_int(row[2]))
                ledgers.append(
                    {
                        "ledgerId": binding.ledger_id,
                        "fleet": "" if installed is None else installed["fleet"],
                        "ledgerState": state,
                        "epoch": binding.epoch,
                        "seq": binding.seq,
                        "actionableCount": actionable if state == "current" else 0,
                    }
                )
                waiter = waiters.get(binding.ledger_id)
                if waiter is not None:
                    ledgers[-1]["waiterDown"] = {"since": waiter[1]}
            machines.append(
                {
                    "machineUid": machine_uid,
                    "label": label,
                    "machineState": status,
                    "heardAt": iso_time(_optional_int(row[2])),
                    "ledgers": ledgers,
                }
            )
        for card_id, sent_at in seat_cards:
            queue.append(
                {
                    "cardId": card_id,
                    "kind": "seat",
                    "sort": [1, 1, 0, sent_at],
                    "askId": None,
                    "ledgerId": None,
                    "actionable": True,
                }
            )
        queue.sort(key=queue_key)
        return {
            "machines": machines,
            "asks": asks,
            "projects": [projects[name] for name in sorted(projects)],
            "queue": queue,
            "cards": cards,
        }

    def _collect(
        self,
        ledger_id: str,
        machine_uid: str,
        label: str,
        state: str,
        installed: dict[str, object],
        answers: dict[AnswerKey, dict[str, object]],
        granted: set[tuple[str, str]],
        asks: list[dict[str, object]],
        cards: list[dict[str, object]],
        queue: list[dict[str, object]],
        projects: dict[str, dict[str, object]],
    ) -> int:
        epoch = as_int(installed["epoch"])
        fleet = as_text(installed["fleet"])
        commander = installed["commander"]
        if not isinstance(commander, dict):
            raise StoreRefusedError("stored commander is invalid")
        stored = {
            str(row[0]): _loaded(row[1])
            for row in self._projection_rows(
                "SELECT ask_id, card_json FROM fleet_cards WHERE ledger_id = ?",
                ledger_id,
            )
        }
        actionable = 0
        for row in self._projection_rows(
            "SELECT ask_json FROM fleet_asks WHERE ledger_id = ? ORDER BY position",
            ledger_id,
        ):
            ask = _loaded(row[0])
            ask_id = as_text(ask["id"])
            global_ask = ask_global_id(ledger_id, epoch, ask_id)
            card = stored.get(ask_id)
            card_id = None if card is None else fleet_card_id(ledger_id, epoch, as_text(card["raw_card_id"]))
            asks.append(
                {
                    "id": global_ask,
                    "ledgerId": ledger_id,
                    "epoch": epoch,
                    "askId": ask_id,
                    "machineUid": machine_uid,
                    "machineLabel": label,
                    "fleet": fleet,
                    "title": ask["title"],
                    "project": ask["project"],
                    "stage": ask["stage"],
                    "stageName": ask["stage_name"],
                    "lifecycle": ask["lifecycle"],
                    "door": ask["door"],
                    "waitingOn": ask["waiting_on"],
                    "stageEnteredAt": ask.get("stage_entered_at"),
                    "sort": ask["sort"],
                    "ledgerState": state,
                    "cardId": card_id,
                }
            )
            name = as_text(ask["project"])
            project = projects.setdefault(
                name,
                {
                    "project": name,
                    "counts": dict.fromkeys(PROJECT_COUNTS, 0),
                    "lanes": [],
                },
            )
            counts = project["counts"]
            lanes = project["lanes"]
            bucket = PROJECT_COUNTS.get(as_text(ask["lifecycle"]))
            if isinstance(counts, dict) and bucket is not None:
                counts[bucket] += 1
            if isinstance(lanes, list):
                lanes.append(global_ask)
            if card is None or card_id is None:
                continue
            raw_card_id = as_text(card["raw_card_id"])
            answer = answers.get((ledger_id, epoch, raw_card_id, as_int(card["rev"]), as_text(card["offer_hash"])))
            proofs = card["proof"]
            realm = f"fleet:{ledger_id}"
            cards.append(
                {
                    "id": card_id,
                    "answerState": "pending" if answer is None else answer["answerState"],
                    "epoch": epoch,
                    "rev": card["rev"],
                    "offerHash": card["offer_hash"],
                    "origin": {
                        "askId": ask_id,
                        "commander": commander.get("seat_id"),
                        "commanderHome": commander.get("home"),
                        "fleet": fleet,
                        "ledgerId": ledger_id,
                        "machineLabel": label,
                        "machineUid": machine_uid,
                        "rawCardId": raw_card_id,
                    },
                    "title": ask["title"],
                    "door": ask["door"],
                    "effect": card["effect"],
                    "whatChanged": card["what_changed"],
                    "options": card["options"],
                    "proof": [
                        {**proof, "available": (realm, proof.get("sha256")) in granted}
                        for proof in (proofs if isinstance(proofs, list) else [])
                        if isinstance(proof, dict)
                    ],
                    "risk": card["risk"],
                    "sort": ask["sort"],
                    "ledgerState": state,
                    "answer": answer,
                }
            )
            if ask["waiting_on"] == "captain" and (answer is None or answer["answerState"] not in RESOLVING_STATES):
                actionable += 1
                queue.append(
                    {
                        "cardId": card_id,
                        "kind": "fleet",
                        "sort": ask["sort"],
                        "askId": global_ask,
                        "ledgerId": ledger_id,
                        "actionable": state == "current",
                    }
                )
        return actionable

    def card(self, card_id: str) -> dict[str, object] | None:
        rows = self._projection_rows(
            "SELECT ledger_id, epoch, ask_id, raw_card_id, rev, offer_hash, "
            "card_json FROM fleet_cards WHERE global_card_id = ?",
            card_id,
        )
        if not rows:
            return None
        row = rows[0]
        return {
            "ledger_id": str(row[0]),
            "epoch": int(str(row[1])),
            "ask_id": str(row[2]),
            "raw_card_id": str(row[3]),
            "rev": int(str(row[4])),
            "offer_hash": str(row[5]),
            "card": _loaded(row[6]),
        }

    def ask(self, ledger_id: str, epoch: int, ask_id: str) -> dict[str, object] | None:
        rows = self._projection_rows(
            "SELECT ask_json FROM fleet_asks WHERE ledger_id = ? AND epoch = ? AND ask_id = ?",
            ledger_id,
            epoch,
            ask_id,
        )
        if not rows:
            return None
        ask = _loaded(rows[0][0])
        cards = self._projection_rows(
            "SELECT card_json FROM fleet_cards WHERE ledger_id = ? AND ask_id = ?",
            ledger_id,
            ask_id,
        )
        ask["card"] = _loaded(cards[0][0]) if cards else None
        return ask

    @staticmethod
    def _receipt(row: tuple[object, ...]) -> Receipt:
        return Receipt(
            str(row[0]),
            str(row[1]),
            str(row[2]),
            int(str(row[3])),
            str(row[4]),
            _optional_text(row[5]),
            str(row[6]),
            str(row[7]),
            _loaded(row[8]),
        )

    def receipt(self, request_key: str) -> Receipt | None:
        rows = self._state_rows(RECEIPT_SELECT + " WHERE request_key = ?", request_key)
        return self._receipt(rows[0]) if rows else None

    @staticmethod
    def _pending(row: tuple[object, ...]) -> Pending:
        return Pending(
            str(row[0]),
            str(row[1]),
            str(row[2]),
            str(row[3]),
            int(str(row[4])),
            str(row[5]),
            _optional_text(row[6]),
            str(row[7]),
            _loaded(row[8]),
            _loaded(row[9]),
            None if row[10] is None else _loaded(row[10]),
            int(str(row[11])),
            int(str(row[12])),
        )

    def pending(self, request_key: str) -> Pending | None:
        rows = self._state_rows(PENDING_SELECT + " WHERE request_key = ?", request_key)
        return self._pending(rows[0]) if rows else None

    def pending_commands(self) -> list[Pending]:
        return [self._pending(row) for row in self._state_rows(PENDING_SELECT + " ORDER BY created_at, request_key")]

    def known(self, request_key: str) -> Receipt | Pending | None:
        with self._state_lock:
            return self.receipt(request_key) or self.pending(request_key)

    def record_command(
        self,
        envelope: Mapping[str, object],
        fence: Mapping[str, object] | None,
    ) -> tuple[Receipt | Pending, bool]:
        header = envelope["header"]
        payload = envelope["payload"]
        if not isinstance(header, dict) or not isinstance(payload, dict):
            raise StoreRefusedError("command envelope is invalid")
        kind = as_text(header["command_kind"])
        if kind not in COMMAND_KINDS or (fence is None) != (kind == FETCH_KIND):
            raise StoreRefusedError("command and fence do not pair")
        request_key = as_text(header["request_key"])
        fence_sig = None if fence is None else as_text(fence["signature_hex"])
        raw_card_id = payload.get("raw_card_id")
        with self._write_state() as state:
            settled = state.execute(RECEIPT_SELECT + " WHERE request_key = ?", (request_key,)).fetchone()
            if settled is not None:
                return self._receipt(settled), False
            recorded = state.execute(
                "INSERT INTO pending_commands VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL) "
                "ON CONFLICT(request_key) DO NOTHING",
                (
                    request_key,
                    kind,
                    as_text(header["machine_uid"]),
                    as_text(header["ledger_id"]),
                    as_int(header["epoch"]),
                    as_text(payload["ask_id"]),
                    raw_card_id if isinstance(raw_card_id, str) else None,
                    as_text(header["payload_sha256"]),
                    canonical_json(payload),
                    canonical_json(dict(envelope)),
                    None if fence is None else canonical_json(dict(fence)),
                    fence_sig,
                    as_int(header["expires_at_unix"]),
                    self._now(),
                ),
            ).rowcount
            held = state.execute(PENDING_SELECT + " WHERE request_key = ?", (request_key,)).fetchone()
        return self._pending(held), recorded == 1

    def _settle(
        self,
        state: sqlite3.Connection,
        pending: Pending,
        answer_state: str,
        detail: Mapping[str, object],
        at: int,
    ) -> None:
        state.execute(
            "INSERT OR IGNORE INTO answer_receipts VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                pending.request_key,
                pending.command_kind,
                pending.ledger_id,
                pending.epoch,
                pending.ask_id,
                pending.raw_card_id,
                pending.payload_sha256,
                canonical_json(pending.payload),
                answer_state,
                canonical_json(dict(detail)),
                at,
            ),
        )
        state.execute(
            "DELETE FROM pending_commands WHERE request_key = ?",
            (pending.request_key,),
        )

    def _disown_commands(self, state: sqlite3.Connection, ledger_id: str, now: int) -> list[str]:
        rows = state.execute(
            PENDING_SELECT + " WHERE ledger_id = ? AND fence_json IS NOT NULL ORDER BY created_at",
            (ledger_id,),
        ).fetchall()
        detail = {"reason": "owner_fenced"}
        for row in rows:
            self._settle(state, self._pending(row), "unverifiable", detail, now)
        return [str(row[0]) for row in rows]

    def record_receipt(self, machine_uid: str, document: Mapping[str, object]) -> Receipt:
        request_key = document.get("request_key")
        answer_state = document.get("answer_state")
        detail = document.get("detail", {})
        if (
            not isinstance(request_key, str)
            or not isinstance(answer_state, str)
            or answer_state not in SETTLING_STATES
            or not isinstance(detail, dict)
        ):
            raise StoreRefusedError("answer receipt is invalid")
        settled = False
        with self._write_state() as state:
            row = state.execute(PENDING_SELECT + " WHERE request_key = ?", (request_key,)).fetchone()
            if row is not None:
                pending = self._pending(row)
                owner = state.execute(
                    "SELECT machine_uid FROM ledger_bindings WHERE ledger_id = ?",
                    (pending.ledger_id,),
                ).fetchone()
                if (
                    owner is None
                    or owner[0] != machine_uid
                    or pending.machine_uid != machine_uid
                    or document.get("ledger_id") != pending.ledger_id
                    or (pending.command_kind == FETCH_KIND and answer_state not in ("rejected", "expired"))
                ):
                    raise StoreRefusedError("answer receipt is not for this machine")
                self._settle(state, pending, answer_state, detail, self._now())
                settled = True
            else:
                unverified = state.execute(
                    "SELECT r.ledger_id FROM answer_receipts r JOIN ledger_bindings b "
                    "ON b.ledger_id = r.ledger_id WHERE r.request_key = ? "
                    "AND r.answer_state = 'unverifiable' AND b.machine_uid = ?",
                    (request_key, machine_uid),
                ).fetchone()
                if (
                    unverified is not None
                    and answer_state in TERMINAL_STATES
                    and document.get("ledger_id") == unverified[0]
                ):
                    state.execute(
                        "UPDATE answer_receipts SET answer_state = ?, detail_json = ?, "
                        "recorded_at_unix = ? WHERE request_key = ?",
                        (answer_state, canonical_json(detail), self._now(), request_key),
                    )
                    settled = True
        receipt = self.receipt(request_key)
        if receipt is None:
            raise StoreRefusedError("answer receipt names no known command")
        if not settled and self.owner(receipt.ledger_id) != machine_uid:
            raise StoreRefusedError("answer receipt is not for this machine")
        if settled:
            self._emit(
                "answer",
                {"requestKey": request_key, "answerState": receipt.answer_state},
            )
            self._emit("fleets", {})
        return receipt

    def expired_fences(self) -> list[tuple[str, dict[str, object]]]:
        now = self._now()
        sent: list[tuple[str, dict[str, object]]] = []
        with self._write_state() as state:
            rows = state.execute(
                "SELECT p.request_key, p.machine_uid, p.fence_json "
                "FROM pending_commands p JOIN machines m "
                "ON m.machine_uid = p.machine_uid "
                "WHERE p.fence_json IS NOT NULL AND p.fence_dispatched_at IS NULL "
                "AND p.expires_at_unix <= ? AND m.stream_open > 0 "
                "ORDER BY p.created_at",
                (now,),
            ).fetchall()
            for row in rows:
                state.execute(
                    "UPDATE pending_commands SET fence_dispatched_at = ? WHERE request_key = ?",
                    (now, row[0]),
                )
                sent.append((str(row[1]), _loaded(row[2])))
        if sent:
            self._emit("fleets", {})
        return sent

    def settle_fetches(self, now: int, ledger_id: str | None = None) -> list[str]:
        settled: list[str] = []
        with self._write_state() as state:
            rows = state.execute(
                PENDING_SELECT + " WHERE command_kind = ? AND expires_at_unix <= ?",
                (FETCH_KIND, now),
            ).fetchall()
            for row in rows:
                pending = self._pending(row)
                if ledger_id is not None and pending.ledger_id != ledger_id:
                    continue
                proof = as_text(pending.payload["proof_sha256"])
                stored = state.execute(
                    "SELECT 1 FROM blob_grants WHERE realm = ? AND sha256 = ?",
                    (f"fleet:{pending.ledger_id}", proof),
                ).fetchone()
                outcome = "expired" if stored is None else "applied"
                detail = {"sha256": proof, "available": stored is not None}
                self._settle(state, pending, outcome, detail, now)
                settled.append(pending.request_key)
        for request_key in settled:
            receipt = self.receipt(request_key)
            if receipt is not None:
                self._emit(
                    "answer",
                    {"requestKey": request_key, "answerState": receipt.answer_state},
                )
        return settled

    def put_blob(
        self,
        sha256: str,
        mime: str,
        size_bytes: int,
        realm: str,
        path: str | os.PathLike[str],
        *,
        request_key: str | None = None,
    ) -> Receipt | None:
        if HEX_64.fullmatch(sha256) is None or not realm or size_bytes < 0:
            raise StoreRefusedError("blob is invalid")
        self.catalog.record_disk_blob(realm, media.BlobInfo(sha256, mime, size_bytes, "disk"), str(path), None)
        return self.blob_arrived(sha256, request_key)

    def blob_arrived(self, sha256: str, request_key: str | None) -> Receipt | None:
        if request_key is not None:
            with self._write_state() as state:
                row = state.execute(PENDING_SELECT + " WHERE request_key = ?", (request_key,)).fetchone()
                if row is not None:
                    detail = {"sha256": sha256, "available": True}
                    self._settle(state, self._pending(row), "applied", detail, self._now())
        self._emit("media", {"sha256": sha256})
        if request_key is None:
            return None
        receipt = self.receipt(request_key)
        if receipt is not None:
            self._emit(
                "answer",
                {"requestKey": request_key, "answerState": receipt.answer_state},
            )
        return receipt

    def grant(self, source: str, realm: str, sha256: str) -> None:
        self.catalog.share(source, realm, sha256)

    def blob(self, sha256: str, realm: str) -> Blob | None:
        local = self.catalog.disk_blob(realm, sha256)
        if local is not None:
            return Blob(sha256, local[0].mime, local[0].size_bytes, realm, local[1])
        remote = self.catalog.remote_object(realm, sha256)
        if remote is not None:
            return Blob(sha256, remote.info.mime, remote.info.size_bytes, realm, None)
        return None

    def granted(self, sha256: str, realm: str | None = None) -> bool:
        if realm is not None:
            return self.catalog.granted(realm, sha256)
        return bool(self._state_rows("SELECT 1 FROM blob_grants WHERE sha256 = ? LIMIT 1", sha256))

    def fleet_realms(self, sha256: str) -> list[str]:
        rows = self._state_rows(
            "SELECT g.realm FROM blob_grants g JOIN ledger_bindings b ON g.realm = 'fleet:' || b.ledger_id "
            "WHERE g.sha256 = ? ORDER BY g.realm",
            sha256,
        )
        return [str(row[0]) for row in rows]

    def _mark(self, seat_id: str, msg_id: str, state_name: str, at: int) -> Marks:
        if SEAT_ID.fullmatch(seat_id) is None or MESSAGE_ID.fullmatch(msg_id) is None:
            raise StoreRefusedError("chat receipt is invalid")
        with self._write_state() as state:
            row = state.execute(
                "SELECT delivered_at, read_at, answered_at FROM chat_receipts WHERE seat_id = ? AND msg_id = ?",
                (seat_id, msg_id),
            ).fetchone()
            before = Marks() if row is None else Marks(row[0], row[1], row[2])
            after = advance_marks(before, state_name, at)
            state.execute(
                "INSERT INTO chat_receipts VALUES(?,?,?,?,?) "
                "ON CONFLICT(seat_id, msg_id) DO UPDATE SET "
                "delivered_at = excluded.delivered_at, read_at = excluded.read_at, "
                "answered_at = excluded.answered_at",
                (
                    seat_id,
                    msg_id,
                    after.delivered_at,
                    after.read_at,
                    after.answered_at,
                ),
            )
        if after != before:
            self._emit("chats", {"seatId": seat_id})
        return after

    def record_chat_receipt(self, seat_id: str, msg_id: str, state_name: str, at: int) -> Marks:
        if state_name not in RECEIPT_STATES:
            raise StoreRefusedError("chat receipt state is invalid")
        return self._mark(seat_id, msg_id, state_name, at)

    def advance_answers(self, seat_id: str, msg_ids: Sequence[str], at: int) -> None:
        for msg_id in msg_ids:
            self._mark(seat_id, msg_id, "answered", at)

    def chat_marks(self, seat_id: str) -> dict[str, Marks]:
        return {
            str(row[0]): Marks(_optional_int(row[1]), _optional_int(row[2]), _optional_int(row[3]))
            for row in self._state_rows(
                "SELECT msg_id, delivered_at, read_at, answered_at FROM chat_receipts WHERE seat_id = ?",
                seat_id,
            )
        }

    def theme(self) -> tuple[str, int | None]:
        rows = self._state_rows("SELECT value_json, updated_at FROM preferences WHERE key = 'theme'")
        if not rows:
            return DEFAULT_THEME, None
        value = json.loads(str(rows[0][0]))
        theme = value if value in THEMES else DEFAULT_THEME
        return str(theme), int(str(rows[0][1]))

    def set_theme(self, theme: str) -> tuple[str, int]:
        if theme not in THEMES:
            raise StoreRefusedError("theme is invalid")
        now = self._now()
        with self._write_state() as state:
            state.execute(
                "INSERT INTO preferences VALUES('theme', ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, "
                "updated_at = excluded.updated_at",
                (json.dumps(theme), now),
            )
        self._emit("preferences", {"theme": theme})
        return theme, now


def queue_key(entry: Mapping[str, object]) -> tuple[list[int], str, str]:
    sort = entry["sort"]
    numbers = [as_int(item) for item in sort] if isinstance(sort, list) else []
    ask_id = entry.get("askId")
    ledger_id = entry.get("ledgerId")
    card_id = entry.get("cardId")
    fallback = card_id if isinstance(card_id, str) else ""
    name = ask_id.rsplit(":", 1)[-1] if isinstance(ask_id, str) else fallback
    return (numbers, name, ledger_id if isinstance(ledger_id, str) else "")
