import hashlib
import hmac
import json
import os
import re
import socket
import stat
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import peercred
from localfiles import plain_folder, read_plain
from localwire import ASK_ID, LEDGER_ID, RAW_CARD_ID, Json, label, whole

PROJECTION_BYTES = 8 * 1024 * 1024
TOKEN_FILE_BYTES = 1024 * 1024
REPLY_BYTES = 1024 * 1024
SOCKET_SECONDS = 5.0
FLEET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
RESULT_WORD = re.compile(r"[a-z_]{1,40}")
LIFECYCLES = ("running", "paused", "restarting", "down", "moved")
ASK_LIFECYCLES = ("active", "waiting", "stalled", "done")
DOORS = ("two_way", "one_way")
STOPPED = ("down", "paused", "moved")
REQUIRED = (
    "format",
    "ledger_id",
    "epoch",
    "seq",
    "fleet",
    "lifecycle",
    "commander",
    "asks",
    "digest",
)
ASK_TEXTS = ("title", "project", "stage_name", "waiting_on")
CARD_TEXTS = ("effect", "offer_hash")
PROOF_TEXTS = ("kind", "label", "sha256")

Transport = Callable[[Path, Json], Json]


class SnapshotRefusedError(ValueError):
    pass


class SockFailedError(Exception):
    pass


class HoldTokensRefusedError(Exception):
    pass


@dataclass(frozen=True)
class Snapshot:
    ledger_id: str
    epoch: int
    seq: int
    fleet: str
    lifecycle: str
    grace_until: float | None
    commander_seat: str
    commander_home: str
    asks: tuple[Json, ...]
    waiter_down_since: str | None
    digest: str


@dataclass(frozen=True)
class LedgerFacts:
    claimed_twice: bool
    mismatch: bool
    seen: bool
    readable: bool
    lifecycle: str | None
    grace_until: float | None


@dataclass(frozen=True)
class Ledger:
    directory: Path
    name: str
    snapshot: Snapshot | None
    state: str
    waiter_down: str | None

    @property
    def ledger_id(self) -> str:
        return "" if self.snapshot is None else self.snapshot.ledger_id

    @property
    def fleet(self) -> str:
        return self.name if self.snapshot is None else self.snapshot.fleet


@dataclass(frozen=True)
class Outcome:
    state: str
    detail: Json
    conflict: bool = False


@dataclass
class _Watched:
    directory: Path
    stat_key: tuple[int, int, int] | None = None
    snapshot: Snapshot | None = None
    mismatch: bool = False
    readable: bool = False


def canonical(value: object) -> bytes:
    packed = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return packed.encode("utf-8")


def digest_of(document: Json) -> str:
    body = {key: value for key, value in document.items() if key != "digest"}
    return hashlib.sha256(canonical(body)).hexdigest()


def grace_seconds(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.timestamp()


def in_grace(facts: LedgerFacts, now: float) -> bool:
    grace = facts.grace_until
    return facts.lifecycle == "restarting" and grace is not None and now < grace


def ledger_state(facts: LedgerFacts, now: float) -> str:
    if facts.claimed_twice:
        return "claimed_twice"
    if facts.mismatch:
        return "mismatch"
    if facts.lifecycle in STOPPED:
        return "down"
    if facts.lifecycle == "restarting":
        return "restarting" if in_grace(facts, now) else "down"
    if facts.seen and not facts.readable:
        return "offline"
    if not facts.seen:
        return "syncing"
    return "current" if facts.lifecycle == "running" else "mismatch"


def waiter_down(snapshot: Snapshot | None) -> str | None:
    if snapshot is None or snapshot.lifecycle != "running":
        return None
    return snapshot.waiter_down_since


def _texts(source: Json, names: tuple[str, ...]) -> bool:
    return all(isinstance(source.get(name), str) for name in names)


def _dicts(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, dict) for item in value)


def _card_ok(card: object) -> bool:
    if not isinstance(card, dict) or not _texts(card, CARD_TEXTS):
        return False
    raw_card_id, rev = card.get("raw_card_id"), whole(card.get("rev"))
    if not isinstance(raw_card_id, str) or RAW_CARD_ID.fullmatch(raw_card_id) is None:
        return False
    if rev is None or rev < 0:
        return False
    changed, options = card.get("what_changed"), card.get("options")
    proofs, risk = card.get("proof"), card.get("risk")
    if not isinstance(changed, list) or not _dicts(options) or not _dicts(risk):
        return False
    if not all(isinstance(line, str) for line in changed) or not _dicts(proofs):
        return False
    for option in options or []:
        if not _texts(option, ("key", "label")):
            return False
        if option.get("door", "two_way") not in DOORS:
            return False
    for proof in proofs or []:
        if not _texts(proof, PROOF_TEXTS) or whole(proof.get("bytes")) is None:
            return False
        if not isinstance(proof.get("verified"), bool):
            return False
    return True


def _ask_ok(ask: object) -> bool:
    if not isinstance(ask, dict) or not _texts(ask, ASK_TEXTS):
        return False
    ask_id, sort = ask.get("id"), ask.get("sort")
    if not isinstance(ask_id, str) or ASK_ID.fullmatch(ask_id) is None:
        return False
    if ask.get("lifecycle") not in ASK_LIFECYCLES or ask.get("door") not in DOORS:
        return False
    if whole(ask.get("stage")) is None:
        return False
    if not isinstance(ask.get("stage_entered_at"), (str, type(None))):
        return False
    if not isinstance(sort, list) or len(sort) != 4:
        return False
    if any(whole(item) is None for item in sort):
        return False
    return ask.get("card") is None or _card_ok(ask["card"])


def _waiter_down_since(health: object) -> str | None:
    if not isinstance(health, dict) or health.get("commander_waiter") != "down":
        return None
    since = health.get("since")
    return since if isinstance(since, str) else None


def parse_snapshot(raw: bytes) -> Snapshot:
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError):
        raise SnapshotRefusedError("the projection is not JSON") from None
    if not isinstance(document, dict) or document.get("format") != "fleet/1":
        raise SnapshotRefusedError("the projection format is unknown")
    if any(name not in document for name in REQUIRED):
        raise SnapshotRefusedError("the projection lacks a required key")
    digest = document["digest"]
    if not isinstance(digest, str) or not hmac.compare_digest(
        digest.encode("utf-8"), digest_of(document).encode("utf-8")
    ):
        raise SnapshotRefusedError("the projection digest does not match")
    ledger_id, fleet = document["ledger_id"], label(document["fleet"], 64)
    epoch, seq = whole(document["epoch"]), whole(document["seq"])
    commander, asks = document["commander"], document["asks"]
    if not isinstance(ledger_id, str) or LEDGER_ID.fullmatch(ledger_id) is None:
        raise SnapshotRefusedError("the ledger id is invalid")
    if epoch is None or seq is None or not 0 <= epoch <= 999_999_999 or seq < 0:
        raise SnapshotRefusedError("the epoch or seq is invalid")
    if fleet is None or document["lifecycle"] not in LIFECYCLES:
        raise SnapshotRefusedError("the fleet name or lifecycle is invalid")
    if not isinstance(commander, dict) or not _texts(commander, ("seat_id", "home")):
        raise SnapshotRefusedError("the commander is invalid")
    if not isinstance(asks, list) or not all(_ask_ok(ask) for ask in asks):
        raise SnapshotRefusedError("an ask is invalid")
    if len({ask["id"] for ask in asks}) != len(asks):
        raise SnapshotRefusedError("an ask id repeats")
    return Snapshot(
        ledger_id=ledger_id,
        epoch=epoch,
        seq=seq,
        fleet=fleet,
        lifecycle=document["lifecycle"],
        grace_until=grace_seconds(document.get("grace_until")),
        commander_seat=commander["seat_id"],
        commander_home=commander["home"],
        asks=tuple(asks),
        waiter_down_since=_waiter_down_since(document.get("health")),
        digest=digest,
    )


class FleetWatcher:
    def __init__(self, sfleet_home: Path, clock: Callable[[], float] = time.time) -> None:
        self._root = sfleet_home / "fleets"
        self._clock = clock
        self._lock = threading.Lock()
        self._watched: dict[str, _Watched] = {}
        self._signature: tuple[tuple[str, str, str, str], ...] = ()

    def _read(self, entry: _Watched) -> None:
        try:
            with plain_folder(entry.directory, "projection") as folder:
                info = os.stat("fleet-1.json", dir_fd=folder, follow_symlinks=False)
                key = (info.st_mtime_ns, info.st_size, info.st_ino)
                if entry.readable and key == entry.stat_key:
                    return
                raw = read_plain("fleet-1.json", PROJECTION_BYTES, dir_fd=folder)
        except OSError:
            entry.readable, entry.stat_key = False, None
            return
        entry.readable, entry.stat_key = True, key
        try:
            snapshot = parse_snapshot(raw)
        except SnapshotRefusedError:
            entry.mismatch = True
            return
        held = entry.snapshot
        if held is not None and held.ledger_id == snapshot.ledger_id:
            was, now = (held.epoch, held.seq), (snapshot.epoch, snapshot.seq)
            if now < was or (now == was and snapshot.digest != held.digest):
                entry.mismatch = True
                return
        entry.snapshot, entry.mismatch = snapshot, False

    def _ledgers(self) -> list[Ledger]:
        now = self._clock()
        claims: dict[str, int] = {}
        for entry in self._watched.values():
            if entry.snapshot is not None:
                held = entry.snapshot.ledger_id
                claims[held] = claims.get(held, 0) + 1
        ledgers = []
        for name in sorted(self._watched):
            entry = self._watched[name]
            snapshot = entry.snapshot
            facts = LedgerFacts(
                claimed_twice=snapshot is not None and claims[snapshot.ledger_id] > 1,
                mismatch=entry.mismatch,
                seen=snapshot is not None,
                readable=entry.readable,
                lifecycle=None if snapshot is None else snapshot.lifecycle,
                grace_until=None if snapshot is None else snapshot.grace_until,
            )
            state = ledger_state(facts, now)
            ledgers.append(Ledger(entry.directory, name, snapshot, state, waiter_down(snapshot)))
        return ledgers

    def _folders(self) -> list[Path]:
        try:
            paths = list(self._root.glob("*/projection/fleet-1.json"))
        except OSError:
            return []
        folders = [path.parent.parent for path in paths]
        return [
            folder for folder in folders if FLEET_NAME.fullmatch(folder.name) is not None and not folder.is_symlink()
        ]

    def scan(self) -> bool:
        with self._lock:
            found = set()
            for directory in self._folders():
                found.add(directory.name)
                self._watched.setdefault(directory.name, _Watched(directory))
            for name, entry in self._watched.items():
                if name in found:
                    self._read(entry)
                else:
                    entry.readable, entry.stat_key = False, None
            signature = tuple(
                (
                    ledger.name,
                    ledger.state,
                    "" if ledger.snapshot is None else ledger.snapshot.digest,
                    "" if ledger.snapshot is None else str(ledger.snapshot.seq),
                )
                for ledger in self._ledgers()
            )
            changed = signature != self._signature
            self._signature = signature
            return changed

    def ledgers(self) -> list[Ledger]:
        with self._lock:
            return self._ledgers()

    def ledger(self, ledger_id: str) -> Ledger | None:
        for ledger in self.ledgers():
            if ledger.snapshot is not None and ledger.ledger_id == ledger_id:
                return ledger
        return None

    def ledger_ids(self) -> list[str]:
        return [ledger.ledger_id for ledger in self.ledgers() if ledger.snapshot is not None]

    def waiters_down(self) -> dict[str, str]:
        down: dict[str, str] = {}
        for ledger in self.ledgers():
            if ledger.snapshot is not None and ledger.waiter_down is not None:
                down.setdefault(ledger.snapshot.commander_seat, ledger.waiter_down)
        return down


def _checked_socket(fleet_dir: Path) -> Path:
    path = fleet_dir / "s.sock"
    try:
        folder, node = os.lstat(fleet_dir), os.lstat(path)
    except OSError:
        raise SockFailedError("the fleet socket is absent") from None
    owner = os.geteuid()
    if not stat.S_ISDIR(folder.st_mode) or folder.st_uid != owner:
        raise SockFailedError("the fleet folder is not this user's folder")
    if stat.S_IMODE(folder.st_mode) != 0o700:
        raise SockFailedError("the fleet folder is not private")
    if not stat.S_ISSOCK(node.st_mode) or node.st_uid != owner:
        raise SockFailedError("the fleet socket is not this user's socket")
    if stat.S_IMODE(node.st_mode) != 0o600:
        raise SockFailedError("the fleet socket is not private")
    return path


def sock_call(
    fleet_dir: Path,
    request: Json,
    *,
    seconds: float = SOCKET_SECONDS,
    peer: peercred.PeerUid = peercred.peer_uid,
) -> Json:
    path = _checked_socket(fleet_dir)
    line = json.dumps(request, ensure_ascii=False, separators=(",", ":")) + "\n"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(seconds)
            connection.connect(str(path))
            if peer(connection) != os.geteuid():
                raise SockFailedError("the fleet socket belongs to another user")
            connection.sendall(line.encode("utf-8"))
            with connection.makefile("rb") as reader:
                answer = reader.readline(REPLY_BYTES + 1)
    except OSError:
        raise SockFailedError("the fleet socket did not answer") from None
    if not answer.endswith(b"\n") or len(answer) > REPLY_BYTES:
        raise SockFailedError("the fleet socket answer is not one line")
    try:
        reply = json.loads(answer)
    except (ValueError, RecursionError):
        raise SockFailedError("the fleet socket answer is not JSON") from None
    if not isinstance(reply, dict):
        raise SockFailedError("the fleet socket answer is not an object")
    return reply


def hold_token(fleet_dir: Path, raw_card_id: str, rev: int, offer_hash: str) -> str | None:
    try:
        with plain_folder(fleet_dir, "projection") as folder:
            raw = read_plain("hold-tokens.json", TOKEN_FILE_BYTES, dir_fd=folder)
    except FileNotFoundError:
        return None
    except OSError:
        raise HoldTokensRefusedError("the hold-token file is not a plain file") from None
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(document, dict):
        return None
    listed = document.get("tokens")
    found: Any = document.get(f"{raw_card_id}:{rev}:{offer_hash}")
    if isinstance(listed, list):
        wanted = (raw_card_id, rev, offer_hash)
        for item in listed:
            if not isinstance(item, dict):
                continue
            named = (item.get("raw_card_id"), item.get("rev"), item.get("offer_hash"))
            if named == wanted:
                found = item.get("hold_token")
    return found if isinstance(found, str) else None


def find_proof(fleet_dir: Path, ask_id: str, sha256: str) -> Path | None:
    folder = fleet_dir / "bucket" / "tasks" / ask_id / "proofs"
    marker = "-" + sha256[:12]
    try:
        names = sorted(name for name in os.listdir(folder) if marker in name)
    except OSError:
        return None
    return folder / names[0] if names else None


def _plain(value: object) -> str | int | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    return value


def _reason(reply: Json) -> Json:
    detail = reply.get("detail")
    reason = detail.get("reason") if isinstance(detail, dict) else None
    if isinstance(reason, str) and RESULT_WORD.fullmatch(reason) is not None:
        return {"reason": reason}
    return {}


def outcome_of(reply: Json) -> Outcome:
    result = reply.get("result")
    if result in ("applied", "expired", "voided"):
        return Outcome(str(result), {})
    if result == "hold_superseded":
        current = whole(reply.get("current_rev"))
        return Outcome("superseded", {"currentRev": current})
    if result == "already_resolved":
        detail = {name: _plain(reply.get(name)) for name in ("by", "option", "at")}
        return Outcome("already_resolved", detail)
    if result == "key_conflict":
        return Outcome("rejected", {"result": "key_conflict"}, conflict=True)
    if isinstance(result, str) and RESULT_WORD.fullmatch(result) is not None:
        return Outcome("rejected", {"result": result, **_reason(reply)})
    return Outcome("rejected", _reason(reply))


def command(transport: Transport, fleet_dir: Path, request: Json) -> Outcome:
    try:
        return outcome_of(transport(fleet_dir, request))
    except SockFailedError:
        return fence(transport, fleet_dir, str(request["request_key"]))


def fence(transport: Transport, fleet_dir: Path, request_key: str) -> Outcome:
    request = {
        "op": "card_resolve_fence",
        "target_request_key": request_key,
        "void_if_absent": True,
    }
    try:
        return outcome_of(transport(fleet_dir, request))
    except SockFailedError:
        return Outcome("unknown", {})
