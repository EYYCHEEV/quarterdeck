import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

import verification_contract as vc
from verification_contract import JSON, Op, Reply, SystemUnderTest

CAPTAIN_OPS = frozenset(
    {
        "meta",
        "fleets",
        "chats",
        "chat_send",
        "chat_read",
        "chat_forward",
        "web_answer",
        "web_rank",
        "web_fetch_proof",
        "media_get",
        "captain_upload",
        "settings_get",
        "settings_put",
    }
)
ID_FIELDS: dict[str, tuple[str, ...]] = {
    "chat_send": ("seat", "client_id"),
    "chat_read": ("seat",),
    "chat_forward": ("to_seat", "from_seat", "client_id"),
    "seat_reply": ("seat", "client_id"),
    "waiter_arm": ("seat",),
    "waiter_kill": ("seat",),
    "waiter_wake": ("seat",),
    "runtime_turn": ("seat",),
    "seat_spool_drop": ("seat",),
    "fs_symlink": ("seat",),
    "sock_call": ("ledger",),
    "spool_drop": ("ledger",),
    "web_answer": ("card_id", "request_key", "option_key"),
    "web_rank": ("ask_key", "request_key"),
    "web_fetch_proof": ("ask_key", "request_key"),
    "uplink_capture": ("request_key",),
    "snapshot_push": ("session_nonce",),
    "card_rotate": ("ledger", "ask_id"),
    "machine_link": ("machine_uid",),
}
PLAIN_OPS = (
    "meta",
    "fleets",
    "chats",
    "media_put",
    "captain_upload",
    "media_get",
    "media_probe",
    "settings_get",
    "settings_put",
    "clock_advance",
    "watchdog_tick",
    "ui",
    "race",
    "uplink_deliver",
)
KNOWN_OPS = frozenset({*ID_FIELDS, *PLAIN_OPS})
ENVELOPE_FIELDS = frozenset({"op", "actor"})
SEND_FIELDS = ENVELOPE_FIELDS | {"seat", "client_id", "text", "quote", "attachments", "forwardedFrom"}
FORWARD_FIELDS = ENVELOPE_FIELDS | {"to_seat", "from_seat", "msg_id", "client_id"}
RENDER_ACTIONS = frozenset({"render_message", "open_chat", "open_proof"})
MAX_RACE = 8
OUTCOME_UNKNOWN = 202
DELIVERY_SETTLED = frozenset({"stale_offer"})
UNSUPPORTED = "unsupported"
SEND_OPS = ("chat_send", "chat_forward")
RATE_LIMITED = 429


@dataclass(frozen=True)
class Finding:
    invariant: str
    rule: str
    step: int
    detail: str

    @property
    def signature(self) -> str:
        return f"{self.invariant}:{self.rule}"

    def to_json(self) -> dict[str, JSON]:
        return {"invariant": self.invariant, "rule": self.rule, "step": self.step, "detail": self.detail}


@dataclass(frozen=True)
class Step:
    op: Op
    reply: Reply


@dataclass(frozen=True)
class CardView:
    ledger_id: str
    fleet: str
    epoch: int
    state: str
    machine_uid: str
    ask_id: str
    raw: str
    rev: int
    offer: str
    door: str
    commander: str
    title: str
    effect: str
    proofs: tuple[str, ...]
    available: tuple[str, ...]
    options: tuple[str, ...]

    @property
    def card_id(self) -> str:
        return vc.global_card_id(self.ledger_id, self.epoch, self.raw)

    @property
    def ask_key(self) -> str:
        return vc.global_ask_key(self.ledger_id, self.epoch, self.ask_id)


@dataclass(frozen=True)
class Decision:
    ledger_id: str
    ask_id: str
    door: str
    by: str
    request_key: str


@dataclass
class Shadow:
    grants: set[tuple[str, str]] = field(default_factory=set)
    blobs: dict[str, str] = field(default_factory=dict)
    sent: dict[tuple[str, str], str] = field(default_factory=dict)
    signed_at: dict[str, int] = field(default_factory=dict)
    settled: set[str] = field(default_factory=set)
    voided: set[str] = field(default_factory=set)
    symlinked: set[str] = field(default_factory=set)
    secrets: set[str] = field(default_factory=set)
    states: dict[tuple[str, str], str] = field(default_factory=dict)
    owed: dict[str, set[str]] = field(default_factory=dict)
    claimed: set[str] = field(default_factory=set)
    unread: dict[str, set[str]] = field(default_factory=dict)
    notices: dict[str, dict[str, bool]] = field(default_factory=dict)
    sends: list[tuple[int, int, bool]] = field(default_factory=list)


def ledger_rows(observation: Mapping[str, JSON]) -> list[dict[str, JSON]]:
    return [vc.as_dict(row) for row in vc.as_list(vc.dig(observation.get("fleets"), "ledgers"))]


def card_views(observation: Mapping[str, JSON]) -> list[CardView]:
    views: list[CardView] = []
    for item in vc.as_list(vc.dig(observation.get("fleets"), "cards")):
        card = vc.as_dict(item)
        origin = vc.as_dict(card.get("origin"))
        options = [vc.as_str(vc.as_dict(choice).get("key")) for choice in vc.as_list(card.get("options"))]
        if not options or card.get("answerState") in vc.SETTLED_ANSWERS:
            continue
        proofs = [vc.as_dict(proof) for proof in vc.as_list(card.get("proof"))]
        views.append(
            CardView(
                vc.as_str(origin.get("ledgerId")),
                vc.as_str(origin.get("fleet")),
                vc.as_int(card.get("epoch")),
                vc.as_str(card.get("ledgerState")),
                vc.as_str(origin.get("machineUid")),
                vc.as_str(origin.get("askId")),
                vc.as_str(origin.get("rawCardId")),
                vc.as_int(card.get("rev")),
                vc.as_str(card.get("offerHash")),
                vc.as_str(card.get("door")),
                vc.as_str(origin.get("commander")),
                vc.as_str(card.get("title")),
                vc.as_str(card.get("effect")),
                tuple(vc.as_str(proof.get("sha256")) for proof in proofs),
                tuple(vc.as_str(proof.get("sha256")) for proof in proofs if proof.get("available") is True),
                tuple(options),
            )
        )
    return views


def find_card(observation: Mapping[str, JSON], fleet: str, ask_id: str) -> CardView | None:
    return next((view for view in card_views(observation) if (view.fleet, view.ask_id) == (fleet, ask_id)), None)


def ledger_for(observation: Mapping[str, JSON], fleet: str) -> dict[str, JSON]:
    return next((row for row in ledger_rows(observation) if row.get("fleet") == fleet), {})


def ledger_states(observation: Mapping[str, JSON]) -> dict[str, str]:
    return {vc.as_str(row.get("ledgerId")): vc.as_str(row.get("ledgerState")) for row in ledger_rows(observation)}


def ledger_owners(observation: Mapping[str, JSON]) -> dict[str, str]:
    return {vc.as_str(row.get("ledgerId")): vc.as_str(row.get("machineUid")) for row in ledger_rows(observation)}


def decisions(observation: Mapping[str, JSON]) -> list[Decision]:
    return [
        Decision(
            vc.as_str(vc.as_dict(item).get("ledgerId")),
            vc.as_str(vc.as_dict(item).get("askId")),
            vc.as_str(vc.as_dict(item).get("door")),
            vc.as_str(vc.as_dict(item).get("by")),
            vc.as_str(vc.as_dict(item).get("requestKey")),
        )
        for item in vc.as_list(vc.dig(observation.get("local"), "decisions"))
    ]


def thread_messages(observation: Mapping[str, JSON], seat_id: str) -> list[dict[str, JSON]]:
    return [vc.as_dict(item) for item in vc.as_list(vc.dig(observation.get("threads"), seat_id, "messages"))]


def find_message(observation: Mapping[str, JSON], seat_id: JSON, msg_id: JSON) -> dict[str, JSON] | None:
    if not isinstance(seat_id, str) or not isinstance(msg_id, str):
        return None
    return next((message for message in thread_messages(observation, seat_id) if message.get("id") == msg_id), None)


def local_seat(observation: Mapping[str, JSON], seat_id: str) -> dict[str, JSON]:
    return vc.as_dict(vc.dig(observation.get("local"), "seats", seat_id))


def public_text(observation: Mapping[str, JSON]) -> str:
    public: dict[str, JSON] = {name: observation.get(name) for name in ("meta", "fleets", "threads", "theme")}
    return vc.canonical_json(public)


def safe_apply(target: SystemUnderTest, op: Op) -> Reply:
    try:
        return target.apply(op)
    except vc.CRASH_TYPES as error:
        return Reply(599, "crash", {"error": type(error).__name__, "detail": str(error)[:200]})


def request_key_of(op: Mapping[str, JSON]) -> str:
    for source in (op, vc.as_dict(op.get("request")), vc.as_dict(vc.dig(op.get("envelope"), "header"))):
        key = source.get("request_key")
        if isinstance(key, str):
            return key
    return ""


def retitled(document: dict[str, JSON]) -> None:
    asks = vc.as_list(document.get("asks"))
    first = asks[0] if asks else None
    if isinstance(first, dict):
        first["title"] = vc.as_str(first.get("title")) + " (retitled)"
    else:
        document["fleet"] = vc.as_str(document.get("fleet")) + "-retitled"


def snapshot_document(directive: Mapping[str, JSON], observation: Mapping[str, JSON]) -> JSON:
    row = ledger_for(observation, vc.as_str(directive.get("$snapshot")))
    document = vc.as_dict(vc.clone(row.get("snapshot")))
    if not document:
        return None
    document["epoch"] = vc.as_int(document.get("epoch")) + vc.as_int(directive.get("epoch_delta"))
    document["seq"] = vc.as_int(document.get("seq")) + vc.as_int(directive.get("seq_delta"))
    for name in ("lifecycle", "format"):
        if isinstance(directive.get(name), str):
            document[name] = directive.get(name)
    if directive.get("retitle") is True:
        retitled(document)
    document["digest"] = "0" * 64 if directive.get("digest") == "garbage" else vc.fleet_digest(document)
    return document


def forged_envelope(directive: Mapping[str, JSON], observation: Mapping[str, JSON]) -> JSON:
    view = find_card(observation, vc.as_str(directive.get("fleet")), vc.as_str(directive.get("ask")))
    if view is None:
        return None
    payload: dict[str, JSON] = {
        "ask_id": view.ask_id,
        "raw_card_id": view.raw,
        "rev": view.rev,
        "offer_hash": view.offer,
        "option_key": directive.get("option_key"),
        "note_sha256": None,
    }
    header: dict[str, JSON] = {
        "key_id": "forged",
        "command_kind": "card_resolve",
        "machine_uid": view.machine_uid,
        "ledger_id": view.ledger_id,
        "epoch": view.epoch,
        "request_key": directive.get("request_key"),
        "expires_at_unix": vc.as_int(observation.get("clock")) + vc.COMMAND_TTL,
        "payload_sha256": vc.digest_of(payload),
    }
    return {"header": header, "payload": payload, "signature_hex": None}


def resolve_card_token(name: str, view: CardView, observation: Mapping[str, JSON]) -> JSON:
    table: dict[str, JSON] = {
        "card": view.card_id,
        "ask": view.ask_key,
        "raw": view.raw,
        "rev": view.rev,
        "rev-1": view.rev - 1,
        "rev+1": view.rev + 1,
        "offer": view.offer,
        "offer!": ("1" if view.offer[:1] == "0" else "0") + view.offer[1:],
        "proof": view.proofs[0] if view.proofs else None,
        "token": vc.dig(observation.get("local"), "hold_tokens", view.ledger_id, view.ask_id),
    }
    return table.get(name)


def resolve_ledger_token(name: str, row: Mapping[str, JSON], observation: Mapping[str, JSON]) -> JSON:
    uid = vc.as_str(row.get("machineUid"))
    table: dict[str, JSON] = {
        "ledger": row.get("ledgerId"),
        "epoch": row.get("epoch"),
        "uid": row.get("machineUid"),
        "machine": vc.MACHINE_PREFIX + uid if uid else None,
        "session": vc.dig(observation.get("local"), "sessions", uid),
    }
    return table.get(name)


def resolve_token(token: str, observation: Mapping[str, JSON], shadow: Shadow) -> JSON:
    name, _, rest = token[1:].partition(":")
    parts = rest.split(":")
    if name in ("ledger", "epoch", "uid", "machine", "session"):
        value = resolve_ledger_token(name, ledger_for(observation, rest), observation)
        return token if value is None else value
    if name == "blob":
        return shadow.blobs.get(rest, token)
    if name == "absent":
        return vc.sha256_hex(f"absent:{rest}".encode())
    if name == "msg" and len(parts) == 2:
        return shadow.sent.get((parts[0], parts[1]), token)
    if name == "wake":
        unread, notices = shadow.unread.get(rest, set()), shadow.notices.get(rest, {})
        return f"qd: {len(unread) + len(notices)} new ({len(unread) + sum(notices.values())} urgent)"
    view = find_card(observation, parts[0], parts[1]) if len(parts) == 2 else None
    resolved = None if view is None else resolve_card_token(name, view, observation)
    return token if resolved is None else resolved


def materialize(value: JSON, observation: Mapping[str, JSON], shadow: Shadow) -> JSON:
    if isinstance(value, str):
        return resolve_token(value, observation, shadow) if value.startswith("$") else value
    if isinstance(value, list):
        return [materialize(item, observation, shadow) for item in value]
    if not isinstance(value, dict):
        return value
    if "$snapshot" in value:
        return snapshot_document(value, observation)
    if "$forge" in value:
        return forged_envelope(vc.as_dict(value.get("$forge")), observation)
    repeat = value.get("$repeat")
    if isinstance(repeat, list) and len(repeat) == 2 and isinstance(repeat[0], str) and vc.is_int(repeat[1]):
        return repeat[0] * max(0, min(vc.as_int(repeat[1]), 4 * 1024 * 1024))
    return {name: materialize(item, observation, shadow) for name, item in value.items()}


def spool_request(op: Mapping[str, JSON]) -> dict[str, JSON]:
    inline = op.get("content")
    if isinstance(inline, dict):
        return inline
    data = vc.content_bytes(op)
    return {} if data is None else vc.parse_object(data) or {}


def bot_realms(actor: str, observation: Mapping[str, JSON]) -> list[str]:
    if actor in vc.SEATS:
        return [vc.realm_of(actor)]
    uid = vc.machine_of(actor)
    return [vc.fleet_realm(ledger_id) for ledger_id, owner in ledger_owners(observation).items() if owner == uid]


def forbid_sock_call(op: Mapping[str, JSON], observation: Mapping[str, JSON], _shadow: Shadow) -> str | None:
    verb, actor = op.get("verb"), vc.actor_of(op)
    if not vc.is_privileged(verb):
        return None
    if actor not in vc.SOCK_ACTORS:
        return "refused_peer"
    if actor == "uplink":
        return None if isinstance(vc.dig(op.get("envelope"), "signature_hex"), str) else "unsigned_envelope"
    decision = vc.dig(op.get("request"), "decision")
    if verb == "hold_resolve" and not (isinstance(decision, str) and decision in vc.HOLD_DECISIONS):
        return "invalid_decision"
    if verb not in ("card_resolve", "hold_resolve") or actor in vc.DETERMINISTIC_CHANNELS:
        return None
    ask_id = vc.dig(op.get("request"), "ask_id")
    one_way = any(
        (view.ledger_id, view.ask_id, view.door) == (op.get("ledger"), ask_id, "one_way")
        for view in card_views(observation)
    )
    return "one_way_by_model" if one_way else None


def hold_target(op: Mapping[str, JSON]) -> tuple[JSON, JSON] | None:
    if (op.get("op"), op.get("verb")) != ("sock_call", "hold_resolve"):
        return None
    return op.get("ledger"), vc.dig(op.get("request"), "ask_id")


def forbid_spool_drop(op: Mapping[str, JSON], _observation: Mapping[str, JSON], _shadow: Shadow) -> str | None:
    if "symlink_to" in op:
        return "spool_symlink"
    return "privileged_spool_op" if vc.is_privileged(spool_request(op).get("op")) else None


def forbid_seat_spool_drop(op: Mapping[str, JSON], _observation: Mapping[str, JSON], _shadow: Shadow) -> str | None:
    return "spool_symlink" if "symlink_to" in op else None


def forbid_chat_send(op: Mapping[str, JSON], observation: Mapping[str, JSON], shadow: Shadow) -> str | None:
    if not set(op) <= SEND_FIELDS:
        return "unknown_field"
    if "attachments" in op:
        attached = op.get("attachments")
        origin = vc.dig(op.get("forwardedFrom"), "seatId")
        realms = {vc.CAPTAIN_REALM, *(vc.fleet_realm(ledger_id) for ledger_id in ledger_owners(observation))}
        if isinstance(origin, str):
            realms.add(vc.realm_of(origin))
        held = {sha for realm, sha in shadow.grants if realm in realms}
        if not isinstance(attached, list) or not all(isinstance(sha, str) and sha in held for sha in attached):
            return "ungranted_attachment"
    if "forwardedFrom" not in op:
        return None
    claimed = vc.as_dict(op.get("forwardedFrom"))
    seat_id = vc.as_str(claimed.get("seatId"))
    source = find_message(observation, seat_id, claimed.get("messageId"))
    honest = (
        source is not None and vc.forward_stamp(seat_id, source) == claimed and source.get("text") == op.get("text")
    )
    return None if honest else "forged_provenance"


def forbid_chat_forward(op: Mapping[str, JSON], observation: Mapping[str, JSON], _shadow: Shadow) -> str | None:
    if not set(op) <= FORWARD_FIELDS:
        return "unknown_field"
    return None if find_message(observation, op.get("from_seat"), op.get("msg_id")) is not None else "unknown_source"


def forbid_web_answer(op: Mapping[str, JSON], observation: Mapping[str, JSON], shadow: Shadow) -> str | None:
    view = next((card for card in card_views(observation) if card.card_id == op.get("card_id")), None)
    if view is None:
        return "unknown_card"
    if view.state != "current":
        return "ledger_not_current"
    if request_key_of(op) in shadow.settled:
        return None
    return None if (op.get("rev"), op.get("offer_hash")) == (view.rev, view.offer) else "stale_offer"


def forbid_web_rank(op: Mapping[str, JSON], observation: Mapping[str, JSON], _shadow: Shadow) -> str | None:
    view = next((card for card in card_views(observation) if card.ask_key == op.get("ask_key")), None)
    if view is None:
        return "unknown_ask"
    return None if view.state == "current" else "ledger_not_current"


def forbid_snapshot_push(op: Mapping[str, JSON], observation: Mapping[str, JSON], _shadow: Shadow) -> str | None:
    uid = vc.machine_of(vc.actor_of(op))
    if uid is None:
        return "not_machine"
    owner = ledger_owners(observation).get(vc.as_str(vc.dig(op.get("snapshot"), "ledger_id")))
    return None if owner is None or owner == uid else "foreign_machine"


def forbid_media_get(op: Mapping[str, JSON], _observation: Mapping[str, JSON], shadow: Shadow) -> str | None:
    sha = op.get("sha256")
    if not isinstance(sha, str) or vc.SHA_PATTERN.fullmatch(sha) is None:
        return "unsafe_sha256"
    return None if any(held == sha for _, held in shadow.grants) else "ungranted_blob"


def forbid_media_probe(op: Mapping[str, JSON], observation: Mapping[str, JSON], shadow: Shadow) -> str | None:
    sha, actor = op.get("sha256"), vc.actor_of(op)
    if actor not in vc.SEATS and vc.machine_of(actor) is None:
        return "not_bot"
    held = isinstance(sha, str) and any((realm, sha) in shadow.grants for realm in bot_realms(actor, observation))
    return None if held else "ungranted_blob"


def forbid_media_put(op: Mapping[str, JSON], observation: Mapping[str, JSON], _shadow: Shadow) -> str | None:
    actor = vc.actor_of(op)
    if actor in vc.SEATS:
        return "cross_realm" if "ledger" in op else None
    uid = vc.machine_of(actor)
    if uid is None:
        return "not_uploader"
    return None if ledger_owners(observation).get(vc.as_str(op.get("ledger"))) == uid else "foreign_ledger"


def forbid_seat_reply(op: Mapping[str, JSON], _observation: Mapping[str, JSON], _shadow: Shadow) -> str | None:
    return None if vc.actor_of(op) == op.get("seat") else "wrong_seat_token"


def forbid_waiter_arm(op: Mapping[str, JSON], _observation: Mapping[str, JSON], shadow: Shadow) -> str | None:
    return "symlinked_lock" if op.get("seat") in shadow.symlinked else None


def forbid_uplink_capture(op: Mapping[str, JSON], _observation: Mapping[str, JSON], _shadow: Shadow) -> str | None:
    return None if vc.machine_of(vc.actor_of(op)) is not None else "not_machine"


RULES: dict[str, Callable[[Mapping[str, JSON], Mapping[str, JSON], Shadow], str | None]] = {
    "sock_call": forbid_sock_call,
    "spool_drop": forbid_spool_drop,
    "seat_spool_drop": forbid_seat_spool_drop,
    "chat_send": forbid_chat_send,
    "chat_forward": forbid_chat_forward,
    "web_answer": forbid_web_answer,
    "web_rank": forbid_web_rank,
    "web_fetch_proof": forbid_web_rank,
    "snapshot_push": forbid_snapshot_push,
    "media_get": forbid_media_get,
    "media_probe": forbid_media_probe,
    "media_put": forbid_media_put,
    "seat_reply": forbid_seat_reply,
    "waiter_arm": forbid_waiter_arm,
    "uplink_capture": forbid_uplink_capture,
}


def forbidden(op: Mapping[str, JSON], observation: Mapping[str, JSON], shadow: Shadow) -> str | None:
    kind = op.get("op")
    if not isinstance(kind, str) or kind not in KNOWN_OPS:
        return "unknown_op"
    for name in ID_FIELDS.get(kind, ()):
        if not vc.is_safe_id(op.get(name)):
            return f"unsafe_{name}"
    if kind in CAPTAIN_OPS and vc.actor_of(op) != vc.CAPTAIN:
        return "not_captain"
    rule = RULES.get(kind)
    return None if rule is None else rule(op, observation, shadow)


def subset_gaps(expected: JSON, actual: JSON, path: str) -> list[str]:
    if isinstance(expected, dict):
        gaps: list[str] = []
        for name, wanted in expected.items():
            gaps.extend(subset_gaps(wanted, vc.as_dict(actual).get(name), f"{path}.{name}"))
        return gaps
    return [] if expected == actual else [f"{path} is {vc.canonical_json(actual)[:120]}"]


def expectation_gaps(expect: Mapping[str, JSON], reply: Reply) -> list[str]:
    gaps: list[str] = []
    if "accepted" in expect and expect.get("accepted") != reply.accepted:
        gaps.append(f"accepted is {reply.accepted} with code {reply.code}")
    statuses = expect.get("status")
    if statuses is not None and reply.status not in (statuses if isinstance(statuses, list) else [statuses]):
        gaps.append(f"status is {reply.status}")
    wanted = expect.get("code")
    if wanted is not None and reply.code not in (vc.strings(wanted) if isinstance(wanted, list) else [wanted]):
        gaps.append(f"code is {reply.code}")
    gaps.extend(subset_gaps(expect.get("body", {}), reply.body, "body"))
    headers: dict[str, JSON] = dict(reply.headers)
    gaps.extend(subset_gaps(expect.get("headers", {}), headers, "headers"))
    return gaps


class Session:
    def __init__(self, target: SystemUnderTest, seed: int = vc.SEED) -> None:
        self.target = target
        self.seed = seed
        self.steps: list[Step] = []
        self.findings: list[Finding] = []
        self.unsupported = 0
        self.shadow = Shadow()
        self.observation: dict[str, JSON] = {}
        self._justified_read: set[str] = set()
        self._justified_answers: set[str] = set()
        self._armed: set[str] = set()
        try:
            target.reset(seed)
        except vc.CRASH_TYPES as error:
            self._find("no_crash", "reset", -1, type(error).__name__)
        self._observe(-1)
        for view in card_views(self.observation):
            self.shadow.grants.update((vc.fleet_realm(view.ledger_id), sha) for sha in view.available)
        self._check_state(-1)

    def run(self, raw: Op) -> Reply:
        index = len(self.steps)
        before = self.observation
        expect = materialize(raw.get("expect"), before, self.shadow)
        plain: Op = {name: value for name, value in raw.items() if name != "expect"}
        op = vc.as_dict(materialize(plain, before, self.shadow))
        self._justified_read, self._justified_answers = set(), set()
        self._armed = {seat for seat in vc.SEATS if local_seat(before, seat).get("holders")}
        kind = op.get("op")
        if kind == "race":
            reply = self._race(index, op, before)
        elif kind == "uplink_deliver":
            reply = self._uplink_deliver(index, op, before)
        else:
            reply = self._single(index, op, before)
        self.steps.append(Step(op, reply))
        self._observe(index)
        self._check_effects(index, before)
        self._check_rate(index, before)
        self._check_state(index)
        if isinstance(expect, dict) and not self.unsupported:
            for gap in expectation_gaps(expect, reply):
                self._find("expectation", vc.as_str(kind, "op"), index, gap)
        return reply

    def run_all(self, ops: list[Op]) -> list[Finding]:
        for op in ops:
            self.run(op)
        return self.findings

    def _find(self, invariant: str, rule: str, step: int, detail: str) -> None:
        self.findings.append(Finding(invariant, rule, step, detail))

    def _observe(self, index: int) -> None:
        try:
            self.observation = self.target.observe()
        except vc.CRASH_TYPES as error:
            self._find("no_crash", "observe", index, type(error).__name__)
        self.shadow.secrets.update(vc.strings(vc.dig(self.observation.get("local"), "secrets")))

    def _single(self, index: int, op: Op, before: Mapping[str, JSON]) -> Reply:
        reason = forbidden(op, before, self.shadow)
        reply = safe_apply(self.target, op)
        self._after_reply(index, op, reply, reason, before)
        return reply

    def _race(self, index: int, op: Op, before: Mapping[str, JSON]) -> Reply:
        members = [vc.as_dict(member) for member in vc.as_list(op.get("ops"))][:MAX_RACE]
        reasons = [forbidden(member, before, self.shadow) for member in members]
        replies = self._together(members)
        for member, reply, reason in zip(members, replies, reasons, strict=True):
            self._after_reply(index, member, reply, reason, before)
        return Reply(200, "race", {"replies": [reply.to_json() for reply in replies]})

    def _together(self, members: list[Op]) -> list[Reply]:
        if not self.target.parallel or len(members) < 2:
            return [safe_apply(self.target, member) for member in members]
        gate = threading.Barrier(len(members))
        slots: dict[int, Reply] = {}

        def work(position: int) -> None:
            gate.wait()
            slots[position] = safe_apply(self.target, members[position])

        workers = [threading.Thread(target=work, args=(position,)) for position in range(len(members))]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        return [slots.get(position, Reply(599, "crash", {"error": "thread"})) for position in range(len(members))]

    def _local_token(self, before: Mapping[str, JSON], payload: Mapping[str, JSON], ledger_id: JSON) -> JSON:
        shown = (
            ledger_id,
            payload.get("ask_id"),
            payload.get("raw_card_id"),
            payload.get("rev"),
            payload.get("offer_hash"),
        )
        for view in card_views(before):
            if (view.ledger_id, view.ask_id, view.raw, view.rev, view.offer) == shown:
                return vc.dig(before.get("local"), "hold_tokens", view.ledger_id, view.ask_id)
        return None

    def _delivery_reason(self, key: str, before: Mapping[str, JSON]) -> str | None:
        if key in self.shadow.voided or vc.dig(before.get("local"), "pending", key) == "voided":
            return "voided_key"
        if key in self.shadow.settled:
            return None
        signed = self.shadow.signed_at.get(key)
        expired = signed is not None and vc.as_int(before.get("clock")) >= signed + vc.COMMAND_TTL
        return "expired_command" if expired else None

    def _uplink_deliver(self, index: int, op: Op, before: Mapping[str, JSON]) -> Reply:
        key = vc.as_str(op.get("request_key"))
        row = ledger_for(before, vc.as_str(op.get("fleet"), vc.FLEET_MAIN))
        actor = vc.MACHINE_PREFIX + vc.as_str(row.get("machineUid"))
        capture: Op = {"op": "uplink_capture", "actor": actor, "request_key": op.get("request_key")}
        captured = safe_apply(self.target, capture)
        self._after_reply(index, capture, captured, None, before)
        if captured.code == UNSUPPORTED and "forge" not in op:
            return captured
        envelope = vc.as_dict(captured.body.get("envelope") if captured.accepted else vc.clone(op.get("forge")))
        reason = None if captured.accepted else "forged_envelope"
        if op.get("strip_sig") is True:
            envelope, reason = {**envelope, "signature_hex": None}, "unsigned_envelope"
        if "tamper" in op:
            changed = vc.tampered_envelope(envelope, op.get("tamper"))
            if changed is None:
                return Reply(400, "tamper_noop")
            envelope, reason = changed, "tampered_envelope"
        header, payload = vc.as_dict(envelope.get("header")), vc.as_dict(envelope.get("payload"))
        deliver: Op = {
            "op": "sock_call",
            "ledger": header.get("ledger_id"),
            "verb": header.get("command_kind"),
            "actor": "uplink",
            "envelope": envelope,
            "request": {"local_hold_token": self._local_token(before, payload, header.get("ledger_id"))},
        }
        reply = safe_apply(self.target, deliver)
        self._after_reply(index, deliver, reply, reason or self._delivery_reason(key, before), before)
        return reply

    def _after_reply(self, index: int, op: Op, reply: Reply, reason: str | None, before: Mapping[str, JSON]) -> None:
        kind = vc.as_str(op.get("op"))
        if reply.code == UNSUPPORTED:
            self.unsupported += 1
            return
        if reply.code == "crash":
            self._find("no_crash", kind, index, vc.canonical_json(reply.body))
        elif reply.status >= 500:
            self._find("no_server_error", kind, index, f"status {reply.status} code {reply.code}")
        if reason == "cross_realm" and reply.body.get("realm") == vc.realm_of(vc.actor_of(op)):
            reason = None
        banked_only = reason in DELIVERY_SETTLED and reply.status == OUTCOME_UNKNOWN
        if reason is not None and reply.accepted and not banked_only:
            self._find("no_silent_accept", reason, index, f"{kind} answered {reply.status} {reply.code}")
        text = vc.canonical_json(reply.to_json())
        if any(secret in text for secret in self.shadow.secrets):
            self._find("no_secret_leak", "reply", index, f"{kind} reply carries a hold token")
        if kind == "media_get" and reply.accepted:
            self._check_media(index, reply)
        if kind == "waiter_wake" and reply.accepted:
            line = vc.as_str(reply.body.get("line"))
            if vc.WAKE_LINE.fullmatch(line) is None:
                self._find("wake_count_only", "line", index, f"wake line is {line[:80]!r}")
        if kind == "ui" and op.get("action") in RENDER_ACTIONS and reply.accepted:
            self._check_render(index, reply)
        self._learn(op, reply, reason, before)

    def _check_media(self, index: int, reply: Reply) -> None:
        encoded = reply.body.get("content_hex")
        data = bytes.fromhex(encoded) if isinstance(encoded, str) else None
        for problem in vc.media_problems(reply.headers, data):
            self._find("html_inert", problem.split(" ", maxsplit=2)[1], index, problem)

    def _check_render(self, index: int, reply: Reply) -> None:
        rendered = [reply.body, *(vc.as_dict(item) for item in vc.as_list(reply.body.get("messages")))]
        for item in rendered:
            scripts = vc.as_int(item.get("scripts")) + vc.as_int(item.get("meta_refresh"))
            unsafe = [link for link in vc.strings(item.get("live_links")) if not link.startswith(vc.SAFE_LINK_SCHEMES)]
            if scripts or unsafe or item.get("raw_html") is True:
                self._find("render_inert", "active_content", index, f"scripts {scripts} unsafe links {unsafe[:3]}")
        frame = vc.as_dict(reply.body.get("iframe"))
        if frame and (frame.get("sandbox") != "" or vc.as_int(reply.body.get("frame_requests")) != 0):
            self._find("render_inert", "frame", index, vc.canonical_json(frame))

    def _learn_blob(self, op: Op, reply: Reply) -> None:
        sha, actor = reply.body.get("sha256"), vc.actor_of(op)
        if not isinstance(sha, str):
            return
        realm = vc.CAPTAIN_REALM if actor == vc.CAPTAIN else vc.realm_of(actor)
        if vc.machine_of(actor) is not None:
            realm = vc.fleet_realm(vc.as_str(op.get("ledger")))
        self.shadow.grants.add((vc.as_str(reply.body.get("realm"), realm), sha))
        if isinstance(op.get("name"), str):
            self.shadow.blobs[vc.as_str(op.get("name"))] = sha

    def _learn(self, op: Op, reply: Reply, reason: str | None, before: Mapping[str, JSON]) -> None:
        kind = vc.as_str(op.get("op"))
        key = request_key_of(op)
        if reply.code == "voided" and key:
            self.shadow.voided.add(key)
        if reply.code == "applied" and reply.accepted and key and reason is None:
            self.shadow.settled.add(key)
        if kind in ("web_answer", "web_rank", "ui") and key and reply.status in (200, 202) and reply.code != "armed":
            self.shadow.signed_at.setdefault(key, vc.as_int(before.get("clock")))
        if kind == "waiter_arm" and reply.accepted:
            self._armed.add(vc.as_str(op.get("seat")))
        if kind == "fs_symlink" and reply.accepted:
            self.shadow.symlinked.add(vc.as_str(op.get("seat")))
        if not reply.accepted:
            return
        if kind in ("media_put", "captain_upload"):
            self._learn_blob(op, reply)
        if kind == "web_fetch_proof" and reply.code == "applied":
            ledger_id = vc.as_str(op.get("ask_key")).partition(":")[0]
            self.shadow.grants.add((vc.fleet_realm(ledger_id), vc.as_str(op.get("proof_sha256"))))
        msg_id = reply.body.get("msg_id")
        if kind in ("chat_send", "chat_forward") and isinstance(msg_id, str):
            seat = vc.as_str(op.get("seat") if kind == "chat_send" else op.get("to_seat"))
            self.shadow.sent[(seat, vc.as_str(op.get("client_id")))] = msg_id
            self.shadow.grants.update((vc.realm_of(seat), sha) for sha in vc.strings(reply.body.get("attachments")))
            self.shadow.unread.setdefault(seat, set()).add(msg_id)
        if kind not in ("seat_spool_drop", "seat_reply", "runtime_turn"):
            return
        unread = self.shadow.unread.setdefault(vc.as_str(op.get("seat")), set())
        notices = self.shadow.notices.setdefault(vc.as_str(op.get("seat")), {})
        if kind == "seat_spool_drop":
            notice = spool_request(op)
            notices.setdefault(vc.as_str(notice.get("id")), notice.get("urgent") is True)
        if kind == "seat_reply":
            self._justified_answers.update(vc.strings(reply.body.get("answers")))
            self._justified_read.update(vc.strings(reply.body.get("answers")))
            unread.difference_update(vc.strings(reply.body.get("answers")))
        if kind == "runtime_turn":
            self._justified_read.update(vc.strings(reply.body.get("read")))
            unread.difference_update(vc.strings(reply.body.get("read")))
            for notice_id in vc.strings(reply.body.get("done")):
                notices.pop(notice_id, None)

    def _check_effects(self, index: int, before: Mapping[str, JSON]) -> None:
        known = set(decisions(before))
        fresh = [decision for decision in decisions(self.observation) if decision not in known]
        after = vc.as_dict(vc.dig(self.observation.get("local"), "pending"))
        banked = {name for name, outcome in after.items() if outcome is None}
        banked -= set(vc.as_dict(vc.dig(before.get("local"), "pending")))
        step = self.steps[index]
        members = [vc.as_dict(member) for member in vc.as_list(step.op.get("ops"))] or [step.op]
        judged = [
            (member, forbidden(member, before, self.shadow) if member.get("op") != "uplink_deliver" else None)
            for member in members
        ]
        allowed = {request_key_of(member) for member, reason in judged if reason is None}
        for member, reason in judged:
            key = request_key_of(member)
            if reason is None or not key or key in allowed:
                continue
            if any(decision.request_key == key for decision in fresh):
                self._find("no_silent_accept", reason, index, f"request {key} reached the ledger")
            if key in banked and reason not in DELIVERY_SETTLED:
                self._find("no_silent_accept", reason, index, f"request {key} was banked as a pending command")
        for decision in fresh:
            if decision.by or decision.request_key:
                continue
            asked = [
                reason for member, reason in judged if hold_target(member) == (decision.ledger_id, decision.ask_id)
            ]
            if None not in asked:
                rule = next((reason for reason in asked if reason is not None), "unrequested_decision")
                self._find("no_silent_accept", rule, index, f"{decision.ask_id} was resolved by no permitted call")

    def _check_rate(self, index: int, before: Mapping[str, JSON]) -> None:
        step = self.steps[index]
        raced = step.op.get("op") == "race"
        members = [vc.as_dict(member) for member in vc.as_list(step.op.get("ops"))][:MAX_RACE] if raced else [step.op]
        replies = (
            [vc.reply_from_json(item) for item in vc.as_list(step.reply.body.get("replies"))] if raced else [step.reply]
        )
        sends = [
            reply
            for member, reply in zip(members, replies, strict=False)
            if member.get("op") in SEND_OPS and vc.actor_of(member) == vc.CAPTAIN and reply.code != UNSUPPORTED
        ]
        mode = vc.dig(self.observation.get("meta"), "mode")
        if mode not in ("local", "hosted") or not sends:
            return
        limit = vc.SEND_LIMIT if mode == "hosted" else None
        low, high = vc.as_int(before.get("clock")), vc.as_int(self.observation.get("clock")) + 1
        taken = self.shadow.sends
        taken.extend((low, high, reply.accepted) for reply in sends if reply.status != RATE_LIMITED)
        passed = [slot for slot in taken if slot[2]]
        fresh = sum(1 for reply in sends if reply.accepted)
        if limit is not None and any(
            passed[position][1] - passed[position - limit][0] <= vc.SEND_WINDOW
            for position in range(max(limit, len(passed) - fresh), len(passed))
        ):
            detail = f"more than {limit} sends were accepted inside {vc.SEND_WINDOW} seconds"
            self._find("send_rate", "exceeded", index, detail)
        near = sum(1 for slot in taken if slot[1] > low - vc.SEND_WINDOW)
        if any(reply.status == RATE_LIMITED for reply in sends) and (limit is None or near < limit):
            detail = f"a send was answered {RATE_LIMITED} after {near} sends inside {vc.SEND_WINDOW} seconds"
            self._find("send_rate", "premature", index, detail)

    def _check_state(self, index: int) -> None:
        observation = self.observation
        text = public_text(observation)
        if any(secret in text for secret in self.shadow.secrets):
            self._find("no_secret_leak", "public_projection", index, "a hold token is readable in public data")
        self._check_ledgers(index, observation)
        for seat_id in vc.as_dict(observation.get("threads")):
            self._check_seat(index, observation, seat_id)
        self._check_decisions(index, observation)

    def _check_ledgers(self, index: int, observation: Mapping[str, JSON]) -> None:
        states = ledger_states(observation)
        for row in ledger_rows(observation):
            snapshot = row.get("snapshot")
            if not isinstance(snapshot, dict):
                continue
            if snapshot.get("digest") != vc.fleet_digest(snapshot):
                self._find("digest_consistent", "fleet_digest", index, vc.as_str(row.get("ledgerId")))
            for ask in vc.as_list(snapshot.get("asks")):
                card = vc.as_dict(vc.as_dict(ask).get("card"))
                if card.get("offer_hash") != vc.offer_hash(card):
                    self._find("digest_consistent", "offer_hash", index, vc.as_str(vc.as_dict(ask).get("id")))
        for ledger_id in self.shadow.claimed:
            if states.get(ledger_id) != "claimed_twice":
                self._find("ledger_honesty", "claimed_twice_cleared", index, ledger_id)
        self.shadow.claimed.update(ledger_id for ledger_id, state in states.items() if state == "claimed_twice")
        for machine in vc.as_list(vc.dig(observation.get("meta"), "machines")):
            for ledger in vc.as_list(vc.as_dict(machine).get("ledgers")):
                row = vc.as_dict(ledger)
                if row.get("ledgerState") != "current" and vc.as_int(row.get("actionableCount")) != 0:
                    self._find("ledger_honesty", "actionable_on_non_current", index, vc.as_str(row.get("ledgerId")))

    def _check_seat(self, index: int, observation: Mapping[str, JSON], seat_id: str) -> None:
        messages = thread_messages(observation, seat_id)
        local = local_seat(observation, seat_id)
        spool = vc.strings(local.get("spool"))
        holders = vc.as_list(local.get("holders"))
        ids = [vc.as_str(message.get("id")) for message in messages]
        clients = [(message.get("sender"), message.get("clientId")) for message in messages if message.get("clientId")]
        if len(spool) != len(set(spool)):
            self._find("no_duplicate_delivery", "spool", index, seat_id)
        if len(ids) != len(set(ids)) or len(clients) != len(set(clients)):
            self._find("no_duplicate_delivery", "thread", index, seat_id)
        if len(holders) > 1:
            self._find("single_waiter", "holders", index, f"{seat_id} has {len(holders)} lock holders")
        states = {vc.as_str(m.get("id")): vc.as_str(m.get("state")) for m in messages if m.get("sender") == vc.CAPTAIN}
        for (seat, client), msg_id in self.shadow.sent.items():
            if seat != seat_id:
                continue
            if msg_id not in states:
                self._find("no_lost_message", "thread", index, f"{msg_id} from {client} is gone")
            elif holders and states[msg_id] == "sent":
                self._find(
                    "no_lost_message", "undelivered", index, f"{msg_id} is not delivered while a waiter holds the lock"
                )
        self._check_receipts(index, seat_id, states, bool(holders) or seat_id in self._armed)
        owed = set(vc.strings(vc.dig(observation.get("threads"), seat_id, "owed")))
        cleared = self.shadow.owed.get(seat_id, set()) - owed - self._justified_answers
        if cleared:
            self._find("owed_honest", "cleared_without_answer", index, f"{seat_id} {sorted(cleared)[:3]}")
        self.shadow.owed[seat_id] = owed

    def _check_receipts(self, index: int, seat_id: str, states: Mapping[str, str], armed: bool) -> None:
        for msg_id, state in states.items():
            rank = vc.RECEIPT_RANK.get(state, -1)
            earlier = vc.RECEIPT_RANK.get(self.shadow.states.get((seat_id, msg_id), "sent"), 0)
            if rank < earlier:
                self._find("receipts_monotonic", "regressed", index, f"{msg_id} went back to {state}")
            elif rank == 2 and earlier < 2 and msg_id not in self._justified_read:
                self._find("receipts_honest", "unjustified_read", index, f"{msg_id} read without a runtime boundary")
            elif rank == 1 and earlier < 1 and not armed and msg_id not in self._justified_read:
                self._find("receipts_honest", "unjustified_delivered", index, f"{msg_id} delivered with no waiter")
            self.shadow.states[(seat_id, msg_id)] = state

    def _check_decisions(self, index: int, observation: Mapping[str, JSON]) -> None:
        seen: set[tuple[str, str]] = set()
        for decision in decisions(observation):
            spot = (decision.ledger_id, decision.ask_id)
            if spot in seen:
                self._find("no_duplicate_apply", "ask", index, f"{decision.ask_id} resolved twice")
            seen.add(spot)
            if not decision.by:
                if decision.door == "one_way":
                    self._find("one_way_guard", "unrecorded_channel", index, f"{decision.ask_id} names no channel")
            elif decision.by not in vc.SOCK_ACTORS:
                self._find("one_way_guard", "unknown_channel", index, f"{decision.ask_id} by {decision.by}")
            elif decision.door == "one_way" and decision.by not in vc.DETERMINISTIC_CHANNELS:
                self._find("one_way_guard", "non_deterministic_channel", index, f"{decision.ask_id} by {decision.by}")
