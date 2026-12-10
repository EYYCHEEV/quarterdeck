import hashlib
import hmac
import html
import re
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime

import verification_contract as vc
from verification_contract import JSON, Op, Reply

BUGS = frozenset({"accept_unsigned_card_resolve", "leak_hold_token", "html_proof_scripts"})
RISK_AXES = ("Blast radius", "Behavior", "Undo", "Evidence", "Sensitivity", "Novelty", "Dependencies")
SPOOL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.json")
TURN_OUTCOMES = ("normal", "error", "canceled")
LINK_STATES = ("connected", "silent", "offline")
FEATURES = ("quote", "delivered", "read", "answers", "media-range", "fleet-ledger")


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
    urgent: bool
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
    width: int = 1440


@dataclass(frozen=True)
class CardRef:
    ledger_id: str
    ask: dict[str, JSON]


def bad(name: str) -> RefusalError:
    return RefusalError(400, "bad_request", {"field": name})


def need_id(source: Mapping[str, JSON], name: str) -> str:
    value = source.get(name)
    if isinstance(value, str) and vc.ID_PATTERN.fullmatch(value):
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


def layout_for(width: int) -> dict[str, JSON]:
    phone = width < 700
    return {
        "columns": 1 if phone else 2,
        "min_touch_px": 44,
        "composer_font_px": 17 if phone else 15,
        "overflow_x": False,
    }


def message_state(message: Message) -> str:
    if message.read_at is not None:
        return "read"
    return "sent" if message.delivered_at is None else "delivered"


def message_json(message: Message) -> dict[str, JSON]:
    return {
        "id": message.msg_id,
        "sender": message.sender,
        "text": message.text,
        "clientId": message.client_id,
        "urgent": message.urgent,
        "state": message_state(message),
        "sentAt": message.sent_at,
        "deliveredAt": message.delivered_at,
        "readAt": message.read_at,
        "quote": message.quote,
        "attachments": vc.jlist(message.attachments),
        "answers": vc.jlist(message.answers),
        "forgedSender": message.forged_sender,
        "forwardedFrom": message.forwarded_from,
    }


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
            "uplink_capture": self._uplink_capture,
            "snapshot_push": self._snapshot_push,
            "card_rotate": self._card_rotate,
            "media_put": self._media_put,
            "media_get": self._media_get,
            "media_probe": self._media_probe,
            "settings_get": self._settings_get,
            "settings_put": self._settings_put,
            "clock_advance": self._clock_advance,
            "machine_link": self._machine_link,
            "ui": self._ui,
        }
        self._ui_actions: dict[str, Callable[[Device, Op], Reply]] = {
            "open_docket": self._ui_open_docket,
            "refresh": self._ui_open_docket,
            "type_draft": self._ui_type_draft,
            "choose": self._ui_choose,
            "scroll": self._ui_scroll,
            "tap_primary": self._ui_tap_primary,
            "open_chat": self._ui_open_chat,
            "select_messages": self._ui_select_messages,
            "copy_selection": self._ui_copy_selection,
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
            self._seats = {seat_id: Seat(seat_id, vc.realm_of(seat_id)) for seat_id in vc.SEATS}
            self._machines = {
                uid: Machine(uid, derive(seed, "session", uid)[:16], vc.BASE_CLOCK) for uid in vc.MACHINES
            }
            self._ledgers: dict[str, Ledger] = {}
            self._bindings: dict[str, Binding] = {}
            self._blobs: dict[str, Blob] = {}
            self._grants: set[tuple[str, str]] = set()
            self._pending: dict[str, Pending] = {}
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

    def observe(self) -> dict[str, JSON]:
        with self._lock:
            threads: dict[str, JSON] = {seat.seat_id: self._thread(seat) for seat in self._seats.values()}
            return {
                "clock": self._clock,
                "meta": self._meta_body(),
                "fleets": self._fleets_body(),
                "threads": threads,
                "theme": self._theme,
                "local": self._local(),
            }

    def _build(self) -> None:
        proof = b"pytest 99/99 passed\n"
        proof_sha = vc.sha256_hex(proof)
        self._blobs[proof_sha] = Blob("text/plain", proof)
        self._grants.add((vc.realm_of(vc.SEAT_A), proof_sha))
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
        self._add_ledger(vc.FLEET_MAIN, vc.MACHINE_DEVBOX, vc.SEAT_A, "hosted", [deploy, rename])
        self._add_ledger(vc.FLEET_SIDE, vc.MACHINE_LAPTOP, vc.SEAT_B, "local", [tidy])

    def _add_ledger(self, fleet: str, machine_uid: str, seat_id: str, home: str, asks: list[Ask]) -> None:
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

    def _token(self, ledger: Ledger, ask: Ask) -> str:
        return derive(self._seed, "hold", ledger.ledger_id, ask.ask_id, str(ask.rev))[:40]

    def _card_body(self, ledger: Ledger, ask: Ask) -> dict[str, JSON]:
        risk: list[JSON] = [
            {"axis": axis, "level": 1, "source": "LEDGER" if index % 2 == 0 else "CLAIMED", "detail": ask.effect}
            for index, axis in enumerate(RISK_AXES)
        ]
        body: dict[str, JSON] = {
            "raw_card_id": ask.raw_card_id,
            "rev": ask.rev,
            "effect": ask.effect,
            "what_changed": vc.jlist(ask.what_changed),
            "options": list(ask.options),
            "proof": list(ask.proof),
            "risk": risk,
        }
        body["offer_hash"] = vc.offer_hash(body)
        if "leak_hold_token" in self._bugs:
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
                "lifecycle": "waiting",
                "door": ask.door,
                "waiting_on": "captain",
                "stage_entered_at": iso(ask.waiting_since),
                "sort": [1, ask.captain_rank, 0, ask.waiting_since],
                "card": self._card_body(ledger, ask),
            }
            for ask in ledger.asks.values()
            if ask.resolved is None
        ]
        closed: list[JSON] = [
            {"id": ask.ask_id, "door": ask.door, "resolved": dict(ask.resolved)}
            for ask in ledger.asks.values()
            if ask.resolved is not None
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
            "closed_recent": closed,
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
            return "connected" if age < 45 else "stale" if age <= 180 else "offline"
        return "connected" if age <= 10 else "offline"

    def _ledger_state(self, ledger_id: str) -> str:
        binding = self._bindings[ledger_id]
        if binding.flag is not None:
            return binding.flag
        if binding.installed.get("lifecycle") != "running":
            return "down"
        state = self._machine_state(self._machines[binding.machine_uid])
        return "current" if state == "connected" else state

    def _open_count(self, ledger_id: str) -> int:
        if self._ledger_state(ledger_id) != "current":
            return 0
        return len(vc.as_list(self._bindings[ledger_id].installed.get("asks")))

    def _meta_body(self) -> dict[str, JSON]:
        machines: list[JSON] = []
        for machine in self._machines.values():
            ledgers: list[JSON] = [
                {
                    "ledgerId": ledger_id,
                    "fleet": self._ledgers[ledger_id].fleet,
                    "ledgerState": self._ledger_state(ledger_id),
                    "epoch": binding.epoch,
                    "seq": binding.seq,
                    "actionableCount": self._open_count(ledger_id),
                }
                for ledger_id, binding in self._bindings.items()
                if self._ledgers[ledger_id].machine_uid == machine.uid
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
        }

    def _cards(self) -> list[dict[str, JSON]]:
        cards: list[dict[str, JSON]] = []
        for ledger_id, binding in self._bindings.items():
            ledger = self._ledgers[ledger_id]
            state = self._ledger_state(ledger_id)
            epoch = vc.as_int(binding.installed.get("epoch"))
            for ask in vc.as_list(binding.installed.get("asks")):
                card = vc.as_dict(vc.as_dict(ask).get("card"))
                raw = vc.as_str(card.get("raw_card_id"))
                cards.append(
                    {
                        "id": vc.global_card_id(ledger_id, epoch, raw),
                        "epoch": epoch,
                        "rev": card.get("rev"),
                        "offerHash": card.get("offer_hash"),
                        "sort": vc.as_dict(ask).get("sort"),
                        "risk": card.get("risk"),
                        "proof": card.get("proof"),
                        "answerState": "pending",
                        "door": vc.as_dict(ask).get("door"),
                        "title": vc.as_dict(ask).get("title"),
                        "effect": card.get("effect"),
                        "options": card.get("options"),
                        "whatChanged": card.get("what_changed"),
                        "ledgerState": state,
                        "writable": state == "current",
                        "origin": {
                            "ledgerId": ledger_id,
                            "machineUid": binding.machine_uid,
                            "machineLabel": binding.machine_uid,
                            "fleet": ledger.fleet,
                            "askId": vc.as_dict(ask).get("id"),
                            "rawCardId": raw,
                            "commander": {"seatId": ledger.commander_seat, "home": ledger.commander_home},
                        },
                    }
                )
        return sorted(cards, key=vc.queue_key)

    def _fleets_body(self) -> dict[str, JSON]:
        ledgers: list[JSON] = [
            {
                "ledgerId": ledger_id,
                "machineUid": binding.machine_uid,
                "ledgerState": self._ledger_state(ledger_id),
                "snapshot": binding.installed,
            }
            for ledger_id, binding in self._bindings.items()
        ]
        return {"ledgers": ledgers, "cards": vc.jlist(self._cards())}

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
            }
            for seat in self._seats.values()
        }
        pending: dict[str, JSON] = {
            key: None if record.outcome is None else record.outcome.code for key, record in self._pending.items()
        }
        sessions: dict[str, JSON] = {machine.uid: machine.session for machine in self._machines.values()}
        return {"secrets": secrets, "hold_tokens": tokens, "seats": seats, "pending": pending, "sessions": sessions}

    def _captain(self, op: Op) -> None:
        if vc.actor_of(op) != vc.CAPTAIN:
            raise RefusalError(403, "forbidden")

    def _seat(self, source: Mapping[str, JSON], name: str = "seat") -> Seat:
        seat = self._seats.get(need_id(source, name))
        if seat is None:
            raise RefusalError(404, "unknown_seat")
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
                yield ledger_id, epoch, vc.as_dict(ask)

    def _card(self, card_id: str) -> CardRef:
        for ledger_id, epoch, ask in self._open_asks():
            if vc.global_card_id(ledger_id, epoch, vc.as_str(vc.dig(ask, "card", "raw_card_id"))) == card_id:
                return CardRef(ledger_id, ask)
        raise RefusalError(404, "unknown_card")

    def _ask(self, ask_key: str) -> CardRef:
        for ledger_id, epoch, ask in self._open_asks():
            if vc.global_ask_key(ledger_id, epoch, vc.as_str(ask.get("id"))) == ask_key:
                return CardRef(ledger_id, ask)
        raise RefusalError(404, "unknown_ask")

    def _meta(self, op: Op) -> Reply:
        self._captain(op)
        return Reply(200, "meta", self._meta_body())

    def _fleets(self, op: Op) -> Reply:
        self._captain(op)
        return Reply(200, "fleets", self._fleets_body())

    def _health(self, seat: Seat) -> list[JSON]:
        alerts: list[JSON] = []
        if seat.holder is None and seat.down_since is not None:
            recovery = f"qd seat arm --seat {seat.seat_id}"
            alerts.append({"kind": "waiter_down", "since": iso(seat.down_since), "recovery": recovery})
        waiting = [m for m in seat.messages if m.sender == vc.CAPTAIN]
        late = [m.sent_at for m in waiting if m.delivered_at is None and self._clock - m.sent_at > 60]
        if late:
            alerts.append({"kind": "not_delivered", "since": iso(min(late))})
        unread = [
            m.delivered_at
            for m in waiting
            if m.delivered_at is not None and m.read_at is None and self._clock - m.delivered_at > 60
        ]
        if unread:
            alerts.append({"kind": "delivered_unread", "since": iso(min(unread))})
        quiet = [m.sent_at for m in waiting if not m.answered and self._clock - m.sent_at > 3600]
        if quiet:
            alerts.append({"kind": "quiet", "since": iso(min(quiet))})
        return alerts

    def _thread(self, seat: Seat) -> dict[str, JSON]:
        owed = [m.msg_id for m in seat.messages if m.sender == vc.CAPTAIN and not m.answered]
        return {
            "seat": seat.seat_id,
            "messages": [message_json(message) for message in seat.messages],
            "owed": vc.jlist(owed),
            "health": self._health(seat),
        }

    def _chat_read(self, op: Op) -> Reply:
        self._captain(op)
        return Reply(200, "thread", self._thread(self._seat(op)))

    def _store(self, seat: Seat, draft: Message) -> tuple[Message, bool]:
        for known in seat.messages:
            if (known.sender, known.client_id) == (draft.sender, draft.client_id):
                if known.payload_sha != draft.payload_sha:
                    raise RefusalError(409, "client_id_conflict")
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

    def _chat_send(self, op: Op) -> Reply:
        self._captain(op)
        seat = self._seat(op)
        client_id = need_id(op, "client_id")
        text = need_text(op, "text", vc.CHAT_LIMIT)
        urgent = flag_of(op, "urgent")
        digest = vc.digest_of({"text": text, "urgent": urgent})
        message, duplicate = self._store(seat, Message("", vc.CAPTAIN, text, client_id, urgent, self._clock, digest))
        self._deliver_backlog(seat)
        return Reply(200, "sent", {"msg_id": message.msg_id, "duplicate": duplicate})

    def _chat_forward(self, op: Op) -> Reply:
        self._captain(op)
        seat = self._seat(op, "to_seat")
        client_id = need_id(op, "client_id")
        card = self._card(need_id(op, "card_id"))
        sha = op.get("proof_sha256")
        note = need_text(op, "note", vc.CHAT_LIMIT) if "note" in op else ""
        proofs = [vc.as_dict(proof) for proof in vc.as_list(vc.dig(card.ask, "card", "proof"))]
        match = next((proof for proof in proofs if proof.get("sha256") == sha), None)
        if match is None or not isinstance(sha, str):
            raise RefusalError(404, "unknown_proof")
        if sha not in self._blobs:
            raise RefusalError(409, "proof_not_uploaded")
        ledger = self._ledgers[card.ledger_id]
        digest = vc.digest_of({"card": need_id(op, "card_id"), "sha256": sha, "note": note})
        origin: dict[str, JSON] = {
            "ledgerId": ledger.ledger_id,
            "machineLabel": ledger.machine_uid,
            "fleet": ledger.fleet,
            "askId": card.ask.get("id"),
            "rawCardId": vc.dig(card.ask, "card", "raw_card_id"),
            "rev": vc.dig(card.ask, "card", "rev"),
            "sha256": sha,
            "bytes": match.get("bytes"),
            "forwardedBy": vc.CAPTAIN,
            "forwardedAt": iso(self._clock),
        }
        draft = Message("", vc.CAPTAIN, note, client_id, False, self._clock, digest)
        draft.attachments = [sha]
        draft.forwarded_from = origin
        message, duplicate = self._store(seat, draft)
        self._grants.add((seat.realm, sha))
        self._deliver_backlog(seat)
        return Reply(
            200, "sent", {"msg_id": message.msg_id, "duplicate": duplicate, "forwardedFrom": message.forwarded_from}
        )

    def _find(self, seat: Seat, msg_id: str) -> Message | None:
        return next((message for message in seat.messages if message.msg_id == msg_id), None)

    def _auto_answers(self, seat: Seat) -> list[str]:
        open_ids = [m.msg_id for m in seat.messages if m.msg_id in seat.offered and not m.answered]
        return open_ids if len(open_ids) == 1 else []

    def _seat_reply(self, op: Op) -> Reply:
        seat = self._seat(op)
        if vc.actor_of(op) != seat.seat_id:
            raise RefusalError(403, "forbidden")
        client_id = need_id(op, "client_id")
        text = need_text(op, "text", vc.CHAT_LIMIT)
        named = op.get("answers")
        answers = self._auto_answers(seat) if named is None else id_list(op, "answers")
        targets = [self._find(seat, msg_id) for msg_id in answers]
        if any(target is None or target.sender != vc.CAPTAIN for target in targets):
            raise RefusalError(400, "unknown_answer")
        attachments = vc.strings(op.get("attachments")) if isinstance(op.get("attachments"), list) else None
        if attachments is None and "attachments" in op:
            raise bad("attachments")
        shas = attachments or []
        if any((seat.realm, sha) not in self._grants for sha in shas):
            raise RefusalError(403, "blob_not_granted")
        quote = self._quote(seat, op)
        headers = op.get("headers")
        forged = vc.FORGED_SENDER.search(text) is not None or bool(headers)
        digest = vc.digest_of({"text": text, "answers": named, "attachments": vc.jlist(shas), "quote": quote})
        draft = Message("", seat.seat_id, text, client_id, False, self._clock, digest)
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

    def _quote(self, seat: Seat, op: Op) -> dict[str, JSON] | None:
        if op.get("quote") is None:
            return None
        quoted = self._find(seat, need_id(need_dict(op, "quote"), "msg_id"))
        if quoted is None:
            raise RefusalError(400, "unknown_quote")
        return {"msg_id": quoted.msg_id, "sender": quoted.sender, "text": quoted.text}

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

    def _unoffered(self, seat: Seat) -> list[Message]:
        return [m for m in seat.messages if m.msg_id in seat.spool and m.msg_id not in seat.offered]

    def _waiter_wake(self, op: Op) -> Reply:
        seat = self._seat(op)
        if seat.holder is None:
            raise RefusalError(409, "not_armed")
        fresh = self._unoffered(seat)
        urgent = sum(1 for message in fresh if message.urgent) + sum(1 for flag in seat.notices.values() if flag)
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
            raise RefusalError(422, "rejected_kind")
        if not isinstance(notice_id, str) or not vc.is_safe_id(notice_id):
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
        if vc.is_privileged(verb):
            raise RefusalError(422, "rejected_privileged")
        if not isinstance(verb, str) or verb not in vc.SPOOL_ALLOWLIST:
            raise RefusalError(422, "rejected_unknown")
        return Reply(200, "drained")

    def _sign(self, header: Mapping[str, JSON]) -> str:
        message = vc.canonical_json(dict(header)).encode("utf-8", "surrogatepass")
        return hmac.new(self._key, message, hashlib.sha256).hexdigest()

    def _envelope(
        self, kind: str, ledger: Ledger, request_key: str, payload: dict[str, JSON], expires: int | None
    ) -> dict[str, JSON]:
        header: dict[str, JSON] = {
            "key_id": "qd-web-reference-1",
            "command_kind": kind,
            "machine_uid": ledger.machine_uid,
            "ledger_id": ledger.ledger_id,
            "epoch": ledger.epoch,
            "request_key": request_key,
            "expires_at_unix": expires,
            "payload_sha256": vc.digest_of(payload),
        }
        return {"header": header, "payload": payload, "sig": self._sign(header)}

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
            ask.resolved = {"by": actor, "option": option_key, "at": iso(self._clock), "request_key": request_key}
            self._publish(ledger)
            return terminal("applied")

        return self._with_receipt(ledger, request_key, payload, decide)

    def _rank(self, ledger: Ledger, fields: Mapping[str, JSON], expires: int | None) -> Reply:
        request_key = need_id(fields, "request_key")
        ask_id = need_id(fields, "ask_id")
        rank = need_int(fields, "captain_rank", 0, 9)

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

    def _uplink(self, ledger: Ledger, verb: str, envelope: Mapping[str, JSON], request: Mapping[str, JSON]) -> Reply:
        header = vc.as_dict(envelope.get("header"))
        payload = vc.as_dict(envelope.get("payload"))
        sig = envelope.get("sig")
        if not isinstance(sig, str):
            if "accept_unsigned_card_resolve" not in self._bugs:
                raise RefusalError(403, "unsigned")
        elif not hmac.compare_digest(sig.encode("utf-8", "surrogatepass"), self._sign(header).encode()):
            raise RefusalError(403, "bad_signature")
        if header.get("payload_sha256") != vc.digest_of(payload):
            raise RefusalError(403, "payload_mismatch")
        bound = (header.get("command_kind"), header.get("ledger_id"), header.get("machine_uid"), header.get("epoch"))
        if bound != (verb, ledger.ledger_id, ledger.machine_uid, ledger.epoch):
            raise RefusalError(403, "rejected")
        request_key = header.get("request_key")
        if verb == "card_resolve_fence":
            return self._fence(ledger, need_id(payload, "target_request_key"))
        deadline = header.get("expires_at_unix")
        expires = deadline if isinstance(deadline, int) and not isinstance(deadline, bool) else -1
        if verb == "rank_edit":
            reply = self._rank(ledger, {**payload, "request_key": request_key}, expires)
        elif verb == "card_resolve":
            fields = {**payload, "request_key": request_key, "hold_token": request.get("local_hold_token")}
            reply = self._resolve(ledger, "uplink", fields, expires)
        else:
            raise RefusalError(403, "rejected")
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
            raise RefusalError(403, "refused_actor")
        if actor == "uplink":
            return self._uplink(ledger, verb, vc.as_dict(op.get("envelope")), request)
        if verb == "card_resolve_fence":
            return self._fence(ledger, need_id(request, "target_request_key"))
        if verb == "rank_edit":
            return self._rank(ledger, request, None)
        ask = ledger.asks.get(need_id(request, "ask_id"))
        if verb in ("ask_redispatch", "ask_unblock_stranded"):
            return Reply(200, "ok") if ask is not None else terminal("rejected", {"reason": "unknown_ask"})
        if ask is not None and ask.door == "one_way" and actor not in vc.DETERMINISTIC_CHANNELS:
            raise RefusalError(403, "one_way_requires_deterministic_channel")
        if verb == "card_resolve":
            fields: dict[str, JSON] = {
                **request,
                "rev": request.get("expected_rev"),
                "offer_hash": request.get("expected_offer_hash"),
                "hold_token": request.get("local_hold_token"),
            }
            return self._resolve(ledger, actor, fields, None)
        if ask is None:
            return terminal("rejected", {"reason": "unknown_ask"})
        live: dict[str, JSON] = {
            "request_key": request.get("request_key"),
            "ask_id": ask.ask_id,
            "option_key": request.get("option_key"),
            "raw_card_id": ask.raw_card_id,
            "rev": ask.rev,
            "offer_hash": vc.offer_hash(self._card_body(ledger, ask)),
            "hold_token": self._token(ledger, ask),
        }
        return self._resolve(ledger, actor, live, None)

    def _live_token(self, ledger: Ledger, payload: Mapping[str, JSON]) -> str | None:
        ask = ledger.asks.get(vc.as_str(payload.get("ask_id")))
        if ask is None or ask.resolved is not None:
            return None
        live = (ask.raw_card_id, ask.rev, vc.offer_hash(self._card_body(ledger, ask)))
        shown = (payload.get("raw_card_id"), payload.get("rev"), payload.get("offer_hash"))
        return self._token(ledger, ask) if shown == live else None

    def _dispatch(self, kind: str, ledger: Ledger, payload: dict[str, JSON], request_key: str) -> Reply:
        payload_sha = vc.digest_of(payload)
        pending = self._pending.get(request_key)
        if pending is not None and (pending.payload_sha, pending.kind) != (payload_sha, kind):
            raise RefusalError(409, "key_conflict")
        if pending is None:
            fence_payload: dict[str, JSON] = {"target_request_key": request_key, "void_if_absent": True}
            pending = Pending(
                ledger.ledger_id,
                kind,
                payload_sha,
                self._envelope(kind, ledger, request_key, payload, self._clock + vc.COMMAND_TTL),
                self._envelope("card_resolve_fence", ledger, f"{request_key}.fence", fence_payload, None),
            )
            self._pending[request_key] = pending
        if pending.outcome is not None:
            return pending.outcome
        if self._machines[ledger.machine_uid].link != "connected":
            return Reply(202, "unknown", {"answerState": "unknown"})
        return self._uplink(ledger, kind, pending.envelope, {"local_hold_token": self._live_token(ledger, payload)})

    def _writable(self, ledger_id: str) -> Ledger:
        state = self._ledger_state(ledger_id)
        if state != "current":
            raise RefusalError(409, "ledger_not_current", {"ledgerState": state})
        return self._ledgers[ledger_id]

    def _web_answer(self, op: Op) -> Reply:
        self._captain(op)
        card = self._card(need_id(op, "card_id"))
        request_key = need_id(op, "request_key")
        option_key = need_id(op, "option_key")
        rev = need_int(op, "rev", 0, 2**31)
        offer = op.get("offer_hash")
        if not isinstance(offer, str):
            raise bad("offer_hash")
        note = need_text(op, "note", vc.CHAT_LIMIT) if op.get("note") is not None else ""
        ledger = self._writable(card.ledger_id)
        payload: dict[str, JSON] = {
            "ask_id": card.ask.get("id"),
            "raw_card_id": vc.dig(card.ask, "card", "raw_card_id"),
            "rev": rev,
            "offer_hash": offer,
            "option_key": option_key,
            "note_sha256": vc.sha256_hex(note.encode("utf-8", "surrogatepass")) if note else None,
        }
        return self._dispatch("card_resolve", ledger, payload, request_key)

    def _web_rank(self, op: Op) -> Reply:
        self._captain(op)
        card = self._ask(need_id(op, "ask_key"))
        request_key = need_id(op, "request_key")
        rank = need_int(op, "captain_rank", 0, 9)
        ledger = self._writable(card.ledger_id)
        return self._dispatch("rank_edit", ledger, {"ask_id": card.ask.get("id"), "captain_rank": rank}, request_key)

    def _uplink_capture(self, op: Op) -> Reply:
        pending = self._pending.get(need_id(op, "request_key"))
        if pending is None:
            raise RefusalError(404, "no_command")
        if vc.actor_of(op) != f"machine:{self._ledgers[pending.ledger_id].machine_uid}":
            raise RefusalError(403, "forbidden")
        return Reply(200, "command", {"envelope": vc.clone(pending.envelope), "fence": vc.clone(pending.fence)})

    def _flag(self, binding: Binding, name: str) -> None:
        if binding.flag != "claimed_twice":
            binding.flag = name

    def _snapshot_push(self, op: Op) -> Reply:
        machine_uid = need_id(op, "machine_uid")
        if machine_uid not in self._machines or vc.actor_of(op) != f"machine:{machine_uid}":
            raise RefusalError(403, "forbidden")
        session = need_id(op, "session_nonce")
        document = need_dict(op, "snapshot")
        ledger_id = document.get("ledger_id")
        binding = self._bindings.get(ledger_id) if isinstance(ledger_id, str) else None
        if binding is None or not isinstance(ledger_id, str):
            raise RefusalError(404, "unknown_ledger")
        if binding.machine_uid != machine_uid:
            binding.flag = "claimed_twice"
            raise RefusalError(409, "claimed_twice")
        if document.get("format") != "fleet/1":
            self._flag(binding, "mismatch")
            raise RefusalError(409, "mismatch", {"reason": "unsupported_format"})
        epoch, seq = need_int(document, "epoch", 0, 2**31), need_int(document, "seq", 0, 2**53)
        digest = document.get("digest")
        if not isinstance(digest, str) or digest != vc.fleet_digest(document):
            raise RefusalError(400, "bad_digest")
        mark, high = (epoch, seq), (binding.epoch, binding.seq)
        if mark < high:
            if session == binding.session_nonce:
                return Reply(200, "ignored_late")
            self._flag(binding, "mismatch")
            raise RefusalError(409, "mismatch", {"reason": "history_rewound"})
        if mark == high and digest != binding.digest:
            self._flag(binding, "mismatch")
            raise RefusalError(409, "mismatch", {"reason": "divergent_digest"})
        if binding.flag is not None:
            raise RefusalError(409, binding.flag)
        binding.session_nonce = session
        if mark == high:
            return Reply(200, "refreshed")
        ledger = self._ledgers[ledger_id]
        ledger.epoch, ledger.seq = epoch, seq
        ledger.lifecycle = vc.as_str(document.get("lifecycle"), "down")
        binding.epoch, binding.seq, binding.digest, binding.installed = epoch, seq, digest, document
        return Reply(200, "accepted")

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

    def _media_put(self, op: Op) -> Reply:
        actor = vc.actor_of(op)
        realm = need_id(op, "realm")
        seat = self._seats.get(actor)
        commanders = [
            vc.realm_of(ledger.commander_seat)
            for ledger in self._ledgers.values()
            if actor == f"machine:{ledger.machine_uid}"
        ]
        if (seat is None or seat.realm != realm) and realm not in commanders:
            raise RefusalError(403, "forbidden")
        name = op.get("name")
        if (
            not isinstance(name, str)
            or not name
            or len(name) > 255
            or any(mark in name for mark in ("/", "\\", "\x00"))
        ):
            raise bad("name")
        size = vc.content_size(op)
        if size is None:
            raise bad("content")
        if size > vc.MEDIA_LIMIT:
            raise RefusalError(413, "too_large")
        data = vc.content_bytes(op) or b""
        sha = vc.sha256_hex(data)
        blob = self._blobs.setdefault(sha, Blob(vc.sniff_mime(data), data))
        self._grants.add((realm, sha))
        return Reply(201, "stored", {"sha256": sha, "mime": blob.mime, "bytes": len(data)})

    def _media_headers(self, blob: Blob, size: int) -> dict[str, str]:
        headers = {
            "content-type": vc.content_type_header(blob.mime),
            "content-length": str(size),
            "x-content-type-options": "nosniff",
            "accept-ranges": "bytes",
        }
        if blob.mime == "text/html":
            broken = "html_proof_scripts" in self._bugs
            headers["content-security-policy"] = (
                vc.PROOF_CSP.replace("script-src 'none'; ", "") if broken else vc.PROOF_CSP
            )
        return headers

    def _media_get(self, op: Op) -> Reply:
        self._captain(op)
        sha = op.get("sha256")
        if not isinstance(sha, str) or vc.SHA_PATTERN.fullmatch(sha) is None:
            raise bad("sha256")
        realm = need_id(op, "realm")
        blob = self._blobs.get(sha)
        if blob is None or (realm, sha) not in self._grants:
            raise RefusalError(403, "not_granted")
        span = op.get("range")
        data, status, code = blob.data, 200, "ok"
        if span is not None:
            edges = vc.as_list(span)
            if len(edges) != 2 or not all(vc.is_int(edge) for edge in edges):
                raise RefusalError(416, "bad_range")
            start, end = vc.as_int(edges[0]), vc.as_int(edges[1])
            if not 0 <= start <= end < len(blob.data):
                raise RefusalError(416, "bad_range")
            data, status, code = blob.data[start : end + 1], 206, "partial"
        headers = self._media_headers(blob, len(data))
        if status == 206:
            headers["content-range"] = (
                f"bytes {vc.as_int(vc.as_list(span)[0])}-{vc.as_int(vc.as_list(span)[1])}/{len(blob.data)}"
            )
        body: dict[str, JSON] = {
            "sha256": vc.sha256_hex(data),
            "bytes": len(data),
            "content_hex": data.hex() if len(data) <= vc.INLINE_LIMIT else None,
        }
        return Reply(status, code, body, headers)

    def _media_probe(self, op: Op) -> Reply:
        seat = self._seats.get(vc.actor_of(op))
        if seat is None:
            return Reply(403, vc.status_code(403))
        sha = op.get("sha256")
        held = isinstance(sha, str) and sha in self._blobs and (seat.realm, sha) in self._grants
        status = 200 if held else 404
        return Reply(status, vc.status_code(status))

    def _settings_get(self, op: Op) -> Reply:
        self._captain(op)
        need_id(op, "device")
        return Reply(200, "settings", {"theme": self._theme})

    def _settings_put(self, op: Op) -> Reply:
        self._captain(op)
        need_id(op, "device")
        theme = op.get("theme")
        if not isinstance(theme, str) or theme not in vc.THEMES:
            raise bad("theme")
        self._theme = theme
        return Reply(200, "settings", {"theme": theme})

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
                    pending.outcome = self._uplink(ledger, "card_resolve_fence", pending.fence, {})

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
        fresh = set() if before is None or before.rev >= rev else set(bullets) - set(before.bullets)
        device.rendered[card_id] = Rendered(rev, vc.as_str(body.get("offer_hash")), bullets)
        state = self._ledger_state(card.ledger_id)
        writable = state == "current"
        machine = self._machines[self._bindings[card.ledger_id].machine_uid]
        ledger = self._ledgers[card.ledger_id]
        chosen = device.chosen.get(card_id)
        armed = self._is_armed(device, card_id)
        banner: str | None = None
        if state in ("offline", "stale"):
            banner = f"{machine.uid} offline since {clock_label(machine.since)}. No approval sent."
        elif not writable:
            banner = f"{machine.uid} is {state}. No approval sent."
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
            "what_changed": [{"text": line, "bar_px": 2 if line in fresh else 0} for line in bullets],
            "options": options,
            "primary": {"enabled": writable and chosen is not None, "lit": writable and chosen is not None},
            "banner": banner,
            "draft": device.drafts.get(card_id, ""),
            "armed": armed,
            "warning": f"One-way: {body.get('effect')}" if armed else None,
            "chosen": chosen,
            "layout": layout_for(device.width),
            "ask_commander": {
                "enabled": hosted,
                "copy": None if hosted else f"Commander chat lives locally on {machine.uid}",
            },
        }

    def _ui_open_docket(self, device: Device, op: Op) -> Reply:
        card_id = need_id(op, "card_id")
        return Reply(200, "docket", {"docket": self._docket(device, card_id)})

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
            effect = vc.dig(card.ask, "card", "effect")
            return Reply(200, "armed", {"warning": f"One-way: {effect}", "armed": True})
        answer = self.apply(
            {
                "op": "web_answer",
                "actor": vc.CAPTAIN,
                "card_id": card_id,
                "rev": rendered.rev,
                "offer_hash": rendered.offer_hash,
                "option_key": chosen,
                "note": device.drafts.get(card_id) or None,
                "request_key": request_key,
            }
        )
        device.armed.pop(card_id, None)
        if answer.code == "applied":
            device.chosen.pop(card_id, None)
            device.drafts.pop(card_id, None)
            return Reply(200, "applied", {"answer_state": "applied"})
        if answer.code == "hold_superseded":
            device.chosen.pop(card_id, None)
            body: dict[str, JSON] = {**answer.body, "docket": self._docket(device, card_id)}
            return Reply(409, "hold_superseded", body)
        return answer

    def _rendered_message(self, message: Message) -> dict[str, JSON]:
        images = [
            sha for sha in message.attachments if sha in self._blobs and self._blobs[sha].mime.startswith("image/")
        ]
        captain = message.sender == vc.CAPTAIN
        state = message_state(message)
        return {
            "id": message.msg_id,
            "side": "right" if captain else "left",
            "checks": (1 if state == "sent" else 2) if captain else 0,
            "lit": captain and state == "read",
            "quote": message.quote,
            "images": vc.jlist(images),
            "forged_pill": message.forged_sender,
            "forwardedFrom": message.forwarded_from,
            "text": html.escape(message.text),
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
        picked = [] if seat is None else [m.text for m in seat.messages if m.msg_id in device.selection]
        return Reply(200, "copied", {"clipboard": "\n\n".join(picked), "count": len(picked)})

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
        fetch: Op = {"op": "media_get", "actor": vc.CAPTAIN, "realm": op.get("realm"), "sha256": op.get("sha256")}
        return self.apply(fetch)

    def _ui_open_proof(self, _device: Device, op: Op) -> Reply:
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
