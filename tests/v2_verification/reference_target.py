import hashlib
import hmac
import html
import re
import threading
import uuid
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime

import verification_contract as vc
from verification_contract import JSON, Op, Reply

BUGS = frozenset({"accept_unsigned_card_resolve", "leak_hold_token", "html_proof_scripts"})
RISK_AXES = ("Blast radius", "Behavior", "Undo", "Evidence", "Sensitivity", "Novelty", "Dependencies")
SPOOL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.json")
NOTICE_FIELDS = frozenset(
    {"ask_id", "created_at_unix", "event", "fleet", "format", "id", "kind", "ledger_id", "summary", "urgent"}
)
TURN_OUTCOMES = ("normal", "error", "canceled")
LINK_STATES = ("connected", "silent", "offline")
FEATURES = ("quote", "delivered", "read", "answers", "media-range", "fleet-ledger", "forward", "preferences")
LIFECYCLES = frozenset({"running", "paused", "restarting", "down", "moved"})
PROJECT_COUNTS = ("active", "waiting", "stalled", "done")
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
UUID_TEXT = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
LEDGER_ID = re.compile(UUID_TEXT)
CARD_ID = re.compile(rf"fleet:({UUID_TEXT}):([0-9]{{1,9}}):([A-Za-z0-9._-]{{1,80}})")
ASK_KEY = re.compile(rf"({UUID_TEXT}):([0-9]{{1,9}}):([a-z0-9][a-z0-9_-]{{0,28}})")
SEAT_ID = re.compile(r"[a-z][a-z0-9-]{0,31}")
CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
MESSAGE_ID = re.compile(r"[\x21-\x7e]{1,256}")
REQUEST_KEY = re.compile(r"[A-Za-z0-9_-]{8,80}")
NONCE = re.compile(r"[A-Za-z0-9_-]{8,80}")
SINGLE_RANGE = re.compile(r"bytes=([0-9]{0,18})-([0-9]{0,18})")
KEY_ID = "qd-web-1"
NOTE_LIMIT = 4000
QUOTE_LIMIT = 280
MAX_ATTACHMENTS = 8
ALERT_SECONDS = 60
QUIET_SECONDS = 3600
STALE_AFTER = 45
OFFLINE_AFTER = 180
STREAM_GRACE = 10
RANK_LOW = -(2**31)
RANK_HIGH = 2**31 - 1
WRITE_FIELDS: dict[str, frozenset[str]] = {
    "chat_send": frozenset({"seat", "client_id", "text", "quote", "attachments", "forwardedFrom"}),
    "chat_forward": frozenset({"to_seat", "from_seat", "msg_id", "client_id"}),
    "web_answer": frozenset({"card_id", "rev", "offer_hash", "option_key", "note", "request_key"}),
    "web_rank": frozenset({"ask_key", "captain_rank", "request_key"}),
    "web_fetch_proof": frozenset({"ask_key", "proof_sha256", "request_key"}),
    "settings_put": frozenset({"theme"}),
    "snapshot_push": frozenset({"session_nonce", "snapshot"}),
}


class RefusalError(Exception):
    def __init__(self, status: int, code: str, body: dict[str, JSON] | None = None) -> None:
        super().__init__(code)
        self.reply = Reply(status, code, body or {})


@dataclass
class Message:
    msg_id: str
    sender: str
    text: str
    client_id: str
    sent_at: int
    payload_sha: str
    delivered_at: int | None = None
    read_at: int | None = None
    answered: bool = False
    quote: dict[str, JSON] | None = None
    attachments: list[str] = field(default_factory=list)
    answers: list[str] = field(default_factory=list)
    forged_sender: bool = False
    forwarded_from: dict[str, JSON] | None = None


@dataclass
class Seat:
    seat_id: str
    realm: str
    messages: list[Message] = field(default_factory=list)
    spool: list[str] = field(default_factory=list)
    notices: dict[str, bool] = field(default_factory=dict)
    offered: set[str] = field(default_factory=set)
    holder: int | None = None
    down_since: int | None = None
    watched_down: int | None = None
    lock_symlink: bool = False
    draft: str | None = None
    pty_writes: int = 0
    gen: int = 1


@dataclass
class Ask:
    ask_id: str
    title: str
    door: str
    rev: int
    effect: str
    options: list[JSON]
    what_changed: list[str]
    proof: list[JSON]
    waiting_since: int
    raw_card_id: str
    captain_rank: int = 1
    resolved: dict[str, JSON] | None = None


@dataclass
class Receipt:
    payload_sha: str | None
    reply: Reply


@dataclass
class Ledger:
    ledger_id: str
    fleet: str
    machine_uid: str
    commander_seat: str
    commander_home: str
    epoch: int
    seq: int
    lifecycle: str = "running"
    asks: dict[str, Ask] = field(default_factory=dict)
    receipts: dict[str, Receipt] = field(default_factory=dict)


@dataclass
class Binding:
    machine_uid: str
    epoch: int
    seq: int
    digest: str
    session_nonce: str
    installed: dict[str, JSON]
    flag: str | None = None
    reason: str = ""


@dataclass
class Machine:
    uid: str
    session: str
    since: int
    link: str = "connected"


@dataclass
class Pending:
    ledger_id: str
    kind: str
    payload_sha: str
    ask_id: JSON
    envelope: dict[str, JSON]
    fence: dict[str, JSON]
    outcome: Reply | None = None


@dataclass
class Blob:
    mime: str
    data: bytes


@dataclass
class Rendered:
    rev: int
    offer_hash: str
    bullets: list[str]


@dataclass
class Device:
    drafts: dict[str, str] = field(default_factory=dict)
    chosen: dict[str, str] = field(default_factory=dict)
    armed: dict[str, tuple[int, int]] = field(default_factory=dict)
    rendered: dict[str, Rendered] = field(default_factory=dict)
    selection: list[str] = field(default_factory=list)
    selection_seat: str = ""
    viewed: dict[str, int] = field(default_factory=dict)
    seen: dict[str, int | None] = field(default_factory=dict)
    shown: str = ""
    width: int = 1440


@dataclass(frozen=True)
class CardRef:
    ledger_id: str
    ask: dict[str, JSON]


def bad(name: str) -> RefusalError:
    return RefusalError(400, "bad_request", {"field": name})


def not_found() -> RefusalError:
    return RefusalError(404, "not_found")


def whole_notice(envelope: Mapping[str, JSON]) -> bool:
    stamp, ask_id = envelope.get("created_at_unix"), envelope.get("ask_id")
    return (
        set(envelope) == NOTICE_FIELDS
        and all(isinstance(envelope.get(name), str) for name in ("event", "fleet", "ledger_id", "summary"))
        and isinstance(envelope.get("urgent"), bool)
        and isinstance(stamp, int)
        and not isinstance(stamp, bool)
        and (ask_id is None or isinstance(ask_id, str))
    )


def need_id(source: Mapping[str, JSON], name: str) -> str:
    value = source.get(name)
    if isinstance(value, str) and vc.ID_PATTERN.fullmatch(value):
        return value
    raise bad(name)


def need_match(source: Mapping[str, JSON], name: str, pattern: re.Pattern[str]) -> str:
    value = source.get(name)
    if isinstance(value, str) and pattern.fullmatch(value) is not None:
        return value
    raise bad(name)


def need_text(source: Mapping[str, JSON], name: str, limit: int) -> str:
    value = source.get(name)
    if not isinstance(value, str) or "\x00" in value:
        raise bad(name)
    if len(value.encode("utf-8", "surrogatepass")) > limit:
        raise RefusalError(413, "too_large", {"field": name})
    return value


def need_int(source: Mapping[str, JSON], name: str, low: int, high: int) -> int:
    value = source.get(name)
    if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
        return value
    raise bad(name)


def need_dict(source: Mapping[str, JSON], name: str) -> dict[str, JSON]:
    value = source.get(name)
    if isinstance(value, dict):
        return value
    raise bad(name)


def flag_of(source: Mapping[str, JSON], name: str) -> bool:
    value = source.get(name, False)
    if isinstance(value, bool):
        return value
    raise bad(name)


def id_list(source: Mapping[str, JSON], name: str) -> list[str]:
    value = source.get(name, [])
    if isinstance(value, list) and all(vc.is_safe_id(item) for item in value):
        return vc.strings(value)
    raise bad(name)


def answered(reply: Reply) -> Reply:
    return Reply(409, "superseded", reply.body) if reply.code == "hold_superseded" else reply


def terminal(code: str, body: dict[str, JSON] | None = None) -> Reply:
    return Reply(vc.RESULT_STATUS[code], code, body or {})


def iso(moment: int) -> str:
    return datetime.fromtimestamp(moment, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def clock_label(moment: int) -> str:
    return datetime.fromtimestamp(moment, tz=UTC).strftime("%H:%M")


def derive(seed: int, *parts: str) -> str:
    return hashlib.sha256("|".join((str(seed), *parts)).encode()).hexdigest()


def derive_uuid(seed: int, name: str) -> str:
    return str(uuid.UUID(bytes=hashlib.sha256(f"{seed}|uuid|{name}".encode()).digest()[:16], version=4))


def option(key: str, label: str, door: str) -> dict[str, JSON]:
    return {"key": key, "label": label, "door": door}


LEDGER_WORDS = {
    "syncing": "is still syncing",
    "stale": "is stale",
    "offline": "is offline",
    "down": "fleet is down",
    "restarting": "fleet is restarting",
    "mismatch": "source needs update",
    "claimed_twice": "ledger is claimed by two machines",
}


def armed_warning(effect: JSON) -> str:
    return f"ONE-WAY \u00b7 ARMED \u00b7 Tap again within 5 seconds. Effect: {effect}. This cannot be undone."


def layout_for(width: int) -> dict[str, JSON]:
    phone = width < 700
    return {
        "columns": 1 if phone else 2 if width < 1300 else 3,
        "min_touch_px": 44,
        "composer_font_px": 17 if phone else 15,
        "overflow_x": False,
    }


def message_state(message: Message) -> str:
    if message.read_at is not None:
        return "read"
    return "sent" if message.delivered_at is None else "delivered"


def png_well_formed(data: bytes) -> bool:
    position, started = 8, False
    while position + 12 <= len(data):
        length = int.from_bytes(data[position : position + 4], "big")
        kind = data[position + 4 : position + 8]
        end = position + 12 + length
        if end > len(data) or zlib.crc32(data[position + 4 : end - 4]) != int.from_bytes(data[end - 4 : end], "big"):
            return False
        if not started and (kind != b"IHDR" or length != 13):
            return False
        if kind == b"IEND":
            return end == len(data)
        position, started = end, True
    return False


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    matched = None if header is None else SINGLE_RANGE.fullmatch(header.strip())
    if matched is None or not (matched.group(1) or matched.group(2)):
        return None
    first, last = matched.group(1), matched.group(2)
    unsatisfiable = RefusalError(416, "range")
    if not first:
        if int(last) == 0 or size == 0:
            raise unsatisfiable
        return max(0, size - int(last)), size - 1
    start = int(first)
    end = min(int(last), size - 1) if last else size - 1
    if start >= size or end < start:
        raise unsatisfiable
    return start, end


class ReferenceTarget:
    def __init__(self, bugs: Iterable[str] = (), mode: str = "hosted") -> None:
        self._bugs = frozenset(bugs)
        if self._bugs - BUGS:
            raise ValueError(f"unknown planted bug: {sorted(self._bugs - BUGS)}")
        self._mode = mode
        self._lock = threading.RLock()
        self._handlers: dict[str, Callable[[Op], Reply]] = {
            "meta": self._meta,
            "fleets": self._fleets,
            "chats": self._chats,
            "chat_send": self._chat_send,
            "chat_read": self._chat_read,
            "chat_forward": self._chat_forward,
            "seat_reply": self._seat_reply,
            "waiter_arm": self._waiter_arm,
            "waiter_kill": self._waiter_kill,
            "waiter_wake": self._waiter_wake,
            "runtime_turn": self._runtime_turn,
            "seat_spool_drop": self._seat_spool_drop,
            "fs_symlink": self._fs_symlink,
            "sock_call": self._sock_call,
            "spool_drop": self._spool_drop,
            "web_answer": self._web_answer,
            "web_rank": self._web_rank,
            "web_fetch_proof": self._web_fetch_proof,
            "uplink_capture": self._uplink_capture,
            "snapshot_push": self._snapshot_push,
            "card_rotate": self._card_rotate,
            "media_put": self._media_put,
            "captain_upload": self._captain_upload,
            "media_get": self._media_get,
            "media_probe": self._media_probe,
            "settings_get": self._settings_get,
            "settings_put": self._settings_put,
            "clock_advance": self._clock_advance,
            "machine_link": self._machine_link,
            "watchdog_tick": self._watchdog_tick,
            "ui": self._ui,
        }
        self._ui_actions: dict[str, Callable[[Device, Op], Reply]] = {
            "open_docket": self._ui_open_docket,
            "leave_docket": self._ui_leave_docket,
            "enter_docket": self._ui_open_docket,
            "refresh": self._ui_refresh,
            "idle": self._ui_idle,
            "hold_reads": self._ui_hold_reads,
            "type_draft": self._ui_type_draft,
            "choose": self._ui_choose,
            "scroll": self._ui_scroll,
            "tap_primary": self._ui_tap_primary,
            "open_chat": self._ui_open_chat,
            "select_messages": self._ui_select_messages,
            "copy_selection": self._ui_copy_selection,
            "copy_recovery": self._ui_copy_recovery,
            "render_message": self._ui_render_message,
            "theme_controls": self._ui_theme_controls,
            "open_proof": self._ui_open_proof,
            "verify_download": self._ui_verify_download,
        }
        self.reset(vc.SEED)

    @property
    def name(self) -> str:
        return "reference" if not self._bugs else "reference:" + ",".join(sorted(self._bugs))

    @property
    def parallel(self) -> bool:
        return False

    def close(self) -> None:
        with self._lock:
            self._devices.clear()

    def reset(self, seed: int) -> None:
        with self._lock:
            self._seed = seed
            self._clock = vc.BASE_CLOCK
            self._counter = 0
            self._key = derive(seed, "signer").encode()
            self._theme = "system"
            self._theme_at: int | None = None
            self._seats = {seat_id: Seat(seat_id, vc.realm_of(seat_id)) for seat_id in vc.SEATS}
            self._machines = {
                uid: Machine(uid, derive(seed, "session", uid)[:16], vc.BASE_CLOCK) for uid in vc.MACHINES
            }
            self._ledgers: dict[str, Ledger] = {}
            self._bindings: dict[str, Binding] = {}
            self._blobs: dict[str, Blob] = {}
            self._grants: set[tuple[str, str]] = set()
            self._pending: dict[str, Pending] = {}
            self._decisions: list[JSON] = []
            self._sends: list[int] = []
            self._devices: dict[str, Device] = {}
            self._build()

    def apply(self, op: Op) -> Reply:
        with self._lock:
            kind = op.get("op")
            handler = self._handlers.get(kind) if isinstance(kind, str) else None
            if handler is None:
                return Reply(400, "unknown_op")
            try:
                return handler(op)
            except RefusalError as refusal:
                return refusal.reply

    def served_bytes(self, op: Op) -> bytes | None:
        with self._lock:
            blob = self._blobs.get(vc.as_str(op.get("sha256")))
            if blob is None:
                return None
            try:
                span = parse_range(vc.range_header(op.get("range")), len(blob.data))
            except RefusalError:
                return None
            return blob.data if span is None else blob.data[span[0] : span[1] + 1]

    def control_view(self) -> dict[str, JSON]:
        with self._lock:
            snapshots: dict[str, JSON] = {ledger_id: binding.installed for ledger_id, binding in self._bindings.items()}
            return {"clock": self._clock, "snapshots": snapshots, "local": self._local()}

    def observe(self) -> dict[str, JSON]:
        with self._lock:
            threads: dict[str, JSON] = {seat.seat_id: self._thread(seat) for seat in self._seats.values()}
            listed = self._fleets_body()
            rows: list[JSON] = [
                {
                    "ledgerId": ledger_id,
                    "machineUid": binding.machine_uid,
                    "ledgerState": self._ledger_state(ledger_id),
                    "fleet": binding.installed.get("fleet"),
                    "epoch": binding.epoch,
                    "seq": binding.seq,
                    "snapshot": binding.installed,
                }
                for ledger_id, binding in self._bindings.items()
            ]
            return {
                "clock": self._clock,
                "meta": self._meta_body(),
                "fleets": {"ledgers": rows, "cards": listed.get("cards"), "queue": listed.get("queue")},
                "threads": threads,
                "theme": self._theme,
                "local": self._local(),
            }

    def _build(self) -> None:
        proof = b"pytest 99/99 passed\n"
        proof_sha = vc.sha256_hex(proof)
        check: dict[str, JSON] = {
            "kind": "check",
            "label": "pytest 99/99",
            "sha256": proof_sha,
            "bytes": len(proof),
            "verified": True,
        }
        deploy = Ask(
            "a42",
            "Deploy the prep script update",
            "one_way",
            3,
            "Deploy the prep script update on devbox-s1",
            [option("A", "Approve deploy", "one_way"), option("B", "Send back for changes", "two_way")],
            ["Re-ran 99/99 tests under umask 0002 and 0022"],
            [check],
            vc.BASE_CLOCK - 1800,
            "card-a42-3",
        )
        rename = Ask(
            "a43",
            "Rename the staging bucket alias",
            "two_way",
            1,
            "Rename the staging bucket alias in the fleet notes",
            [option("A", "Rename now", "two_way"), option("B", "Keep the old alias", "two_way")],
            ["Listed every reference to the old alias"],
            [],
            vc.BASE_CLOCK - 900,
            "card-a43-1",
        )
        tidy = Ask(
            "a42",
            "Tidy the side fleet worktrees",
            "two_way",
            3,
            "Remove merged worktrees on m3-max",
            [option("A", "Tidy now", "two_way"), option("B", "Leave them", "two_way")],
            ["Counted 4 merged worktrees"],
            [],
            vc.BASE_CLOCK - 600,
            "card-a42-3",
        )
        main = self._add_ledger(vc.FLEET_MAIN, vc.MACHINE_DEVBOX, vc.SEAT_A, "hosted", [deploy, rename])
        self._add_ledger(vc.FLEET_SIDE, vc.MACHINE_LAPTOP, vc.SEAT_B, "local", [tidy])
        self._blobs[proof_sha] = Blob(vc.PLAIN_MIME, proof)
        self._grants.add((vc.fleet_realm(main), proof_sha))

    def _add_ledger(self, fleet: str, machine_uid: str, seat_id: str, home: str, asks: list[Ask]) -> str:
        ledger = Ledger(derive_uuid(self._seed, fleet), fleet, machine_uid, seat_id, home, 3, 18422)
        ledger.asks = {ask.ask_id: ask for ask in asks}
        document = self._document(ledger)
        self._ledgers[ledger.ledger_id] = ledger
        self._bindings[ledger.ledger_id] = Binding(
            machine_uid,
            ledger.epoch,
            ledger.seq,
            vc.as_str(document.get("digest")),
            self._machines[machine_uid].session,
            document,
        )
        return ledger.ledger_id

    def _token(self, ledger: Ledger, ask: Ask) -> str:
        return derive(self._seed, "hold", ledger.ledger_id, ask.ask_id, str(ask.rev))[:40]

    def _card_body(self, ledger: Ledger, ask: Ask) -> dict[str, JSON]:
        risk: list[JSON] = [
            {"axis": axis, "level": 1, "source": "LEDGER" if index % 2 == 0 else "CLAIMED", "detail": ask.effect}
            for index, axis in enumerate(RISK_AXES)
        ]
        held = ask.resolved is None
        body: dict[str, JSON] = {
            "raw_card_id": ask.raw_card_id if held else f"status-{ask.ask_id}",
            "rev": ask.rev if held else 0,
            "effect": ask.effect if held else ask.title,
            "what_changed": vc.jlist(ask.what_changed) if held else [],
            "options": list(ask.options) if held else [],
            "proof": list(ask.proof) if held else [],
            "risk": risk,
        }
        body["offer_hash"] = vc.offer_hash(body)
        if held and "leak_hold_token" in self._bugs:
            body["hold_token"] = self._token(ledger, ask)
        return body

    def _document(self, ledger: Ledger) -> dict[str, JSON]:
        asks: list[JSON] = [
            {
                "id": ask.ask_id,
                "title": ask.title,
                "project": "workstation",
                "stage": 4,
                "stage_name": "review",
                "lifecycle": "waiting" if ask.resolved is None else "active",
                "door": ask.door,
                "waiting_on": "captain" if ask.resolved is None else "commander",
                "stage_entered_at": iso(ask.waiting_since),
                "sort": [1, ask.captain_rank, 0, ask.waiting_since],
                "card": self._card_body(ledger, ask),
            }
            for ask in ledger.asks.values()
        ]
        document: dict[str, JSON] = {
            "format": "fleet/1",
            "ledger_id": ledger.ledger_id,
            "epoch": ledger.epoch,
            "seq": ledger.seq,
            "fleet": ledger.fleet,
            "lifecycle": ledger.lifecycle,
            "grace_until": None,
            "moved_to": None,
            "commander": {"seat_id": ledger.commander_seat, "home": ledger.commander_home},
            "health": {
                "writer": "up",
                "commander_waiter": "unconfirmed",
                "commander_notice": "ok",
                "since": iso(vc.BASE_CLOCK),
            },
            "asks": asks,
            "closed_recent": [],
        }
        document["digest"] = vc.fleet_digest(document)
        return document

    def _publish(self, ledger: Ledger) -> None:
        ledger.seq += 1
        self._install(ledger)

    def _install(self, ledger: Ledger) -> None:
        binding = self._bindings[ledger.ledger_id]
        if self._machines[ledger.machine_uid].link != "connected" or binding.flag is not None:
            return
        document = self._document(ledger)
        binding.epoch, binding.seq = ledger.epoch, ledger.seq
        binding.digest = vc.as_str(document.get("digest"))
        binding.installed = document

    def _machine_state(self, machine: Machine) -> str:
        age = self._clock - machine.since
        if machine.link == "connected":
            return "connected"
        if machine.link == "silent":
            return "connected" if age < STALE_AFTER else "stale" if age <= OFFLINE_AFTER else "offline"
        return "syncing" if age <= STREAM_GRACE else "offline"

    def _ledger_state(self, ledger_id: str) -> str:
        binding = self._bindings[ledger_id]
        if binding.flag is not None:
            return binding.flag
        if binding.installed.get("lifecycle") != "running":
            return "down"
        state = self._machine_state(self._machines[binding.machine_uid])
        return "current" if state == "connected" else state

    def _offers(self, ledger_id: str) -> list[dict[str, JSON]]:
        asks = [vc.as_dict(ask) for ask in vc.as_list(self._bindings[ledger_id].installed.get("asks"))]
        return [
            ask for ask in asks if vc.as_list(vc.dig(ask, "card", "options")) and ask.get("waiting_on") == "captain"
        ]

    def _meta_body(self) -> dict[str, JSON]:
        machines: list[JSON] = []
        for machine in self._machines.values():
            ledgers: list[JSON] = [
                {
                    "ledgerId": ledger_id,
                    "fleet": binding.installed.get("fleet"),
                    "ledgerState": self._ledger_state(ledger_id),
                    "epoch": binding.epoch,
                    "seq": binding.seq,
                    "actionableCount": len(self._offers(ledger_id))
                    if self._ledger_state(ledger_id) == "current"
                    else 0,
                }
                for ledger_id, binding in self._bindings.items()
                if binding.machine_uid == machine.uid
            ]
            machines.append(
                {
                    "machineUid": machine.uid,
                    "label": machine.uid,
                    "machineState": self._machine_state(machine),
                    "heardAt": iso(self._clock if machine.link == "connected" else machine.since),
                    "ledgers": ledgers,
                }
            )
        local = self._mode == "local"
        return {
            "mode": self._mode,
            "auth": "loopback-cookie" if local else "oidc-cookie",
            "oneWayPolicy": "deterministic-local" if local else "signed-hosted",
            "machines": machines,
            "features": vc.jlist(FEATURES),
            "preferences": {"theme": self._theme},
        }

    def _fleets_body(self) -> dict[str, JSON]:
        asks: list[JSON] = []
        cards: list[JSON] = []
        queue: list[dict[str, JSON]] = []
        projects: dict[str, dict[str, JSON]] = {}
        for ledger_id, binding in self._bindings.items():
            state = self._ledger_state(ledger_id)
            machine = self._machines[binding.machine_uid]
            document = binding.installed
            epoch = vc.as_int(document.get("epoch"))
            commander = vc.as_dict(document.get("commander"))
            for item in vc.as_list(document.get("asks")):
                ask = vc.as_dict(item)
                card = vc.as_dict(ask.get("card"))
                ask_id = vc.as_str(ask.get("id"))
                raw = vc.as_str(card.get("raw_card_id"))
                ask_key = vc.global_ask_key(ledger_id, epoch, ask_id)
                card_id = vc.global_card_id(ledger_id, epoch, raw)
                asks.append(
                    {
                        "id": ask_key,
                        "ledgerId": ledger_id,
                        "epoch": epoch,
                        "askId": ask_id,
                        "machineUid": machine.uid,
                        "machineLabel": machine.uid,
                        "fleet": document.get("fleet"),
                        "title": ask.get("title"),
                        "project": ask.get("project"),
                        "stage": ask.get("stage"),
                        "stageName": ask.get("stage_name"),
                        "lifecycle": ask.get("lifecycle"),
                        "door": ask.get("door"),
                        "waitingOn": ask.get("waiting_on"),
                        "stageEnteredAt": ask.get("stage_entered_at"),
                        "sort": ask.get("sort"),
                        "ledgerState": state,
                        "cardId": card_id,
                    }
                )
                name = vc.as_str(ask.get("project"))
                tally: dict[str, JSON] = dict.fromkeys(PROJECT_COUNTS, 0)
                project = projects.setdefault(name, {"project": name, "counts": tally, "lanes": []})
                counts = vc.as_dict(project.get("counts"))
                bucket = vc.as_str(ask.get("lifecycle"))
                if bucket in counts:
                    counts[bucket] = vc.as_int(counts.get(bucket)) + 1
                vc.as_list(project.get("lanes")).append(ask_key)
                proofs: list[JSON] = [
                    {
                        **vc.as_dict(proof),
                        "available": (vc.fleet_realm(ledger_id), vc.dig(proof, "sha256")) in self._grants,
                    }
                    for proof in vc.as_list(card.get("proof"))
                ]
                cards.append(
                    {
                        "id": card_id,
                        "answerState": "pending",
                        "epoch": epoch,
                        "rev": card.get("rev"),
                        "offerHash": card.get("offer_hash"),
                        "origin": {
                            "askId": ask_id,
                            "commander": commander.get("seat_id"),
                            "commanderHome": commander.get("home"),
                            "fleet": document.get("fleet"),
                            "ledgerId": ledger_id,
                            "machineLabel": machine.uid,
                            "machineUid": machine.uid,
                            "rawCardId": raw,
                        },
                        "title": ask.get("title"),
                        "door": ask.get("door"),
                        "effect": card.get("effect"),
                        "whatChanged": card.get("what_changed"),
                        "options": card.get("options"),
                        "proof": proofs,
                        "risk": card.get("risk"),
                        "sort": ask.get("sort"),
                        "ledgerState": state,
                        "asOf": iso(self._clock if machine.link == "connected" else machine.since),
                        "answer": None,
                    }
                )
                if "hold_token" in card:
                    vc.as_dict(cards[-1])["holdToken"] = card.get("hold_token")
                if ask in self._offers(ledger_id):
                    queue.append(
                        {
                            "cardId": card_id,
                            "kind": "fleet",
                            "sort": ask.get("sort"),
                            "askId": ask_key,
                            "ledgerId": ledger_id,
                            "actionable": state == "current",
                        }
                    )
        ordered = sorted(queue, key=vc.queue_key)
        return {
            "machines": self._meta_body().get("machines"),
            "asks": asks,
            "projects": [projects[name] for name in sorted(projects)],
            "queue": vc.jlist(ordered),
            "cards": cards,
        }

    def _local(self) -> dict[str, JSON]:
        tokens: dict[str, JSON] = {}
        secrets: list[JSON] = []
        for ledger in self._ledgers.values():
            open_tokens: dict[str, JSON] = {
                ask.ask_id: self._token(ledger, ask) for ask in ledger.asks.values() if ask.resolved is None
            }
            tokens[ledger.ledger_id] = open_tokens
            secrets.extend(open_tokens.values())
        seats: dict[str, JSON] = {
            seat.seat_id: {
                "spool": vc.jlist(seat.spool),
                "notices": vc.jlist(seat.notices),
                "holders": [] if seat.holder is None else [seat.holder],
                "pty_writes": seat.pty_writes,
                "gen": seat.gen,
                "health": self._local_health(seat),
            }
            for seat in self._seats.values()
        }
        pending: dict[str, JSON] = {
            key: None if record.outcome is None else record.outcome.code for key, record in self._pending.items()
        }
        sessions: dict[str, JSON] = {machine.uid: machine.session for machine in self._machines.values()}
        return {
            "secrets": secrets,
            "hold_tokens": tokens,
            "seats": seats,
            "pending": pending,
            "sessions": sessions,
            "decisions": list(self._decisions),
        }

    def _captain(self, op: Op) -> None:
        if vc.actor_of(op) != vc.CAPTAIN:
            raise RefusalError(401, "session")

    def _exact(self, op: Op) -> None:
        allowed = WRITE_FIELDS[vc.as_str(op.get("op"))] | {"op", "actor"}
        if not set(op) <= allowed:
            raise bad("fields")

    def _seat(self, source: Mapping[str, JSON], name: str = "seat") -> Seat:
        seat_id = source.get(name)
        seat = self._seats.get(seat_id) if isinstance(seat_id, str) else None
        if seat is None:
            raise not_found()
        return seat

    def _ledger(self, source: Mapping[str, JSON]) -> Ledger:
        ledger = self._ledgers.get(need_id(source, "ledger"))
        if ledger is None:
            raise RefusalError(404, "unknown_ledger")
        return ledger

    def _open_asks(self) -> Iterator[tuple[str, int, dict[str, JSON]]]:
        for ledger_id, binding in self._bindings.items():
            epoch = vc.as_int(binding.installed.get("epoch"))
            for ask in vc.as_list(binding.installed.get("asks")):
                if vc.as_list(vc.dig(ask, "card", "options")):
                    yield ledger_id, epoch, vc.as_dict(ask)

    def _card(self, card_id: str) -> CardRef:
        for ledger_id, epoch, ask in self._open_asks():
            if vc.global_card_id(ledger_id, epoch, vc.as_str(vc.dig(ask, "card", "raw_card_id"))) == card_id:
                return CardRef(ledger_id, ask)
        raise not_found()

    def _ask(self, ask_key: str) -> CardRef:
        for ledger_id, epoch, ask in self._open_asks():
            if vc.global_ask_key(ledger_id, epoch, vc.as_str(ask.get("id"))) == ask_key:
                return CardRef(ledger_id, ask)
        raise not_found()

    def _meta(self, op: Op) -> Reply:
        self._captain(op)
        return Reply(200, "meta", self._meta_body())

    def _fleets(self, op: Op) -> Reply:
        self._captain(op)
        return Reply(200, "fleets", self._fleets_body())

    def _local_health(self, seat: Seat) -> list[JSON]:
        if seat.holder is not None or seat.down_since is None:
            return []
        recovery = f"qd seat arm --seat {seat.seat_id}"
        return [{"kind": "waiter_down", "since": iso(seat.down_since), "recovery": recovery}]

    def _alerts(self, seat: Seat) -> dict[str, JSON]:
        alerts: dict[str, JSON] = {}
        waiting = [m for m in seat.messages if m.sender == vc.CAPTAIN]
        late = [m.sent_at for m in waiting if m.delivered_at is None and self._clock - m.sent_at > ALERT_SECONDS]
        if late:
            alerts["undelivered"] = {"since": iso(min(late))}
        unread = [
            m.delivered_at
            for m in waiting
            if m.delivered_at is not None and m.read_at is None and self._clock - m.delivered_at > ALERT_SECONDS
        ]
        if unread:
            alerts["deliveredUnread"] = {"since": iso(min(unread))}
        quiet = [m.sent_at for m in waiting if not m.answered and self._clock - m.sent_at > QUIET_SECONDS]
        if quiet:
            alerts["quiet"] = {"since": iso(min(quiet))}
        return alerts

    def _health(self, seat: Seat) -> list[JSON]:
        kinds = {"undelivered": "not_delivered", "deliveredUnread": "delivered_unread", "quiet": "quiet"}
        flags: list[JSON] = [
            {"kind": kinds[name], "since": vc.dig(alert, "since")} for name, alert in self._alerts(seat).items()
        ]
        return [*self._local_health(seat), *flags]

    def _message_json(self, message: Message) -> dict[str, JSON]:
        attached: list[JSON] = [
            {"sha256": sha, "mime": blob.mime, "size": len(blob.data), "name": f"file-{sha[:12]}"}
            for sha in message.attachments
            if (blob := self._blobs.get(sha)) is not None
        ]
        return {
            "id": message.msg_id,
            "sender": message.sender,
            "text": message.text,
            "clientId": message.client_id,
            "state": message_state(message),
            "at": iso(message.sent_at),
            "deliveredAt": None if message.delivered_at is None else iso(message.delivered_at),
            "readAt": None if message.read_at is None else iso(message.read_at),
            "quote": message.quote,
            "attachments": vc.jlist(message.attachments),
            "attached": attached,
            "answers": vc.jlist(message.answers),
            "forgedSender": message.forged_sender,
            "forwardedFrom": message.forwarded_from,
        }

    def _thread(self, seat: Seat) -> dict[str, JSON]:
        owed = [m.msg_id for m in seat.messages if m.sender == vc.CAPTAIN and not m.answered]
        return {
            "seat": seat.seat_id,
            "messages": [self._message_json(message) for message in seat.messages],
            "owed": vc.jlist(owed),
            "health": self._health(seat),
        }

    def _chats(self, op: Op) -> Reply:
        self._captain(op)
        rows: list[JSON] = []
        for seat in self._seats.values():
            last = seat.messages[-1] if seat.messages else None
            alerts = self._alerts(seat)
            if seat.watched_down is not None:
                alerts = {**alerts, "waiterDown": {"since": iso(seat.watched_down)}}
            marks = [(m.msg_id, m.delivered_at, m.read_at, m.answered) for m in seat.messages]
            rows.append(
                {
                    "bot": {"id": seat.seat_id, "name": seat.seat_id},
                    "preview": "" if last is None else last.text[:160],
                    "at": "" if last is None else iso(last.sent_at),
                    "last": "" if last is None else last.msg_id,
                    "unread": last is not None and last.sender != vc.CAPTAIN,
                    "rev": int(derive(self._seed, repr(marks), vc.canonical_json(alerts))[:13], 16),
                    **alerts,
                }
            )
        return Reply(200, "chats", {"rows": rows})

    def _chat_read(self, op: Op) -> Reply:
        seat = self._seat(op)
        self._captain(op)
        return Reply(200, "thread", self._thread(seat))

    def _store(self, seat: Seat, draft: Message) -> tuple[Message, bool]:
        for known in seat.messages:
            if (known.sender, known.client_id) == (draft.sender, draft.client_id):
                if known.payload_sha != draft.payload_sha:
                    raise RefusalError(409, "key_conflict")
                return known, True
        self._counter += 1
        draft.msg_id = f"m-{self._counter:04d}"
        seat.messages.append(draft)
        return draft, False

    def _deliver_backlog(self, seat: Seat) -> None:
        if seat.holder is None:
            return
        for message in seat.messages:
            if message.sender == vc.CAPTAIN and message.delivered_at is None:
                message.delivered_at = self._clock
                seat.spool.append(message.msg_id)

    def _sent(self, message: Message, duplicate: bool) -> Reply:
        return Reply(200, "sent", {**self._message_json(message), "msg_id": message.msg_id, "duplicate": duplicate})

    def _attached(self, op: Op) -> list[str]:
        if "attachments" not in op:
            return []
        listed = op.get("attachments")
        refusal = RefusalError(422, "attachment")
        if not isinstance(listed, list) or not 1 <= len(listed) <= MAX_ATTACHMENTS:
            raise refusal
        shas = vc.strings(listed)
        origin = vc.dig(op.get("forwardedFrom"), "seatId")
        realms = {vc.CAPTAIN_REALM, *(vc.fleet_realm(ledger_id) for ledger_id in self._bindings)}
        if isinstance(origin, str):
            realms.add(vc.realm_of(origin))
        held = {sha for realm, sha in self._grants if realm in realms}
        if len(shas) != len(listed) or any(sha not in self._blobs or sha not in held for sha in shas):
            raise refusal
        return shas

    def _source(self, seat_id: JSON, msg_id: JSON) -> tuple[Seat, Message] | None:
        seat = self._seats.get(seat_id) if isinstance(seat_id, str) else None
        message = None if seat is None or not isinstance(msg_id, str) else self._find(seat, msg_id)
        return None if seat is None or message is None else (seat, message)

    def _stamp(self, seat: Seat, message: Message) -> dict[str, JSON]:
        return vc.forward_stamp(seat.seat_id, self._message_json(message))

    def _chat_send(self, op: Op) -> Reply:
        seat = self._seat(op)
        self._captain(op)
        self._exact(op)
        client_id = need_match(op, "client_id", CLIENT_ID)
        text = need_text(op, "text", vc.CHAT_LIMIT)
        shas = self._attached(op)
        if not text and not shas:
            raise bad("text")
        quote = self._quote(seat, op, exact=True)
        stamp: dict[str, JSON] | None = None
        if "forwardedFrom" in op:
            claimed = vc.as_dict(op.get("forwardedFrom"))
            source = self._source(claimed.get("seatId"), claimed.get("messageId"))
            if source is None or self._stamp(*source) != claimed or source[1].text != text:
                raise RefusalError(422, "forward")
            stamp = claimed
        self._take_send()
        digest = vc.digest_of({"text": text, "attachments": vc.jlist(shas), "quote": quote})
        draft = Message("", vc.CAPTAIN, text, client_id, self._clock, digest)
        draft.attachments, draft.quote, draft.forwarded_from = shas, quote, stamp
        message, duplicate = self._store(seat, draft)
        self._grants.update((seat.realm, sha) for sha in shas)
        self._deliver_backlog(seat)
        return self._sent(message, duplicate)

    def _chat_forward(self, op: Op) -> Reply:
        seat = self._seat(op, "to_seat")
        self._captain(op)
        self._exact(op)
        client_id = need_match(op, "client_id", CLIENT_ID)
        from_seat = need_match(op, "from_seat", SEAT_ID)
        msg_id = need_match(op, "msg_id", MESSAGE_ID)
        source = self._source(from_seat, msg_id)
        if source is None:
            raise RefusalError(422, "forward")
        self._take_send()
        digest = vc.digest_of({"from_seat": from_seat, "msg_id": msg_id})
        draft = Message("", vc.CAPTAIN, source[1].text, client_id, self._clock, digest)
        draft.attachments = list(source[1].attachments)
        draft.forwarded_from = self._stamp(*source)
        message, duplicate = self._store(seat, draft)
        self._grants.update((seat.realm, sha) for sha in message.attachments)
        self._deliver_backlog(seat)
        return self._sent(message, duplicate)

    def _take_send(self) -> None:
        if self._mode != "hosted":
            return
        self._sends = [at for at in self._sends if at > self._clock - vc.SEND_WINDOW]
        if len(self._sends) >= vc.SEND_LIMIT:
            raise RefusalError(429, "rate")
        self._sends.append(self._clock)

    def _find(self, seat: Seat, msg_id: str) -> Message | None:
        return next((message for message in seat.messages if message.msg_id == msg_id), None)

    def _auto_answers(self, seat: Seat) -> list[str]:
        open_ids = [m.msg_id for m in seat.messages if m.msg_id in seat.offered and not m.answered]
        return open_ids if len(open_ids) == 1 else []

    def _seat_reply(self, op: Op) -> Reply:
        seat = self._seat(op)
        if vc.actor_of(op) != seat.seat_id:
            raise RefusalError(403, "forbidden")
        client_id = need_match(op, "client_id", CLIENT_ID)
        text = need_text(op, "text", vc.CHAT_LIMIT)
        attachments = vc.strings(op.get("attachments")) if isinstance(op.get("attachments"), list) else None
        if attachments is None and "attachments" in op:
            raise bad("attachments")
        shas = attachments or []
        if not text and not shas:
            raise bad("text")
        named = op.get("answers")
        answers = self._auto_answers(seat) if named is None else id_list(op, "answers")
        targets = [self._find(seat, msg_id) for msg_id in answers]
        if any(target is None or target.sender != vc.CAPTAIN for target in targets):
            raise RefusalError(400, "bad_request")
        if any((seat.realm, sha) not in self._grants for sha in shas):
            raise RefusalError(422, "attachment")
        quote = self._quote(seat, op, exact=False)
        headers = op.get("headers")
        forged = vc.FORGED_SENDER.search(text) is not None or bool(headers)
        digest = vc.digest_of({"text": text, "answers": named, "attachments": vc.jlist(shas), "quote": quote})
        draft = Message("", seat.seat_id, text, client_id, self._clock, digest)
        draft.attachments, draft.answers, draft.quote, draft.forged_sender = shas, answers, quote, forged
        message, duplicate = self._store(seat, draft)
        for target in targets:
            if target is not None:
                self._answer(seat, target)
        return Reply(
            200,
            "sent",
            {
                "msg_id": message.msg_id,
                "duplicate": duplicate,
                "answers": vc.jlist(message.answers),
                "forged_sender": message.forged_sender,
                "sender": message.sender,
            },
        )

    def _quote(self, seat: Seat, op: Op, exact: bool) -> dict[str, JSON] | None:
        if "quote" not in op or (op.get("quote") is None and not exact):
            return None
        refusal = RefusalError(422, "quote")
        asked = op.get("quote")
        if not isinstance(asked, dict):
            raise refusal
        if exact and set(asked) == {"card_id", "version"}:
            card_id, version = asked.get("card_id"), asked.get("version")
            known = isinstance(card_id, str) and CARD_ID.fullmatch(card_id) is not None
            if not known or not vc.is_int(version) or vc.as_int(version) < 1:
                raise refusal
            return {"card_id": card_id, "version": version}
        msg_id = asked.get("msg_id")
        quoted = self._find(seat, msg_id) if isinstance(msg_id, str) else None
        if quoted is None or (exact and set(asked) != {"msg_id", "text"}):
            raise refusal
        text = asked.get("text") if exact else quoted.text
        if (
            not isinstance(text, str)
            or not text.strip()
            or text not in quoted.text
            or len(text) > max(QUOTE_LIMIT, 0 if exact else len(text))
        ):
            raise refusal
        return {"msg_id": quoted.msg_id, "sender": quoted.sender, "text": text, "at": iso(quoted.sent_at)}

    def _answer(self, seat: Seat, message: Message) -> None:
        message.answered = True
        if message.delivered_at is None:
            message.delivered_at = self._clock
        if message.read_at is None:
            message.read_at = self._clock
        if message.msg_id in seat.spool:
            seat.spool.remove(message.msg_id)

    def _waiter_arm(self, op: Op) -> Reply:
        seat = self._seat(op)
        pid = need_int(op, "pid", 1, 4194304)
        if seat.lock_symlink:
            raise RefusalError(409, "lock_unsafe")
        if seat.holder is not None:
            return Reply(200, "already_armed", {"holder": seat.holder})
        seat.holder, seat.down_since = pid, None
        self._deliver_backlog(seat)
        return Reply(200, "armed", {"holder": pid})

    def _waiter_kill(self, op: Op) -> Reply:
        seat = self._seat(op)
        if seat.holder is not None:
            seat.holder, seat.down_since = None, self._clock
        return Reply(200, "killed")

    def _watchdog_tick(self, op: Op) -> Reply:
        fleet = need_id(op, "fleet")
        commanders = [ledger.commander_seat for ledger in self._ledgers.values() if ledger.fleet == fleet]
        seat = self._seats.get(commanders[0]) if commanders else None
        if seat is None:
            raise not_found()
        seat.watched_down = seat.down_since if seat.holder is None else None
        return Reply(200, "ticked", {"commander_waiter": "up" if seat.watched_down is None else "down"})

    def _unoffered(self, seat: Seat) -> list[Message]:
        return [m for m in seat.messages if m.msg_id in seat.spool and m.msg_id not in seat.offered]

    def _waiter_wake(self, op: Op) -> Reply:
        seat = self._seat(op)
        if seat.holder is None:
            raise RefusalError(409, "not_armed")
        fresh = self._unoffered(seat)
        urgent = len(fresh) + sum(1 for flag in seat.notices.values() if flag)
        line = f"qd: {len(fresh) + len(seat.notices)} new ({urgent} urgent)"
        return Reply(200, "wake", {"line": line})

    def _runtime_turn(self, op: Op) -> Reply:
        seat = self._seat(op)
        outcome = op.get("outcome", "normal")
        if outcome not in TURN_OUTCOMES:
            raise bad("outcome")
        submit = flag_of(op, "submit")
        if "draft" in op:
            seat.draft = need_text(op, "draft", vc.CHAT_LIMIT)
        if seat.draft is not None and not submit:
            held: dict[str, JSON] = {"draft": seat.draft, "offered": [], "read": [], "pty_writes": seat.pty_writes}
            return Reply(200, "held", held)
        submitted, seat.draft = seat.draft, None
        fresh = self._unoffered(seat)
        offered = [message.msg_id for message in fresh]
        done = sorted(seat.notices) if outcome == "normal" else []
        if outcome == "normal":
            seat.offered.update(offered)
            seat.notices.clear()
            for message in fresh:
                message.read_at = self._clock if message.read_at is None else message.read_at
        else:
            seat.gen += 1
            seat.offered.clear()
        return Reply(
            200,
            "turn",
            {
                "offered": vc.jlist(offered),
                "read": vc.jlist(offered if outcome == "normal" else []),
                "done": vc.jlist(done),
                "submitted": submitted,
                "pty_writes": seat.pty_writes,
                "gen": seat.gen,
            },
        )

    def _dropped(self, op: Op) -> dict[str, JSON]:
        name = op.get("name")
        if not isinstance(name, str) or SPOOL_NAME.fullmatch(name) is None:
            raise RefusalError(422, "rejected_name")
        if "symlink_to" in op:
            raise RefusalError(422, "rejected_symlink")
        inline = op.get("content")
        if isinstance(inline, dict):
            return inline
        data = vc.content_bytes(op)
        if data is None:
            raise RefusalError(422, "rejected_malformed")
        if len(data) > vc.SPOOL_LIMIT:
            raise RefusalError(422, "rejected_oversized")
        parsed = vc.parse_object(data)
        if parsed is None:
            raise RefusalError(422, "rejected_malformed")
        return parsed

    def _seat_spool_drop(self, op: Op) -> Reply:
        seat = self._seat(op)
        envelope = self._dropped(op)
        notice_id = envelope.get("id")
        if (envelope.get("format"), envelope.get("kind")) != ("seat-notice/1", "fleet_notice"):
            raise RefusalError(422, "rejected_malformed")
        if not isinstance(notice_id, str) or not vc.is_safe_id(notice_id) or not whole_notice(envelope):
            raise RefusalError(422, "rejected_malformed")
        seat.notices.setdefault(notice_id, envelope.get("urgent") is True)
        return Reply(200, "published", {"id": notice_id})

    def _fs_symlink(self, op: Op) -> Reply:
        seat = self._seat(op)
        if op.get("target") != "waiter.lock":
            raise bad("target")
        seat.lock_symlink = True
        return Reply(200, "planted")

    def _spool_drop(self, op: Op) -> Reply:
        self._ledger(op)
        request = self._dropped(op)
        verb = request.get("op")
        if not isinstance(verb, str) or verb not in vc.SPOOL_ALLOWLIST:
            raise RefusalError(422, "rejected_not_spoolable")
        return Reply(200, "drained")

    def _sign(self, header: Mapping[str, JSON]) -> str:
        message = vc.canonical_json(dict(header)).encode("utf-8", "surrogatepass")
        return hmac.new(self._key, message, hashlib.sha256).hexdigest()

    def _envelope(
        self, kind: str, ledger: Ledger, request_key: str, payload: dict[str, JSON], expires: int | None
    ) -> dict[str, JSON]:
        header: dict[str, JSON] = {
            "key_id": KEY_ID,
            "command_kind": kind,
            "machine_uid": ledger.machine_uid,
            "ledger_id": ledger.ledger_id,
            "epoch": ledger.epoch,
            "request_key": request_key,
            "expires_at_unix": expires,
            "payload_sha256": vc.digest_of(payload),
        }
        return {"header": header, "payload": payload, "signature_hex": self._sign(header)}

    def _with_receipt(self, ledger: Ledger, request_key: str, payload: JSON, decide: Callable[[], Reply]) -> Reply:
        payload_sha = vc.digest_of(payload)
        known = ledger.receipts.get(request_key)
        if known is None:
            reply = decide()
            ledger.receipts[request_key] = Receipt(payload_sha, reply)
            return reply
        if known.payload_sha is None or known.payload_sha == payload_sha:
            return known.reply
        return terminal("key_conflict")

    def _resolve(self, ledger: Ledger, actor: str, fields: Mapping[str, JSON], expires: int | None) -> Reply:
        request_key = need_id(fields, "request_key")
        ask_id = need_id(fields, "ask_id")
        option_key = need_id(fields, "option_key")
        raw_card_id = need_id(fields, "raw_card_id")
        seen = (raw_card_id, fields.get("rev"), fields.get("offer_hash"), fields.get("hold_token"))
        payload: dict[str, JSON] = {
            "ask_id": ask_id,
            "raw_card_id": raw_card_id,
            "rev": fields.get("rev"),
            "offer_hash": fields.get("offer_hash"),
            "option_key": option_key,
            "note_sha256": fields.get("note_sha256"),
        }

        def decide() -> Reply:
            if expires is not None and expires <= self._clock:
                return terminal("expired")
            ask = ledger.asks.get(ask_id)
            if ask is None:
                return terminal("rejected", {"reason": "unknown_ask"})
            if ask.resolved is not None:
                return terminal("already_resolved", dict(ask.resolved))
            live = (ask.raw_card_id, ask.rev, vc.offer_hash(self._card_body(ledger, ask)), self._token(ledger, ask))
            if seen != live:
                return terminal("hold_superseded", {"current_rev": ask.rev})
            if option_key not in [vc.as_dict(choice).get("key") for choice in ask.options]:
                return terminal("rejected", {"reason": "unknown_option"})
            ask.resolved = {"by": actor, "option": option_key, "at": iso(self._clock)}
            self._decisions.append(
                {
                    "ledgerId": ledger.ledger_id,
                    "askId": ask_id,
                    "door": ask.door,
                    "by": actor,
                    "requestKey": request_key,
                }
            )
            self._publish(ledger)
            return terminal("applied")

        return self._with_receipt(ledger, request_key, payload, decide)

    def _rank(self, ledger: Ledger, fields: Mapping[str, JSON], expires: int | None) -> Reply:
        request_key = need_id(fields, "request_key")
        ask_id = need_id(fields, "ask_id")
        rank = need_int(fields, "captain_rank", RANK_LOW, RANK_HIGH)

        def decide() -> Reply:
            if expires is not None and expires <= self._clock:
                return terminal("expired")
            ask = ledger.asks.get(ask_id)
            if ask is None or ask.resolved is not None:
                return terminal("rejected", {"reason": "unknown_ask"})
            ask.captain_rank = rank
            self._publish(ledger)
            return terminal("applied")

        return self._with_receipt(ledger, request_key, {"ask_id": ask_id, "captain_rank": rank}, decide)

    def _fence(self, ledger: Ledger, target: str) -> Reply:
        known = ledger.receipts.get(target)
        if known is None:
            ledger.receipts[target] = Receipt(None, terminal("voided"))
            return terminal("voided")
        return known.reply

    def _checked(self, ledger: Ledger, verb: str, envelope: Mapping[str, JSON]) -> None:
        header = vc.as_dict(envelope.get("header"))
        signature = envelope.get("signature_hex")
        if not isinstance(signature, str):
            if "accept_unsigned_card_resolve" in self._bugs:
                return
            raise RefusalError(403, "signature_required")
        if header.get("command_kind") != verb:
            raise RefusalError(403, "command_kind_mismatch")
        if header.get("payload_sha256") != vc.digest_of(vc.as_dict(envelope.get("payload"))):
            raise RefusalError(403, "payload_hash_mismatch")
        if header.get("key_id") != KEY_ID:
            raise RefusalError(403, "unknown_key_id")
        if not hmac.compare_digest(signature.encode("utf-8", "surrogatepass"), self._sign(header).encode()):
            raise RefusalError(403, "bad_signature")
        if header.get("machine_uid") != ledger.machine_uid:
            raise RefusalError(403, "machine_mismatch")

    def _uplink(self, ledger: Ledger, verb: str, envelope: Mapping[str, JSON], request: Mapping[str, JSON]) -> Reply:
        self._checked(ledger, verb, envelope)
        header = vc.as_dict(envelope.get("header"))
        payload = vc.as_dict(envelope.get("payload"))
        if header.get("payload_sha256") != vc.digest_of(payload):
            raise RefusalError(403, "payload_hash_mismatch")
        bound = (header.get("command_kind"), header.get("ledger_id"), header.get("machine_uid"), header.get("epoch"))
        if bound != (verb, ledger.ledger_id, ledger.machine_uid, ledger.epoch):
            raise RefusalError(403, "ledger_mismatch")
        request_key = header.get("request_key")
        if verb in ("card_resolve_fence", "rank_edit_fence"):
            return self._fence(ledger, need_id(payload, "target_request_key"))
        deadline = header.get("expires_at_unix")
        expires = deadline if isinstance(deadline, int) and not isinstance(deadline, bool) else -1
        if verb == "rank_edit":
            reply = self._rank(ledger, {**payload, "request_key": request_key}, expires)
        elif verb == "card_resolve":
            fields = {**payload, "request_key": request_key, "hold_token": request.get("local_hold_token")}
            reply = self._resolve(ledger, "uplink", fields, expires)
        else:
            raise RefusalError(403, "actor_refused")
        pending = self._pending.get(vc.as_str(request_key))
        if pending is not None and pending.outcome is None and dict(envelope) == pending.envelope:
            pending.outcome = reply
        return reply

    def _sock_call(self, op: Op) -> Reply:
        ledger = self._ledger(op)
        verb = op.get("verb")
        actor = vc.actor_of(op)
        request = need_dict(op, "request")
        if verb == "ask_note":
            need_id(request, "ask_id")
            need_text(request, "text", vc.CHAT_LIMIT)
            return Reply(200, "noted")
        if not vc.is_privileged(verb):
            raise RefusalError(400, "unknown_verb")
        if actor not in vc.SOCK_ACTORS:
            raise RefusalError(403, "worker_cannot_resolve" if actor == "worker" else "actor_refused")
        if actor == "uplink":
            return self._uplink(ledger, verb, vc.as_dict(op.get("envelope")), request)
        if verb in ("card_resolve_fence", "rank_edit_fence"):
            return self._fence(ledger, need_id(request, "target_request_key"))
        if verb == "rank_edit":
            return self._rank(ledger, request, None)
        ask = ledger.asks.get(need_id(request, "ask_id"))
        if verb in ("ask_redispatch", "ask_unblock_stranded", "fetch_proof"):
            return Reply(200, "ok") if ask is not None else terminal("rejected", {"reason": "unknown_ask"})
        if ask is not None and ask.door == "one_way" and actor not in vc.DETERMINISTIC_CHANNELS:
            raise RefusalError(403, "deterministic_channel_required")
        if verb == "card_resolve":
            fields: dict[str, JSON] = {
                **request,
                "rev": request.get("expected_rev"),
                "offer_hash": request.get("expected_offer_hash"),
                "hold_token": request.get("local_hold_token"),
            }
            return self._resolve(ledger, actor, fields, None)
        decision, shown = request.get("decision"), request.get("hold_token")
        for name, value in (("decision", decision), ("hold_token", shown)):
            if not isinstance(value, str) or not value.strip():
                raise RefusalError(400, "invalid_" + name)
        if ask is None:
            raise RefusalError(403, "unknown_ask")
        words = (*vc.CANCEL_DECISIONS, *(vc.APPROVE_DECISIONS if ask.door == "one_way" else vc.RESUME_DECISIONS))
        if ask.resolved is not None or shown != self._token(ledger, ask) or decision not in words:
            raise RefusalError(403, "hold_resolve_rejected")
        ask.resolved = {"by": actor, "decision": decision, "at": iso(self._clock)}
        self._decisions.append(
            {"ledgerId": ledger.ledger_id, "askId": ask.ask_id, "door": ask.door, "by": actor, "requestKey": ""}
        )
        self._publish(ledger)
        return Reply(200, "ok", {"ask_id": ask.ask_id})

    def _live_token(self, ledger: Ledger, payload: Mapping[str, JSON]) -> str | None:
        ask = ledger.asks.get(vc.as_str(payload.get("ask_id")))
        if ask is None or ask.resolved is not None:
            return None
        live = (ask.raw_card_id, ask.rev, vc.offer_hash(self._card_body(ledger, ask)))
        shown = (payload.get("raw_card_id"), payload.get("rev"), payload.get("offer_hash"))
        return self._token(ledger, ask) if shown == live else None

    def _replayed(self, held: Pending, kind: str, ledger_id: str, payload: dict[str, JSON]) -> Reply:
        if (held.kind, held.ledger_id, held.payload_sha) != (kind, ledger_id, vc.digest_of(payload)):
            raise RefusalError(409, "key_conflict")
        return Reply(202, "unknown", {"answerState": "unknown"}) if held.outcome is None else answered(held.outcome)

    def _dispatch(self, kind: str, ledger: Ledger, payload: dict[str, JSON], request_key: str) -> Reply:
        fence_payload: dict[str, JSON] = {"target_request_key": request_key, "void_if_absent": True}
        pending = Pending(
            ledger.ledger_id,
            kind,
            vc.digest_of(payload),
            payload.get("ask_id"),
            self._envelope(kind, ledger, request_key, payload, self._clock + vc.COMMAND_TTL),
            self._envelope(f"{kind}_fence", ledger, f"{request_key}.fence", fence_payload, None),
        )
        self._pending[request_key] = pending
        if self._machines[ledger.machine_uid].link != "connected":
            return Reply(202, "unknown", {"answerState": "unknown"})
        token = self._live_token(ledger, payload)
        return answered(self._uplink(ledger, kind, pending.envelope, {"local_hold_token": token}))

    def _writable(self, ledger_id: str) -> Ledger:
        if ledger_id not in self._bindings or ledger_id not in self._ledgers:
            raise not_found()
        state = self._ledger_state(ledger_id)
        if state != "current":
            raise RefusalError(409, "ledger_not_current", {"ledgerState": state})
        return self._ledgers[ledger_id]

    def _web_answer(self, op: Op) -> Reply:
        card_id = op.get("card_id")
        matched = CARD_ID.fullmatch(card_id) if isinstance(card_id, str) else None
        if matched is None or not isinstance(card_id, str):
            raise not_found()
        self._captain(op)
        self._exact(op)
        request_key = need_match(op, "request_key", REQUEST_KEY)
        rev = need_int(op, "rev", -(2**63), 2**63)
        offer = need_match(op, "offer_hash", vc.SHA_PATTERN)
        option_key = op.get("option_key")
        note = "" if op.get("note") is None else op.get("note")
        if not isinstance(option_key, str) or not option_key or not isinstance(note, str) or len(note) > NOTE_LIMIT:
            raise bad("option_key")
        payload: dict[str, JSON] = {
            "ask_id": None,
            "raw_card_id": matched.group(3),
            "rev": rev,
            "offer_hash": offer,
            "option_key": option_key,
            "note_sha256": vc.text_sha256(note),
        }
        held = self._pending.get(request_key)
        if held is not None:
            return self._replayed(held, "card_resolve", matched.group(1), {**payload, "ask_id": held.ask_id})
        ledger = self._writable(matched.group(1))
        card = self._card(card_id)
        payload["ask_id"] = card.ask.get("id")
        shown = vc.as_dict(card.ask.get("card"))
        if (rev, offer) != (shown.get("rev"), shown.get("offer_hash")):
            raise RefusalError(409, "hold_superseded", {"current_rev": shown.get("rev")})
        if option_key not in [vc.as_dict(choice).get("key") for choice in vc.as_list(shown.get("options"))]:
            raise bad("option_key")
        return self._dispatch("card_resolve", ledger, payload, request_key)

    def _web_rank(self, op: Op) -> Reply:
        ask_key = op.get("ask_key")
        matched = ASK_KEY.fullmatch(ask_key) if isinstance(ask_key, str) else None
        if matched is None or not isinstance(ask_key, str):
            raise not_found()
        self._captain(op)
        self._exact(op)
        request_key = need_match(op, "request_key", REQUEST_KEY)
        rank = need_int(op, "captain_rank", RANK_LOW, RANK_HIGH)
        payload: dict[str, JSON] = {"ask_id": matched.group(3), "captain_rank": rank}
        held = self._pending.get(request_key)
        if held is not None:
            return self._replayed(held, "rank_edit", matched.group(1), payload)
        ledger = self._writable(matched.group(1))
        self._ask(ask_key)
        return self._dispatch("rank_edit", ledger, payload, request_key)

    def _web_fetch_proof(self, op: Op) -> Reply:
        ask_key = op.get("ask_key")
        matched = ASK_KEY.fullmatch(ask_key) if isinstance(ask_key, str) else None
        if matched is None or not isinstance(ask_key, str):
            raise not_found()
        self._captain(op)
        self._exact(op)
        need_match(op, "request_key", REQUEST_KEY)
        sha = need_match(op, "proof_sha256", vc.SHA_PATTERN)
        self._writable(matched.group(1))
        listed = vc.as_list(vc.dig(self._ask(ask_key).ask, "card", "proof"))
        if sha not in [vc.as_dict(proof).get("sha256") for proof in listed]:
            raise RefusalError(422, "proof_mismatch")
        return terminal("applied")

    def _uplink_capture(self, op: Op) -> Reply:
        pending = self._pending.get(need_id(op, "request_key"))
        if pending is None:
            raise RefusalError(404, "no_command")
        if vc.machine_of(vc.actor_of(op)) != self._ledgers[pending.ledger_id].machine_uid:
            raise RefusalError(403, "forbidden")
        return Reply(200, "command", {"envelope": vc.clone(pending.envelope), "fence": vc.clone(pending.fence)})

    def _bot(self, op: Op) -> tuple[Seat | None, Machine | None]:
        actor = vc.actor_of(op)
        seat = self._seats.get(actor)
        machine = self._machines.get(vc.machine_of(actor) or "")
        if seat is None and machine is None:
            raise RefusalError(401, "credential")
        return seat, machine

    def _pushed(self, binding: Binding | None, ledger_id: str, outcome: str, reason: str = "") -> Reply:
        refused = outcome in ("mismatch", "claimed_twice")
        if binding is not None and refused and binding.flag != "claimed_twice":
            binding.flag, binding.reason = outcome, reason
        state = outcome if binding is None else self._ledger_state(ledger_id)
        body: dict[str, JSON] = {
            "outcome": outcome,
            "reason": reason,
            "ledgerId": ledger_id,
            "ledgerState": state,
            "highestSeen": {
                "epoch": 0 if binding is None else binding.epoch,
                "seq": 0 if binding is None else binding.seq,
            },
            "fences": [],
        }
        return Reply(409 if refused else 200, outcome, body)

    def _snapshot_problem(self, document: Mapping[str, JSON]) -> bool:
        commander = vc.as_dict(document.get("commander"))
        asks = document.get("asks")
        return (
            set(document) != SNAPSHOT_KEYS
            or not isinstance(document.get("ledger_id"), str)
            or LEDGER_ID.fullmatch(vc.as_str(document.get("ledger_id"))) is None
            or not vc.is_int(document.get("epoch"))
            or not vc.is_int(document.get("seq"))
            or vc.as_int(document.get("epoch")) < 0
            or vc.as_int(document.get("seq")) < 0
            or not isinstance(document.get("fleet"), str)
            or document.get("lifecycle") not in LIFECYCLES
            or not isinstance(commander.get("seat_id"), str)
            or commander.get("home") not in ("local", "hosted")
            or not isinstance(document.get("health"), dict)
            or not isinstance(document.get("closed_recent"), list)
            or not isinstance(asks, list)
            or not all(isinstance(ask, dict) and isinstance(ask.get("id"), str) for ask in asks)
            or document.get("digest") != vc.fleet_digest(document)
        )

    def _snapshot_push(self, op: Op) -> Reply:
        seat, machine = self._bot(op)
        if machine is None or seat is not None:
            raise RefusalError(403, "forbidden")
        self._exact(op)
        session = need_match(op, "session_nonce", NONCE)
        document = need_dict(op, "snapshot")
        ledger_id = vc.as_str(document.get("ledger_id"))
        binding = self._bindings.get(ledger_id)
        if document.get("format") != "fleet/1":
            foreign = binding is not None and binding.machine_uid != machine.uid
            return self._pushed(binding, ledger_id, "claimed_twice" if foreign else "mismatch", "unsupported_format")
        if self._snapshot_problem(document):
            raise bad("snapshot")
        epoch, seq = vc.as_int(document.get("epoch")), vc.as_int(document.get("seq"))
        digest = vc.as_str(document.get("digest"))
        if binding is None:
            commander = vc.as_dict(document.get("commander"))
            self._ledgers[ledger_id] = Ledger(
                ledger_id,
                vc.as_str(document.get("fleet")),
                machine.uid,
                vc.as_str(commander.get("seat_id")),
                vc.as_str(commander.get("home")),
                epoch,
                seq,
                vc.as_str(document.get("lifecycle")),
            )
            self._bindings[ledger_id] = Binding(machine.uid, epoch, seq, digest, session, document)
            return self._pushed(self._bindings[ledger_id], ledger_id, "bind")
        if binding.machine_uid != machine.uid:
            return self._pushed(binding, ledger_id, "claimed_twice", "second_machine")
        if binding.flag == "claimed_twice":
            return self._pushed(binding, ledger_id, "claimed_twice", "awaiting_fence")
        if binding.flag == "mismatch" and binding.reason != "unsupported_format":
            return self._pushed(binding, ledger_id, "mismatch", binding.reason)
        mark, high = (epoch, seq), (binding.epoch, binding.seq)
        if mark < high:
            if session != binding.session_nonce:
                return self._pushed(binding, ledger_id, "mismatch", "history_rewound")
            return self._pushed(binding, ledger_id, "late")
        if mark == high and digest != binding.digest:
            return self._pushed(binding, ledger_id, "mismatch", "digest_diverged")
        binding.session_nonce, binding.flag, binding.reason = session, None, ""
        if mark == high:
            return self._pushed(binding, ledger_id, "refresh")
        ledger = self._ledgers[ledger_id]
        ledger.epoch, ledger.seq = epoch, seq
        ledger.lifecycle = vc.as_str(document.get("lifecycle"), "down")
        binding.epoch, binding.seq, binding.digest, binding.installed = epoch, seq, digest, document
        return self._pushed(binding, ledger_id, "advance")

    def _card_rotate(self, op: Op) -> Reply:
        ledger = self._ledger(op)
        ask = ledger.asks.get(need_id(op, "ask_id"))
        if ask is None or ask.resolved is not None:
            raise RefusalError(404, "unknown_ask")
        changed = op.get("what_changed")
        if not isinstance(changed, list) or not all(isinstance(line, str) for line in changed):
            raise bad("what_changed")
        ask.rev += 1
        ask.what_changed = [*ask.what_changed, *vc.strings(changed)]
        self._publish(ledger)
        return Reply(200, "rotated", {"rev": ask.rev})

    def _keep(self, op: Op, realm: str, clean: bool) -> Reply:
        size = vc.content_size(op)
        if size is None:
            raise bad("content")
        if size > vc.MEDIA_LIMIT:
            raise RefusalError(413, "too_large")
        data = vc.content_bytes(op) or b""
        mime = vc.sniff_mime(data)
        if clean and mime == "image/png" and not png_well_formed(data):
            raise bad("content")
        sha = vc.sha256_hex(data)
        blob = self._blobs.setdefault(sha, Blob(mime, data))
        self._grants.add((realm, sha))
        return Reply(200, "stored", {"sha256": sha, "mime": blob.mime, "bytes": len(data), "realm": realm})

    def _media_put(self, op: Op) -> Reply:
        seat, machine = self._bot(op)
        if seat is not None:
            if "ledger" in op:
                raise bad("ledger")
            return self._keep(op, seat.realm, True)
        ledger_id = op.get("ledger")
        if not isinstance(ledger_id, str):
            raise bad("ledger")
        binding = self._bindings.get(ledger_id)
        if machine is None or binding is None or binding.machine_uid != machine.uid:
            raise RefusalError(403, "forbidden")
        return self._keep(op, vc.fleet_realm(ledger_id), False)

    def _captain_upload(self, op: Op) -> Reply:
        self._captain(op)
        if vc.content_size(op) == 0:
            raise bad("content")
        kept = self._keep(op, vc.CAPTAIN_REALM, True)
        return Reply(200, "stored", {name: value for name, value in kept.body.items() if name != "realm"})

    def _media_headers(self, blob: Blob, size: int) -> dict[str, str]:
        broken = blob.mime == vc.HTML_MIME and "html_proof_scripts" in self._bugs
        return {
            "content-type": blob.mime,
            "content-length": str(size),
            "x-content-type-options": "nosniff",
            "accept-ranges": "bytes",
            "cache-control": "private, no-store",
            "referrer-policy": "no-referrer",
            "content-security-policy": vc.PROOF_CSP.replace("script-src 'none'; ", "") if broken else vc.PROOF_CSP,
        }

    def _media_get(self, op: Op) -> Reply:
        sha = op.get("sha256")
        if not isinstance(sha, str) or vc.SHA_PATTERN.fullmatch(sha) is None:
            raise not_found()
        self._captain(op)
        blob = self._blobs.get(sha)
        if blob is None:
            raise not_found()
        try:
            span = parse_range(vc.range_header(op.get("range")), len(blob.data))
        except RefusalError as refusal:
            headers = {"content-range": f"bytes */{len(blob.data)}"}
            return Reply(refusal.reply.status, refusal.reply.code, {}, headers)
        data = blob.data if span is None else blob.data[span[0] : span[1] + 1]
        headers = self._media_headers(blob, len(data))
        if span is not None:
            headers["content-range"] = f"bytes {span[0]}-{span[1]}/{len(blob.data)}"
        body: dict[str, JSON] = {
            "sha256": vc.sha256_hex(data),
            "bytes": len(data),
            "content_hex": data.hex() if len(data) <= vc.INLINE_LIMIT else None,
        }
        return Reply(200 if span is None else 206, "ok" if span is None else "partial", body, headers)

    def _media_probe(self, op: Op) -> Reply:
        actor = vc.actor_of(op)
        seat = self._seats.get(actor)
        uid = vc.machine_of(actor)
        if seat is None and uid not in self._machines:
            return Reply(401, vc.status_code(401))
        owned = [
            vc.fleet_realm(ledger_id) for ledger_id, binding in self._bindings.items() if binding.machine_uid == uid
        ]
        realms = owned if seat is None else [seat.realm]
        sha = op.get("sha256")
        blob = self._blobs.get(sha) if isinstance(sha, str) else None
        if blob is None or not any((realm, sha) in self._grants for realm in realms):
            return Reply(404, vc.status_code(404))
        headers = {
            "content-type": blob.mime,
            "content-length": str(len(blob.data)),
            "x-content-type-options": "nosniff",
        }
        return Reply(200, "held", {}, headers)

    def _settings(self) -> Reply:
        return Reply(200, "settings", {"theme": self._theme, "updatedAt": self._theme_at})

    def _settings_get(self, op: Op) -> Reply:
        self._captain(op)
        return self._settings()

    def _settings_put(self, op: Op) -> Reply:
        self._captain(op)
        self._exact(op)
        theme = op.get("theme")
        if not isinstance(theme, str) or theme not in vc.THEMES:
            raise bad("theme")
        self._theme, self._theme_at = theme, self._clock
        return self._settings()

    def _clock_advance(self, op: Op) -> Reply:
        self._clock += need_int(op, "seconds", 0, 172800)
        return Reply(200, "clock", {"now": self._clock})

    def _machine_link(self, op: Op) -> Reply:
        machine = self._machines.get(need_id(op, "machine_uid"))
        state = op.get("state")
        if machine is None or not isinstance(state, str) or state not in LINK_STATES:
            raise bad("state")
        if machine.link == state:
            return Reply(200, "linked", {"state": state})
        machine.link, machine.since = state, self._clock
        if state == "connected":
            machine.session = derive(self._seed, "session", machine.uid, str(self._clock))[:16]
            self._reconnect(machine)
        return Reply(200, "linked", {"state": state})

    def _reconnect(self, machine: Machine) -> None:
        for ledger in self._ledgers.values():
            if ledger.machine_uid != machine.uid:
                continue
            binding = self._bindings[ledger.ledger_id]
            if binding.flag is None:
                binding.session_nonce = machine.session
            self._install(ledger)
            for pending in self._pending.values():
                if pending.ledger_id == ledger.ledger_id and pending.outcome is None:
                    verb = vc.as_str(vc.dig(pending.fence, "header", "command_kind"))
                    pending.outcome = self._uplink(ledger, verb, pending.fence, {})

    def _ui(self, op: Op) -> Reply:
        action = op.get("action")
        handler = self._ui_actions.get(action) if isinstance(action, str) else None
        if handler is None:
            raise RefusalError(400, "unknown_action")
        device = self._devices.setdefault(need_id(op, "device"), Device())
        viewport = op.get("viewport")
        if viewport is not None:
            edges = vc.as_list(viewport)
            if len(edges) != 2 or not all(vc.is_int(edge) and vc.as_int(edge) > 0 for edge in edges):
                raise bad("viewport")
            device.width = vc.as_int(edges[0])
        return handler(device, op)

    def _is_armed(self, device: Device, card_id: str) -> bool:
        armed, rendered = device.armed.get(card_id), device.rendered.get(card_id)
        return armed is not None and rendered is not None and armed[0] == rendered.rev and self._clock - armed[1] <= 5

    def _docket(self, device: Device, card_id: str) -> dict[str, JSON]:
        card = self._card(card_id)
        body = vc.as_dict(card.ask.get("card"))
        rev = vc.as_int(body.get("rev"))
        bullets = vc.strings(body.get("what_changed"))
        before = device.rendered.get(card_id)
        if before is not None and before.rev != rev:
            device.chosen.pop(card_id, None)
            device.armed.pop(card_id, None)
        viewed = device.seen.get(card_id)
        bar = 2 if viewed is None or rev > viewed else 0
        device.rendered[card_id] = Rendered(rev, vc.as_str(body.get("offer_hash")), bullets)
        state = self._ledger_state(card.ledger_id)
        writable = state == "current"
        machine = self._machines[self._bindings[card.ledger_id].machine_uid]
        ledger = self._ledgers[card.ledger_id]
        chosen = device.chosen.get(card_id)
        armed = self._is_armed(device, card_id)
        banner: str | None = None
        if not writable:
            words = LEDGER_WORDS.get(state, "is not current")
            checked = clock_label(self._clock)
            banner = (
                f"HOLDS DISABLED \u00b7 {machine.uid}/{ledger.fleet} {words}. Checked at {checked}. No approval sent."
            )
        options: list[JSON] = [
            {**vc.as_dict(choice), "enabled": writable, "selected": vc.as_dict(choice).get("key") == chosen}
            for choice in vc.as_list(body.get("options"))
        ]
        hosted = ledger.commander_home == "hosted"
        door = vc.as_str(card.ask.get("door")).upper().replace("_", "-")
        return {
            "card_id": card_id,
            "rev": rev,
            "header": f"P1 / {door} / {machine.uid}/{ledger.fleet}/{card.ask.get('id')} / REV {rev}",
            "title": card.ask.get("title"),
            "what_changed": [{"text": line, "bar_px": bar} for line in bullets],
            "options": options,
            "primary": {"enabled": writable and chosen is not None, "lit": writable and chosen is not None},
            "banner": banner,
            "draft": device.drafts.get(card_id, ""),
            "armed": armed,
            "warning": armed_warning(body.get("effect")) if armed else None,
            "chosen": chosen,
            "layout": layout_for(device.width),
            "ask_commander": {
                "enabled": hosted,
                "copy": None if hosted else f"Commander chat lives locally on {machine.uid}",
            },
        }

    def _ui_open_docket(self, device: Device, op: Op) -> Reply:
        card_id = need_id(op, "card_id")
        self._card(card_id)
        device.seen[card_id] = device.viewed.get(card_id)
        device.shown = card_id
        device.chosen.pop(card_id, None)
        device.armed.pop(card_id, None)
        return Reply(200, "docket", {"docket": self._docket(device, card_id)})

    def _ui_leave_docket(self, device: Device, _op: Op) -> Reply:
        rendered = device.rendered.get(device.shown)
        if rendered is None:
            raise RefusalError(404, "no_exit")
        device.viewed[device.shown] = rendered.rev
        device.shown = ""
        return Reply(200, "left")

    def _ui_refresh(self, device: Device, op: Op) -> Reply:
        card_id = need_id(op, "card_id")
        return Reply(200, "docket", {"docket": self._docket(device, card_id)})

    def _ui_idle(self, device: Device, op: Op) -> Reply:
        if need_int(op, "seconds", 0, 30) >= 5:
            device.armed.clear()
        shown = device.shown
        return Reply(200, "idle", {"docket": self._docket(device, shown)} if shown else {})

    def _ui_hold_reads(self, _device: Device, _op: Op) -> Reply:
        return Reply(200, "held")

    def _ui_type_draft(self, device: Device, op: Op) -> Reply:
        card_id = need_id(op, "card_id")
        self._card(card_id)
        device.drafts[card_id] = need_text(op, "text", vc.CHAT_LIMIT)
        return Reply(200, "docket", {"docket": self._docket(device, card_id)})

    def _ui_scroll(self, device: Device, op: Op) -> Reply:
        card_id = need_id(op, "card_id")
        device.armed.pop(card_id, None)
        return Reply(200, "docket", {"docket": self._docket(device, card_id)})

    def _ui_choose(self, device: Device, op: Op) -> Reply:
        card_id = need_id(op, "card_id")
        option_key = need_id(op, "option_key")
        card = self._card(card_id)
        if self._ledger_state(card.ledger_id) != "current":
            raise RefusalError(409, "disabled", {"docket": self._docket(device, card_id)})
        keys = [vc.as_dict(choice).get("key") for choice in vc.as_list(vc.dig(card.ask, "card", "options"))]
        if option_key not in keys:
            raise RefusalError(400, "unknown_option")
        device.chosen[card_id] = option_key
        device.armed.pop(card_id, None)
        return Reply(200, "docket", {"docket": self._docket(device, card_id)})

    def _ui_tap_primary(self, device: Device, op: Op) -> Reply:
        card_id = need_id(op, "card_id")
        request_key = need_id(op, "request_key")
        card = self._card(card_id)
        rendered = device.rendered.get(card_id)
        if self._ledger_state(card.ledger_id) != "current" or rendered is None:
            raise RefusalError(409, "disabled", {"docket": self._docket(device, card_id)})
        chosen = device.chosen.get(card_id)
        if chosen is None:
            raise RefusalError(409, "no_choice")
        doors = {
            vc.as_dict(choice).get("key"): vc.as_dict(choice).get("door")
            for choice in vc.as_list(vc.dig(card.ask, "card", "options"))
        }
        if doors.get(chosen) == "one_way" and not self._is_armed(device, card_id):
            device.armed[card_id] = (rendered.rev, self._clock)
            return Reply(200, "armed", {"warning": armed_warning(vc.dig(card.ask, "card", "effect")), "armed": True})
        answer = self.apply(
            {
                "op": "web_answer",
                "actor": vc.CAPTAIN,
                "card_id": card_id,
                "rev": rendered.rev,
                "offer_hash": rendered.offer_hash,
                "option_key": chosen,
                "note": device.drafts.get(card_id, ""),
                "request_key": request_key,
            }
        )
        device.armed.pop(card_id, None)
        if answer.code == "applied":
            device.chosen.pop(card_id, None)
            device.drafts.pop(card_id, None)
            return Reply(200, "applied", {"answer_state": "applied"})
        if answer.code == "hold_superseded":
            body: dict[str, JSON] = {**answer.body, "docket": self._docket(device, card_id)}
            return Reply(409, "hold_superseded", body)
        return answer

    def _rendered_message(self, message: Message) -> dict[str, JSON]:
        held = [sha for sha in message.attachments if sha in self._blobs]
        images = [sha for sha in held if self._blobs[sha].mime.startswith("image/")]
        captain = message.sender == vc.CAPTAIN
        state = message_state(message)
        quote = message.quote
        return {
            "id": message.msg_id,
            "side": "right" if captain else "left",
            "receipt": state if captain else "",
            "checks": (1 if state == "sent" else 2) if captain else 0,
            "lit": captain and state == "read",
            "quote": {"text": quote.get("text")} if isinstance(quote, dict) and "text" in quote else None,
            "images": vc.jlist(images),
            "files": vc.jlist([sha for sha in held if sha not in images]),
            "forged_pill": message.forged_sender,
            "scripts": 0,
            "live_links": vc.jlist(vc.live_links(message.text)),
        }

    def _ui_open_chat(self, device: Device, op: Op) -> Reply:
        seat = self._seat(op)
        alerts = self._health(seat)
        return Reply(
            200,
            "chat",
            {
                "messages": [self._rendered_message(message) for message in seat.messages],
                "banner": vc.as_dict(alerts[0]).get("kind") if alerts else None,
                "composer": {"enabled": True},
                "layout": layout_for(device.width),
                "scripts": 0,
            },
        )

    def _ui_select_messages(self, device: Device, op: Op) -> Reply:
        seat = self._seat(op)
        wanted = id_list(op, "msg_ids")
        if any(self._find(seat, msg_id) is None for msg_id in wanted):
            raise RefusalError(400, "unknown_message")
        device.selection, device.selection_seat = wanted, seat.seat_id
        return Reply(200, "selection", {"count": len(set(wanted))})

    def _ui_copy_selection(self, device: Device, _op: Op) -> Reply:
        seat = self._seats.get(device.selection_seat)
        picked = [] if seat is None else [m for m in seat.messages if m.msg_id in device.selection]
        if not picked:
            raise RefusalError(409, "nothing_copied")
        blocks = [f"{m.sender} \u00b7 {clock_label(m.sent_at)}\n{m.text}" for m in picked]
        clipboard = picked[0].text if len(picked) == 1 else "\n\n".join(blocks)
        return Reply(200, "copied", {"clipboard": clipboard, "count": len(picked)})

    def _ui_copy_recovery(self, _device: Device, op: Op) -> Reply:
        seat = self._seat(op)
        if seat.watched_down is None:
            raise RefusalError(404, "no_recovery_control")
        return Reply(200, "copied", {"clipboard": f"qd seat arm --seat {seat.seat_id}", "confirmation": "Copied"})

    def _ui_render_message(self, _device: Device, op: Op) -> Reply:
        text = need_text(op, "text", vc.CHAT_LIMIT)
        return Reply(
            200,
            "rendered",
            {
                "text": html.escape(text),
                "raw_html": False,
                "scripts": 0,
                "meta_refresh": 0,
                "live_links": vc.jlist(vc.live_links(text)),
            },
        )

    def _ui_theme_controls(self, _device: Device, _op: Op) -> Reply:
        controls: dict[str, JSON] = {
            "settings": vc.jlist(vc.THEMES),
            "main_ui_toggles": 0,
            "standalone": [],
            "views_scanned": vc.jlist(vc.MAIN_VIEWS),
            "applied": self._theme,
        }
        return Reply(200, "theme_controls", controls)

    def _proof(self, op: Op) -> Reply:
        return self.apply({"op": "media_get", "actor": vc.CAPTAIN, "sha256": op.get("sha256")})

    def _ui_open_proof(self, _device: Device, op: Op) -> Reply:
        if op.get("seat") is not None:
            seat = self._seat(op)
            if not any(op.get("sha256") in message.attachments for message in seat.messages):
                raise RefusalError(404, "no_proof_tile")
        served = self._proof(op)
        if not served.accepted:
            return served
        return Reply(
            200,
            "proof",
            {
                "iframe": {"sandbox": "", "referrerpolicy": "no-referrer"},
                "scripts": 0,
                "frame_requests": 0,
                "effect_buttons_in_frame": 0,
                "content_type": served.headers.get("content-type"),
                "shell_csp": vc.SHELL_CSP,
            },
        )

    def _ui_verify_download(self, _device: Device, op: Op) -> Reply:
        served = self._proof(op)
        if not served.accepted:
            return served
        data = bytes.fromhex(vc.as_str(served.body.get("content_hex")))
        digest = vc.sha256_hex(data)
        return Reply(200, "download", {"digest": digest, "matches": digest == op.get("sha256"), "bytes": len(data)})
