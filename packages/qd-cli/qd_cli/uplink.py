import contextlib
import functools
import hashlib
import http.client
import json
import os
import pathlib
import queue
import re
import socket
import sqlite3
import stat
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from qd_cli import command_verify, sockline
from qd_cli.command_verify import KEY_FILE_FORMAT, KEYS_FORMAT, PinnedKey
from qd_cli.contracts import canonical_json
from qd_cli.envelope import is_int, is_token
from qd_cli.fsutil import open_regular, process_alive, sha256_hex, temporary_name
from qd_cli.httpwire import (
    LINK_ERRORS,
    HttpBody,
    HttpCall,
    Secret,
    check_origin,
    http_call,
    open_connection,
    selector_of,
)
from qd_cli.media import CHUNK_BYTES, MAX_BYTES, is_sha256
from qd_cli.media_upload import MediaFacts, MediaUploadError, upload_media
from qd_cli.mime import SNIFF_BYTES, sniff_mime
from qd_cli.seat_dir import FILE_MODE, TMP_PREFIX, fsync_dir, write_all

FLEET_FORMAT = "fleet/1"
STATUS_FORMAT = "uplink-status/1"
PROJECTION_DIR = "projection"
FLEET_FILE = "fleet-1.json"
HOLD_TOKENS_FILE = "hold-tokens.json"
SOCKET_NAME = "s.sock"
STATUS_FILE = "status.json"
LEDGER_FILE = "ledger.db"
BUCKET_DIR = "bucket"
LEDGER_WAIT_SECONDS = 2.0
PROOF_EVENT_KINDS = ("proof_put", "artifact_put", "plan_put", "log_put")
PROOF_EVENTS = "SELECT payload_json FROM events WHERE ask_id = ? AND kind IN (?, ?, ?, ?)"
BUCKET_KEY = re.compile(r"[a-z0-9][a-z0-9._-]*(?:/[a-z0-9_-][a-z0-9._-]*)*")
FOLDER_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
HOLD_TOKEN_MARK = "hold_token"
CAMEL_SEAM = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
HOLD_TOKEN_NAME = re.compile(r"(?<![a-z])hold[^a-z0-9]*token")
MAX_SNAPSHOT_DEPTH = 64
FLEET_NAME = re.compile(r"[a-z][a-z0-9_-]{0,23}")
KEY_MODE = 0o444
KEY_SUFFIX = ".pub"
KEYS_FILE = "command-keys.json"
KEY_FILE_BYTES = 16384
KEYS_FILE_BYTES = 65536
KEY_FIELDS = frozenset({"alg", "key_id", "public_key"})
KEYS_FIELDS = frozenset({"format", "keys"})
OTHERS_MAY_WRITE = 0o022
FLEET_FAULTS = (
    ArithmeticError,
    AttributeError,
    LookupError,
    MemoryError,
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
)
CARD_RESOLVE = "card_resolve"
RANK_EDIT = "rank_edit"
FETCH_PROOF = "fetch_proof"
FENCE = "card_resolve_fence"
HEADER_KEYS = frozenset(
    {
        "command_kind",
        "epoch",
        "expires_at_unix",
        "key_id",
        "ledger_id",
        "machine_uid",
        "payload_sha256",
        "request_key",
    }
)
PAYLOAD_KEYS = {
    CARD_RESOLVE: frozenset({"ask_id", "note_sha256", "offer_hash", "option_key", "raw_card_id", "rev"}),
    RANK_EDIT: frozenset({"ask_id", "captain_rank"}),
    FETCH_PROOF: frozenset({"ask_id", "proof_sha256"}),
    FENCE: frozenset({"target_request_key", "void_if_absent"}),
}
RESULT_STATES = {
    "applied": "applied",
    "hold_superseded": "superseded",
    "already_resolved": "already_resolved",
    "expired": "expired",
    "voided": "voided",
    "key_conflict": "rejected",
    "rejected": "rejected",
}
DETAIL_KEYS = {"superseded": ("current_rev",), "already_resolved": ("at", "by", "option")}
REASON = re.compile(r"[a-z][a-z0-9_]{0,39}")
REFUSED_OUTCOMES = frozenset({"claimed_twice", "mismatch"})
HOLD_MATCH_KEYS = ("raw_card_id", "rev", "offer_hash")
TICK_SECONDS = 1.0
HEARTBEAT_SECONDS = 25.0
BACKOFF_MIN_SECONDS = 1.0
BACKOFF_MAX_SECONDS = 60.0
STREAM_TIMEOUT_SECONDS = 60.0
STATUS_EVERY_SECONDS = 5
STATUS_STALE_SECONDS = 15
MAX_EVENT_LINE = 1024 * 1024
MAX_EVENT_BYTES = 2 * 1024 * 1024
OUTCOME_UPLOADED = "proof_uploaded"
OUTCOME_SOCKET_DOWN = "socket_down"
OUTCOME_SERVER_REFUSED = "server_refused"
OUTCOME_UNRECOGNIZED = "unrecognized_reply"
OUTCOME_FLEET_FAULT = "fleet_fault"
OUTCOME_UNLISTED = "proof_not_in_manifest"
OUTCOME_LEDGER_UNREADABLE = "proof_ledger_unreadable"
OUTCOME_NOT_IN_LEDGER = "proof_not_in_ledger"
OUTCOME_BYTES_MISSING = "proof_bytes_missing"
OUTCOME_BYTES_MISMATCH = "proof_bytes_mismatch"
OUTCOME_QUEUED = "queued"
LINK_CONNECTED = "connected"
LINK_DOWN = "down"

SocketCall = Callable[[pathlib.Path, Mapping[str, object]], dict[str, object]]
ProofSource = Callable[[], int]


class LinkDownError(Exception):
    pass


class ServerRefusedError(Exception):
    pass


class SocketDownError(Exception):
    pass


class SnapshotInvalidError(Exception):
    pass


class CommandRejectedError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Command:
    kind: str
    header: dict[str, object]
    payload: dict[str, object]
    envelope: dict[str, object]
    request_key: str
    ledger_id: str
    epoch: int
    expires_at_unix: int | None


@dataclass
class Fleet:
    name: str
    root: pathlib.Path
    stamp: tuple[int, int, int] | None = None
    document: dict[str, Any] | None = None
    position: tuple[int, int] | None = None
    pushed: tuple[int, int, str] | None = None
    pushed_at: float = 0.0
    fences: list[Command] = field(default_factory=list)
    refused: str = ""
    error: str = ""
    delay: float = 0.0
    retry_at: float = 0.0
    settling: bool = False

    def defer(self, now: float) -> None:
        self.delay = min(BACKOFF_MAX_SECONDS, max(BACKOFF_MIN_SECONDS, self.delay * 2))
        self.retry_at = now + self.delay

    def recover(self) -> None:
        self.delay, self.retry_at = 0.0, 0.0


@dataclass(frozen=True)
class UplinkConfig:
    machine_uid: str
    fleets_root: pathlib.Path
    fleets: tuple[str, ...] = ()
    state_dir: pathlib.Path | None = None
    tick_seconds: float = TICK_SECONDS
    heartbeat_seconds: float = HEARTBEAT_SECONDS


class CommandStream(Protocol):
    def __iter__(self) -> Iterator[object]: ...

    def close(self) -> None: ...


class UplinkServer(Protocol):
    def open_commands(self) -> CommandStream: ...

    def post_snapshot(self, session_nonce: str, snapshot: Mapping[str, object]) -> dict[str, object]: ...

    def post_answer_receipt(self, receipt: Mapping[str, object]) -> None: ...

    def post_media(self, request_key: str, media: MediaFacts, chunks: Iterable[bytes]) -> None: ...


def new_nonce() -> str:
    return uuid.uuid4().hex


def canonical_bytes(value: object) -> bytes | None:
    try:
        return canonical_json(value).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        return None


def read_json(path: pathlib.Path) -> object:
    with os.fdopen(open_regular(path), "rb") as stream:
        return json.loads(stream.read().decode("utf-8"), parse_constant=sockline.reject_constant)


def snapshot_strings(document: object) -> Iterator[tuple[str, bool]]:
    stack: list[tuple[object, int]] = [(document, 0)]
    while stack:
        value, depth = stack.pop()
        if depth > MAX_SNAPSHOT_DEPTH:
            raise SnapshotInvalidError(f"{FLEET_FILE} is nested deeper than {MAX_SNAPSHOT_DEPTH} levels")
        if isinstance(value, str):
            yield value, False
        elif isinstance(value, dict):
            for name, item in value.items():
                yield str(name), True
                stack.append((item, depth + 1))
        elif isinstance(value, list):
            stack.extend((item, depth + 1) for item in value)


def names_hold_token(name: str) -> bool:
    return HOLD_TOKEN_NAME.search(CAMEL_SEAM.sub("_", name).lower()) is not None


def carries_hold_token(document: object, hold_tokens: frozenset[str]) -> bool:
    return any(
        (is_name and names_hold_token(text)) or any(token in text for token in hold_tokens)
        for text, is_name in snapshot_strings(document)
    )


def snapshot_digest(document: Mapping[str, object]) -> str | None:
    data = canonical_bytes({name: item for name, item in document.items() if name != "digest"})
    return None if data is None else sha256_hex(data)


def load_snapshot(path: pathlib.Path, hold_tokens: frozenset[str]) -> dict[str, Any]:
    try:
        document = read_json(path)
    except OSError as error:
        raise SnapshotInvalidError(f"{FLEET_FILE} cannot be read ({type(error).__name__})") from error
    except RecursionError as error:
        raise SnapshotInvalidError(f"{FLEET_FILE} is nested too deeply to read") from error
    except ValueError as error:
        raise SnapshotInvalidError(f"{FLEET_FILE} is not JSON") from error
    if not isinstance(document, dict) or document.get("format") != FLEET_FORMAT:
        raise SnapshotInvalidError(f"{FLEET_FILE} is not a fleet/1 snapshot; the source needs an update")
    if carries_hold_token(document, hold_tokens):
        raise SnapshotInvalidError(f"{FLEET_FILE} carries a hold token and is never uploaded")
    if not is_int(document.get("epoch")) or not is_int(document.get("seq")) or not document.get("ledger_id"):
        raise SnapshotInvalidError(f"{FLEET_FILE} lacks ledger_id, epoch or seq")
    digest = document.get("digest")
    if not isinstance(document.get("ledger_id"), str) or not isinstance(digest, str):
        raise SnapshotInvalidError(f"{FLEET_FILE} lacks a ledger id or a digest")
    if digest != snapshot_digest(document):
        raise SnapshotInvalidError(f"{FLEET_FILE} does not match its digest")
    return document


def descriptor_chunks(descriptor: int) -> Iterator[bytes]:
    while chunk := os.read(descriptor, CHUNK_BYTES):
        yield chunk


def proof_matches(descriptor: int, proof_sha256: str, size: int) -> bool:
    digest = hashlib.sha256()
    whole = os.fstat(descriptor).st_size == size <= MAX_BYTES
    while whole and (chunk := os.read(descriptor, CHUNK_BYTES)):
        digest.update(chunk)
    os.lseek(descriptor, 0, os.SEEK_SET)
    return whole and digest.hexdigest() == proof_sha256


def open_proof(sources: Iterable[ProofSource], proof_sha256: str, size: int) -> int:
    reason = OUTCOME_BYTES_MISSING
    for source in sources:
        try:
            descriptor = source()
        except (OSError, ValueError):
            continue
        matched = False
        try:
            matched = proof_matches(descriptor, proof_sha256, size)
        finally:
            if not matched:
                os.close(descriptor)
        if matched:
            return descriptor
        reason = OUTCOME_BYTES_MISMATCH
    raise CommandRejectedError(reason)


def open_bucket_object(bucket: pathlib.Path, key: str) -> int:
    *folders, name = key.split("/")
    directory = os.open(bucket, FOLDER_FLAGS)
    try:
        for folder in folders:
            deeper = os.open(folder, FOLDER_FLAGS, dir_fd=directory)
            os.close(directory)
            directory = deeper
        return open_regular(name, dir_fd=directory)
    finally:
        os.close(directory)


def proof_sources(root: pathlib.Path, ask_id: str, proof_sha256: str) -> list[ProofSource]:
    uri = f"file:{urllib.parse.quote(str(root / LEDGER_FILE))}?mode=ro"
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=LEDGER_WAIT_SECONDS)) as ledger:
            ask = ledger.execute("SELECT proof_path, proof_sha256 FROM asks WHERE id = ?", (ask_id,)).fetchone()
            events = ledger.execute(PROOF_EVENTS, (ask_id, *PROOF_EVENT_KINDS)).fetchall()
    except sqlite3.Error as unreadable:
        raise CommandRejectedError(OUTCOME_LEDGER_UNREADABLE) from unreadable
    sources: list[ProofSource] = []
    if ask is not None and ask[1] == proof_sha256 and isinstance(ask[0], str) and ask[0]:
        sources.append(functools.partial(open_regular, ask[0]))
    for (recorded,) in events:
        try:
            payload = json.loads(recorded)
        except (TypeError, ValueError, RecursionError):
            continue
        key = payload.get("key") if isinstance(payload, dict) else None
        if not isinstance(key, str) or payload.get("sha256") != proof_sha256:
            continue
        if ".." not in key and BUCKET_KEY.fullmatch(key) is not None:
            sources.append(functools.partial(open_bucket_object, root / BUCKET_DIR, key))
    if not sources:
        raise CommandRejectedError(OUTCOME_NOT_IN_LEDGER)
    return sources


def manifest_bytes(root: pathlib.Path, command: Command, ask_id: str, proof_sha256: str) -> int:
    try:
        document = load_snapshot(root / PROJECTION_DIR / FLEET_FILE, hold_token_values(root))
    except (SnapshotInvalidError, *FLEET_FAULTS) as unreadable:
        raise CommandRejectedError(OUTCOME_UNLISTED) from unreadable
    current = document["ledger_id"] == command.ledger_id and document["epoch"] == command.epoch
    asks = document.get("asks")
    for ask in asks if current and isinstance(asks, list) else []:
        card = ask.get("card") if isinstance(ask, dict) and ask.get("id") == ask_id else None
        proofs = card.get("proof") if isinstance(card, dict) else None
        for proof in proofs if isinstance(proofs, list) else []:
            size = proof.get("bytes") if isinstance(proof, dict) and proof.get("sha256") == proof_sha256 else None
            if is_int(size):
                return size
    raise CommandRejectedError(OUTCOME_UNLISTED)


def hold_entries(root: pathlib.Path) -> list[dict[str, object]]:
    try:
        document = read_json(root / PROJECTION_DIR / HOLD_TOKENS_FILE)
    except (OSError, ValueError, RecursionError):
        return []
    tokens = document.get("tokens") if isinstance(document, dict) else None
    return [entry for entry in tokens if isinstance(entry, dict)] if isinstance(tokens, list) else []


def hold_token_of(entry: Mapping[str, object]) -> str | None:
    token = entry.get(HOLD_TOKEN_MARK)
    return token if isinstance(token, str) and token else None


def read_hold_token(root: pathlib.Path, payload: Mapping[str, object]) -> str | None:
    for entry in hold_entries(root):
        if all(entry.get(key) == payload.get(key) for key in HOLD_MATCH_KEYS):
            return hold_token_of(entry)
    return None


def hold_token_values(root: pathlib.Path) -> frozenset[str]:
    return frozenset(token for token in map(hold_token_of, hold_entries(root)) if token is not None)


def pinned_entry(entry: object) -> PinnedKey:
    if not isinstance(entry, dict) or set(entry) != KEY_FIELDS:
        raise ValueError("a pinned key needs key_id, alg and public_key")
    key_id, alg, public_key = entry["key_id"], entry["alg"], entry["public_key"]
    if not is_token(key_id) or not isinstance(alg, str) or not isinstance(public_key, str):
        raise ValueError("a pinned key field has the wrong type")
    if command_verify.LOWER_HEX.fullmatch(public_key) is None:
        raise ValueError("a pinned public key is not lowercase hex")
    return PinnedKey(key_id, alg, bytes.fromhex(public_key))


def key_usable(key: PinnedKey, wanted: bool) -> bool:
    try:
        return command_verify.validate_public_key(key.alg, key.public_key)
    except command_verify.OpenSSLRequiredError:
        if wanted:
            raise
        return True


class KeyRing:
    def __init__(self, directory: pathlib.Path) -> None:
        self.directory = directory

    def _document(self, name: str, limit: int) -> dict[str, object] | None:
        directory = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            holder = os.fstat(directory)
            if holder.st_uid != os.geteuid() or stat.S_IMODE(holder.st_mode) & OTHERS_MAY_WRITE:
                raise ValueError("the keys directory is not private to its owner")
            descriptor = open_regular(name, dir_fd=directory)
        except FileNotFoundError:
            return None
        finally:
            os.close(directory)
        with os.fdopen(descriptor, "rb") as stream:
            found = os.fstat(descriptor)
            if stat.S_IMODE(found.st_mode) != KEY_MODE or found.st_uid != os.geteuid() or found.st_nlink != 1:
                raise ValueError(f"{name} is not a 0444 file with one link owned by this user")
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f"{name} is larger than {limit} bytes")
        document = json.loads(data.decode("utf-8"), parse_constant=sockline.reject_constant)
        if not isinstance(document, dict):
            raise ValueError(f"{name} is not a JSON object")
        return document

    def _ring(self) -> dict[str, PinnedKey]:
        document = self._document(KEYS_FILE, KEYS_FILE_BYTES)
        if document is None:
            return {}
        entries = document.get("keys")
        if set(document) != KEYS_FIELDS or document["format"] != KEYS_FORMAT or not isinstance(entries, list):
            raise ValueError(f"{KEYS_FILE} is not a {KEYS_FORMAT} document")
        ring = {key.key_id: key for key in map(pinned_entry, entries)}
        if len(ring) != len(entries):
            raise ValueError(f"{KEYS_FILE} repeats a key_id")
        return ring

    def _single(self, key_id: str) -> PinnedKey | None:
        document = self._document(f"{key_id}{KEY_SUFFIX}", KEY_FILE_BYTES)
        if document is None:
            return None
        if document.get("format") != KEY_FILE_FORMAT:
            raise ValueError(f"{key_id}{KEY_SUFFIX} is not a {KEY_FILE_FORMAT} document")
        key = pinned_entry({name: item for name, item in document.items() if name != "format"})
        if key.key_id != key_id:
            raise ValueError(f"{key_id}{KEY_SUFFIX} names another key")
        return key

    def pinned_key(self, key_id: object) -> PinnedKey | None:
        if not is_token(key_id):
            return None
        try:
            ring = self._ring()
            single = self._single(key_id)
        except (OSError, ValueError, RecursionError):
            return None
        wanted = ring.get(key_id, single)
        if wanted is None or single not in (None, wanted):
            return None
        ring[key_id] = wanted
        try:
            command_verify.validate_key_ring(ring)
        except command_verify.KeyReuseError:
            return None
        return wanted if all(key_usable(key, key is wanted) for key in ring.values()) else None


def verify_command(raw: object, keys: KeyRing, machine_uid: str) -> Command:
    if not isinstance(raw, dict):
        raise CommandRejectedError("malformed")
    header, payload, signature = raw.get("header"), raw.get("payload"), raw.get("signature_hex")
    if not isinstance(header, dict) or not isinstance(payload, dict) or not isinstance(signature, str):
        raise CommandRejectedError("malformed")
    signed, hashed = canonical_bytes(header), canonical_bytes(payload)
    if set(header) != HEADER_KEYS or signed is None or hashed is None:
        raise CommandRejectedError("malformed")
    kind = header["command_kind"]
    wanted = PAYLOAD_KEYS.get(kind) if isinstance(kind, str) else None
    if not isinstance(kind, str) or wanted is None:
        raise CommandRejectedError("unknown_command_kind")
    try:
        pinned = keys.pinned_key(header["key_id"])
        if pinned is None:
            raise CommandRejectedError("unpinned_key")
        if not command_verify.signature_hex_valid(pinned.alg, signature) or not command_verify.verify_signature(
            pinned.alg, pinned.public_key, signed, bytes.fromhex(signature)
        ):
            raise CommandRejectedError("bad_signature")
    except command_verify.OpenSSLRequiredError as required:
        raise CommandRejectedError(str(required)) from required
    if header["payload_sha256"] != sha256_hex(hashed) or set(payload) != wanted:
        raise CommandRejectedError("payload_mismatch")
    if header["machine_uid"] != machine_uid:
        raise CommandRejectedError("wrong_machine")
    request_key, ledger_id, epoch, expires = (
        header[name] for name in ("request_key", "ledger_id", "epoch", "expires_at_unix")
    )
    if not isinstance(request_key, str) or not request_key or not isinstance(ledger_id, str) or not is_int(epoch):
        raise CommandRejectedError("malformed")
    expires_at_unix = expires if is_int(expires) else None
    if expires is not None and expires_at_unix is None:
        raise CommandRejectedError("malformed")
    if kind == FENCE and (payload["void_if_absent"] is not True or not isinstance(payload["target_request_key"], str)):
        raise CommandRejectedError("fence_not_void_only")
    return Command(
        kind=kind,
        header=header,
        payload=payload,
        envelope={"header": header, "payload": payload, "signature_hex": signature},
        request_key=request_key,
        ledger_id=ledger_id,
        epoch=epoch,
        expires_at_unix=expires_at_unix,
    )


def socket_request(command: Command, hold_token: str | None, note: str) -> dict[str, object]:
    payload = command.payload
    if command.kind == FENCE:
        return {
            "command": command.envelope,
            "op": FENCE,
            "target_request_key": payload["target_request_key"],
            "void_if_absent": True,
        }
    request: dict[str, object] = {
        "ask_id": payload["ask_id"],
        "command": command.envelope,
        "epoch": command.epoch,
        "ledger_id": command.ledger_id,
        "op": command.kind,
        "request_key": command.request_key,
    }
    if command.kind == RANK_EDIT:
        return {**request, "captain_rank": payload["captain_rank"]}
    return {
        **request,
        "expected_offer_hash": payload["offer_hash"],
        "expected_rev": payload["rev"],
        "local_hold_token": hold_token,
        "note": note,
        "note_sha256": payload["note_sha256"],
        "option_key": payload["option_key"],
        "raw_card_id": payload["raw_card_id"],
    }


def reason_of(reply: Mapping[str, object], fallback: str) -> str:
    detail = reply.get("detail")
    reason = detail.get("reason") if isinstance(detail, dict) else None
    return reason if isinstance(reason, str) and REASON.fullmatch(reason) else fallback


def unwrap(raw: object) -> tuple[object, str]:
    if not isinstance(raw, dict) or "header" in raw or not isinstance(raw.get("command"), dict):
        return raw, ""
    note = raw.get("note")
    return raw["command"], note if isinstance(note, str) else ""


def answer_receipt(command: Command, reply: Mapping[str, object], recorded_at_unix: int) -> dict[str, object] | None:
    result = reply.get("result")
    state = RESULT_STATES.get(result) if isinstance(result, str) else None
    if state is None:
        return None
    detail: dict[str, object] = {key: reply.get(key) for key in DETAIL_KEYS.get(state, ())}
    if state == "rejected":
        detail = {"reason": reason_of(reply, str(result))}
    target = command.payload.get("target_request_key") if command.kind == FENCE else command.request_key
    return {
        "answer_state": state,
        "ask_id": str(command.payload.get("ask_id", "")),
        "command_kind": command.kind,
        "detail": detail,
        "epoch": command.epoch,
        "ledger_id": command.ledger_id,
        "raw_card_id": str(command.payload.get("raw_card_id", "")),
        "recorded_at_unix": recorded_at_unix,
        "request_key": target,
    }


class Lane:
    def __init__(self, lost_link: Callable[[LinkDownError], None]) -> None:
        self.jobs: queue.SimpleQueue[Callable[[], object] | None] = queue.SimpleQueue()
        self.lost_link = lost_link
        self.open = True
        self.thread = threading.Thread(target=self.work, daemon=True)
        self.thread.start()

    def work(self) -> None:
        while (job := self.jobs.get()) is not None and self.open:
            try:
                job()
            except LinkDownError as down:
                self.lost_link(down)

    def close(self) -> None:
        self.open = False
        self.jobs.put(None)


class Uplink:
    def __init__(
        self,
        config: UplinkConfig,
        server: UplinkServer,
        keys: KeyRing,
        sockets: SocketCall = sockline.call,
        clock: Callable[[], float] = time.time,
        nonce: Callable[[], str] = new_nonce,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.server = server
        self.keys = keys
        self.sockets = sockets
        self.clock = clock
        self.nonce = nonce
        self.monotonic = monotonic
        self.session_nonce = ""
        self.fleets: dict[str, Fleet] = {}
        self.outcomes: dict[str, int] = {}
        self.link = LINK_DOWN
        self.link_error = ""
        self.rewound = False
        self.serial = 0
        self.backoff = BACKOFF_MIN_SECONDS
        self.status_written: tuple[str, int] = ("", 0)
        self.events: queue.Queue[tuple[int, object]] = queue.Queue()
        self.lanes: dict[str, Lane] | None = None
        self.guard = threading.Lock()

    def rotate(self) -> None:
        self.session_nonce = self.nonce()
        self.rewound = False
        for fleet in self.fleets.values():
            fleet.pushed = None

    def registered(self) -> list[str]:
        if self.config.fleets:
            return list(self.config.fleets)
        try:
            names = os.listdir(self.config.fleets_root)
        except OSError:
            return []
        return sorted(name for name in names if FLEET_NAME.fullmatch(name))

    def refresh(self, fleet: Fleet) -> None:
        path = fleet.root / PROJECTION_DIR / FLEET_FILE
        try:
            info = os.stat(path)
        except OSError:
            fleet.stamp, fleet.document, fleet.error = None, None, f"{FLEET_FILE} is missing"
            return
        stamp = (info.st_mtime_ns, info.st_size, info.st_ino)
        if stamp == fleet.stamp:
            return
        fleet.stamp = stamp
        try:
            document = load_snapshot(path, hold_token_values(fleet.root))
        except SnapshotInvalidError as invalid:
            fleet.error = str(invalid)
            return
        except FLEET_FAULTS as fault:
            fleet.error = f"{FLEET_FILE} could not be loaded ({type(fault).__name__})"
            return
        position = (int(document["epoch"]), int(document["seq"]))
        if fleet.position is not None and position < fleet.position:
            self.rewound = True
        fleet.document, fleet.position, fleet.error = document, position, ""

    def scan(self) -> bool:
        for name in self.registered():
            if name not in self.fleets:
                self.fleets[name] = Fleet(name=name, root=self.config.fleets_root / name)
        for fleet in self.fleets.values():
            self.refresh(fleet)
        if not self.rewound:
            return False
        self.rotate()
        return True

    def adopt_fences(self, fleet: Fleet, ack: Mapping[str, object]) -> None:
        listed = ack.get("fences")
        for raw in listed if isinstance(listed, list) else []:
            try:
                command = verify_command(raw, self.keys, self.config.machine_uid)
                if command.kind != FENCE or fleet.document is None or command.ledger_id != fleet.document["ledger_id"]:
                    raise CommandRejectedError("not_a_fence_for_this_ledger")
            except CommandRejectedError as rejected:
                self.count(rejected.reason)
                continue
            self.keep_fence(fleet, command)

    def keep_fence(self, fleet: Fleet, command: Command) -> None:
        with self.guard:
            if all(command.request_key != queued.request_key for queued in fleet.fences):
                fleet.fences.append(command)

    def settle_fences(self, fleet: Fleet) -> bool:
        for command in list(fleet.fences):
            try:
                self.count(self.settle(fleet, command, None, ""))
            except SocketDownError:
                return False
            except ServerRefusedError:
                self.count(OUTCOME_SERVER_REFUSED)
            with self.guard:
                fleet.fences.remove(command)
        return True

    def heartbeat_due(self, fleet: Fleet) -> bool:
        return self.monotonic() - fleet.pushed_at >= self.config.heartbeat_seconds

    def push_snapshot(self, fleet: Fleet) -> None:
        document = fleet.document
        if document is None or self.clock() < fleet.retry_at:
            return
        current = (int(document["epoch"]), int(document["seq"]), str(document["digest"]))
        if fleet.pushed == current and not self.heartbeat_due(fleet):
            return
        try:
            ack = self.server.post_snapshot(self.session_nonce, document)
        except ServerRefusedError as refused:
            fleet.refused = f"the snapshot was refused: {refused}"
            fleet.defer(self.clock())
            return
        fleet.pushed, fleet.pushed_at, fleet.refused = current, self.monotonic(), ""
        fleet.recover()
        self.adopt_fences(fleet, ack)

    def push_fences(self, fleet: Fleet) -> None:
        try:
            settled = self.settle_fences(fleet)
        finally:
            fleet.settling = False
        if settled:
            fleet.recover()
        else:
            fleet.defer(self.clock())

    def attempt(self, step: Callable[[Fleet], None], fleet: Fleet) -> None:
        try:
            step(fleet)
        except FLEET_FAULTS as fault:
            fleet.pushed, fleet.refused = None, f"the fleet could not be synced ({type(fault).__name__})"
            fleet.defer(self.clock())

    def spread(self, fleet: Fleet, job: Callable[[], str | None]) -> str | None:
        if self.lanes is None:
            return job()
        lane = self.lanes.get(fleet.name)
        if lane is None:
            lane = self.lanes[fleet.name] = Lane(self.lost_link)
        lane.jobs.put(job)
        return None

    def lost_link(self, down: LinkDownError) -> None:
        self.events.put((self.serial, down))

    def push(self) -> None:
        for fleet in self.fleets.values():
            self.attempt(self.push_snapshot, fleet)
        for fleet in self.fleets.values():
            if fleet.fences and not fleet.settling and self.clock() >= fleet.retry_at:
                fleet.settling = True
                self.spread(fleet, functools.partial(self.attempt, self.push_fences, fleet))

    def fleet_of(self, ledger_id: str) -> Fleet:
        for fleet in self.fleets.values():
            if fleet.document is not None and fleet.document["ledger_id"] == ledger_id:
                return fleet
        raise CommandRejectedError("unknown_ledger")

    def ask(self, fleet: Fleet, request: Mapping[str, object]) -> dict[str, object]:
        try:
            return self.sockets(fleet.root / SOCKET_NAME, request)
        except sockline.FAILURES as error:
            raise SocketDownError(type(error).__name__) from error

    def settle(self, fleet: Fleet, command: Command, hold_token: str | None, note: str) -> str:
        reply = self.ask(fleet, socket_request(command, hold_token, note))
        receipt = answer_receipt(command, reply, int(self.clock()))
        if receipt is None:
            return OUTCOME_UNRECOGNIZED
        self.server.post_answer_receipt(receipt)
        return str(receipt["answer_state"])

    def card_resolve(self, fleet: Fleet, command: Command, note: str) -> str:
        if note and sha256_hex(note.encode("utf-8")) != command.payload["note_sha256"]:
            raise CommandRejectedError("note_hash_mismatch")
        return self.settle(fleet, command, read_hold_token(fleet.root, command.payload), note)

    def forward(self, fleet: Fleet, command: Command, _note: str) -> str:
        return self.settle(fleet, command, None, "")

    def fetch_proof(self, fleet: Fleet, command: Command, _note: str) -> str:
        if command.expires_at_unix is None or command.expires_at_unix <= self.clock():
            raise CommandRejectedError("expired")
        ask_id, proof_sha256 = command.payload["ask_id"], command.payload["proof_sha256"]
        if not isinstance(ask_id, str) or not isinstance(proof_sha256, str) or not is_sha256(proof_sha256):
            raise CommandRejectedError("malformed")
        size = manifest_bytes(fleet.root, command, ask_id, proof_sha256)
        descriptor = open_proof(proof_sources(fleet.root, ask_id, proof_sha256), proof_sha256, size)
        try:
            head = os.read(descriptor, SNIFF_BYTES)
            os.lseek(descriptor, 0, os.SEEK_SET)
            media = MediaFacts(proof_sha256, size, sniff_mime(head))
            self.server.post_media(command.request_key, media, descriptor_chunks(descriptor))
        finally:
            os.close(descriptor)
        return OUTCOME_UPLOADED

    def count(self, outcome: str) -> None:
        with self.guard:
            self.outcomes[outcome] = self.outcomes.get(outcome, 0) + 1

    def execute(self, fleet: Fleet, command: Command, note: str) -> str:
        try:
            outcome = HANDLERS[command.kind](self, fleet, command, note)
        except CommandRejectedError as rejected:
            outcome = rejected.reason
        except ServerRefusedError:
            outcome = OUTCOME_SERVER_REFUSED
        except SocketDownError:
            outcome = OUTCOME_SOCKET_DOWN
            if command.kind == FENCE:
                self.keep_fence(fleet, command)
        except FLEET_FAULTS:
            outcome = OUTCOME_FLEET_FAULT
        self.count(outcome)
        return outcome

    def handle(self, raw: object) -> str:
        envelope, note = unwrap(raw)
        try:
            command = verify_command(envelope, self.keys, self.config.machine_uid)
            fleet = self.fleet_of(command.ledger_id)
        except CommandRejectedError as rejected:
            self.count(rejected.reason)
            return rejected.reason
        return self.spread(fleet, lambda: self.execute(fleet, command, note)) or OUTCOME_QUEUED

    def status(self) -> dict[str, object]:
        fleets = []
        for fleet in self.fleets.values():
            document = fleet.document or {}
            current = (document.get("epoch"), document.get("seq"), document.get("digest"))
            fleets.append(
                {
                    "digest": document.get("digest"),
                    "epoch": document.get("epoch"),
                    "error": fleet.error or fleet.refused,
                    "fleet": fleet.name,
                    "ledger_id": document.get("ledger_id"),
                    "pending_fences": len(fleet.fences),
                    "seq": document.get("seq"),
                    "synced": fleet.pushed == current and not fleet.error and not fleet.refused and not fleet.fences,
                }
            )
        with self.guard:
            outcomes = dict(sorted(self.outcomes.items()))
        return {
            "fleets": fleets,
            "format": STATUS_FORMAT,
            "link": self.link,
            "link_error": self.link_error,
            "machine_uid": self.config.machine_uid,
            "outcomes": outcomes,
            "pid": os.getpid(),
        }

    def publish_status(self) -> None:
        directory = self.config.state_dir
        if directory is None:
            return
        status, now = self.status(), int(self.clock())
        body = canonical_json(status)
        if (body, now // STATUS_EVERY_SECONDS) == self.status_written:
            return
        payload = canonical_json({**status, "updated_at_unix": now}) + "\n"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = directory / f"{TMP_PREFIX}{temporary_name()}"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, FILE_MODE)
        try:
            write_all(descriptor, payload.encode("utf-8"))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.rename(temporary, directory / STATUS_FILE)
        fsync_dir(directory)
        self.status_written = (body, now // STATUS_EVERY_SECONDS)

    def attach(self) -> CommandStream:
        self.serial += 1
        stream = self.server.open_commands()
        threading.Thread(target=pump, args=(stream, self.serial, self.events), daemon=True).start()
        self.link, self.link_error, self.backoff = LINK_CONNECTED, "", BACKOFF_MIN_SECONDS
        return stream

    def drain(self, stop: threading.Event) -> None:
        deadline = time.monotonic() + self.config.tick_seconds
        while not stop.is_set():
            try:
                serial, raw = self.events.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                return
            if serial != self.serial:
                continue
            if isinstance(raw, LinkDownError):
                raise raw
            if raw is STREAM_CLOSED:
                raise LinkDownError("the command stream closed")
            self.handle(raw)

    def session(self, stop: threading.Event) -> None:
        self.rotate()
        stream = self.attach()
        try:
            while not stop.is_set():
                if self.scan():
                    stream.close()
                    stream = self.attach()
                self.push()
                self.publish_status()
                self.drain(stop)
        finally:
            stream.close()

    def run(self, stop: threading.Event) -> None:
        lanes: dict[str, Lane] = {}
        self.lanes = lanes
        try:
            while not stop.is_set():
                try:
                    self.session(stop)
                except LinkDownError as down:
                    self.link, self.link_error = LINK_DOWN, str(down)
                    self.rest(stop, self.backoff)
                    self.backoff = min(self.backoff * 2, BACKOFF_MAX_SECONDS)
        finally:
            self.lanes = None
            for lane in lanes.values():
                lane.close()
            for lane in lanes.values():
                lane.thread.join()
        self.link = LINK_DOWN
        self.publish_status()

    def rest(self, stop: threading.Event, seconds: float) -> None:
        wake_at = time.monotonic() + seconds
        while True:
            self.publish_status()
            left = wake_at - time.monotonic()
            if left <= 0 or stop.wait(min(left, STATUS_EVERY_SECONDS)):
                return


STREAM_CLOSED = object()
HANDLERS: Mapping[str, Callable[[Uplink, Fleet, Command, str], str]] = {
    CARD_RESOLVE: Uplink.card_resolve,
    RANK_EDIT: Uplink.forward,
    FETCH_PROOF: Uplink.fetch_proof,
    FENCE: Uplink.forward,
}


def pump(stream: CommandStream, serial: int, events: "queue.Queue[tuple[int, object]]") -> None:
    try:
        for raw in stream:
            events.put((serial, raw))
    finally:
        events.put((serial, STREAM_CLOSED))


def read_status(state_dir: pathlib.Path, now_unix: int) -> dict[str, object]:
    try:
        status = json.loads((state_dir / STATUS_FILE).read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        status = None
    if not isinstance(status, dict) or status.get("format") != STATUS_FORMAT:
        return {"format": STATUS_FORMAT, "running": False}
    updated = status.get("updated_at_unix")
    fresh = is_int(updated) and now_unix - updated <= STATUS_STALE_SECONDS
    return {**status, "running": fresh and process_alive(status.get("pid"))}


class SseStream:
    def __init__(self, link: socket.socket, answer: http.client.HTTPResponse) -> None:
        self.link = link
        self.answer = answer

    def __iter__(self) -> Iterator[object]:
        data: list[str] = []
        held = 0
        try:
            while line := self.answer.readline(MAX_EVENT_LINE):
                held += len(line)
                if held > MAX_EVENT_BYTES or (len(line) >= MAX_EVENT_LINE and not line.endswith(b"\n")):
                    return
                text = line.decode("utf-8", "replace").rstrip("\r\n")
                if text.startswith("data:"):
                    data.append(text[5:].removeprefix(" "))
                elif not text:
                    if data:
                        with contextlib.suppress(ValueError, RecursionError):
                            yield json.loads("\n".join(data), parse_constant=sockline.reject_constant)
                    data, held = [], 0
        except LINK_ERRORS:
            return
        finally:
            self.answer.close()
            self.link.close()

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.link.shutdown(socket.SHUT_RDWR)


class HttpUplinkServer:
    def __init__(self, base_url: str, token: Secret, call: HttpCall = http_call) -> None:
        check_origin(base_url)
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.call = call

    def open_commands(self) -> SseStream:
        parts = urllib.parse.urlsplit(f"{self.base_url}/bot/fleet/commands")
        connection = open_connection(parts, STREAM_TIMEOUT_SECONDS)
        headers = {"Accept": "text/event-stream", "Authorization": self.token.bearer()}
        try:
            connection.request("GET", selector_of(parts), headers=headers)
            link = connection.sock
            answer = connection.getresponse()
        except LINK_ERRORS as error:
            connection.close()
            raise LinkDownError(f"the command stream is not reachable ({type(error).__name__})") from error
        if answer.status != 200:
            answer.close()
            connection.close()
            raise LinkDownError(f"the command stream answered HTTP {answer.status}")
        return SseStream(link, answer)

    def _post(self, route: str, headers: Mapping[str, str], body: HttpBody) -> bytes:
        sent = {"Authorization": self.token.bearer(), **headers}
        try:
            status, data = self.call("POST", self.base_url + route, sent, body)
        except LINK_ERRORS as error:
            raise LinkDownError(f"the server is not reachable ({type(error).__name__})") from error
        if not 200 <= status < 300:
            raise ServerRefusedError(f"HTTP {status}")
        return data

    def _post_json(self, route: str, value: Mapping[str, object]) -> bytes:
        return self._post(route, {"Content-Type": "application/json"}, canonical_json(dict(value)).encode("utf-8"))

    def post_snapshot(self, session_nonce: str, snapshot: Mapping[str, object]) -> dict[str, object]:
        body = {"session_nonce": session_nonce, "snapshot": dict(snapshot)}
        try:
            ack = json.loads(self._post_json("/bot/fleet/snapshot", body), parse_constant=sockline.reject_constant)
        except (ValueError, RecursionError) as error:
            raise ServerRefusedError("the snapshot answer was not JSON") from error
        if not isinstance(ack, dict):
            raise ServerRefusedError("the snapshot answer was not a JSON object")
        if ack.get("outcome") in REFUSED_OUTCOMES:
            raise ServerRefusedError(f"{ack.get('outcome')}: {reason_of({'detail': ack}, 'unknown')}")
        return ack

    def post_answer_receipt(self, receipt: Mapping[str, object]) -> None:
        self._post_json("/bot/fleet/answer-receipt", receipt)

    def post_media(self, request_key: str, media: MediaFacts, chunks: Iterable[bytes]) -> None:
        try:
            upload_media(self._post, self.call, media, chunks, {"request_key": request_key})
        except MediaUploadError as error:
            raise ServerRefusedError(str(error)) from error
