import hashlib
import json
import pathlib
import re
from collections.abc import Callable, Mapping
from typing import Any, TypeGuard

from qd_cli import command_verify

Check = Callable[[object], bool]
Shape = Mapping[str, Check]
Document = dict[str, Any]

CONTRACT_FILES = (
    "answer-receipt-1.json",
    "card-2.json",
    "card-resolve-1.json",
    "chat-receipt-1.json",
    "fleet-1.json",
    "queue-sort-vectors.json",
    "seat-dir-1.json",
    "seat-notice-1.json",
)
SUMS_NAME = "SHA256SUMS"
CONTRACTS_RELATIVE = pathlib.PurePosixPath("apps/server/api/contracts-v1")
ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@+=-]{0,127}")
RECEIPT_ID_PATTERN = re.compile(r"receipt-(?:delivered|read)-[A-Za-z0-9][A-Za-z0-9._:@+=-]{0,127}")
SUMS_LINE = re.compile(r"([0-9a-f]{64})  ([A-Za-z0-9][A-Za-z0-9._-]*)")
HEX_64 = re.compile(r"[0-9a-f]{64}")
HOLD_TOKEN_MARK = "hold_token"
NOT_CANONICAL = "not one canonical JSON object and a newline"
SIGNED_CONTEXT = command_verify.COMMAND_CONTEXT.decode("ascii")
LOCAL_ONLY = "<local-only>"
SIGNED_MESSAGE = "canonical JSON of header"
MINIMUM_QUEUE_VECTORS = 12
RISK_AXES = ("Blast radius", "Behavior", "Undo", "Evidence", "Sensitivity", "Novelty", "Dependencies")
RISK_SOURCES = ("LEDGER", "CLAIMED")
DOORS = ("two_way", "one_way")
COMMAND_KINDS = ("card_resolve", "rank_edit", "fetch_proof", "card_resolve_fence")
ANSWER_STATES = (
    "pending",
    "applied",
    "superseded",
    "already_resolved",
    "expired",
    "voided",
    "rejected",
    "unknown",
    "unverifiable",
)
TERMINAL_ANSWER_STATES = ("applied", "superseded", "already_resolved", "expired", "voided", "rejected")
RECEIPT_STATES = ("delivered", "read")
SEAT_DIR_ENTRIES = {
    "arm_failed": "file",
    "beat": "file",
    "gen": "file",
    "grace": "file",
    "journal": "file",
    "outbox": "dir",
    "owner": "file",
    "spool": "dir",
    "waiter.lock": "lock",
}


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def default_contracts_dir() -> pathlib.Path:
    here = pathlib.Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / CONTRACTS_RELATIVE
        if candidate.is_dir():
            return candidate
    return here.parent / CONTRACTS_RELATIVE


def _digest(value: object) -> str:
    return sha256_hex(canonical_json(value).encode("utf-8"))


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_str(value: object) -> TypeGuard[str]:
    return isinstance(value, str)


def _is_bool(value: object) -> bool:
    return isinstance(value, bool)


def _is_true(value: object) -> bool:
    return value is True


def _is_list(value: object) -> bool:
    return isinstance(value, list)


def _is_time(value: object) -> bool:
    return value is None or _is_int(value) or _is_str(value)


def _is_sort(value: object) -> bool:
    return isinstance(value, list) and len(value) == 4 and all(_is_int(item) for item in value)


def _matches(pattern: re.Pattern[str]) -> Check:
    return lambda value: isinstance(value, str) and pattern.fullmatch(value) is not None


def _one_of(*allowed: str) -> Check:
    return lambda value: isinstance(value, str) and value in allowed


def _equals(expected: object) -> Check:
    return lambda value: value == expected


def _nullable(check: Check) -> Check:
    return lambda value: value is None or check(value)


def _list_of(check: Check) -> Check:
    return lambda value: isinstance(value, list) and all(check(item) for item in value)


def _shape_problems(label: str, value: object, shape: Shape) -> list[str]:
    if not isinstance(value, dict):
        return [f"{label}: not an object"]
    names = {str(name) for name in value}
    problems = [f"{label}: missing key {name}" for name in sorted(shape.keys() - names)]
    problems += [f"{label}: unexpected key {name}" for name in sorted(names - shape.keys())]
    problems += [
        f"{label}: bad value for {name}"
        for name, accepts in shape.items()
        if name in value and not accepts(value[name])
    ]
    return problems


def _shaped(shape: Shape) -> Check:
    return lambda value: not _shape_problems("", value, shape)


def _one_per_shape(shapes: tuple[Shape, ...]) -> Check:
    def accepts(value: object) -> bool:
        return (
            isinstance(value, list)
            and len(value) == len(shapes)
            and all(not _shape_problems("", item, shape) for item, shape in zip(value, shapes, strict=True))
        )

    return accepts


RISK_ROW_SHAPE: Shape = {"axis": _is_str, "detail": _is_str, "level": _is_int, "source": _one_of(*RISK_SOURCES)}


def _is_risk(value: object) -> bool:
    return (
        isinstance(value, list)
        and all(not _shape_problems("", row, RISK_ROW_SHAPE) for row in value)
        and [row["axis"] for row in value] == list(RISK_AXES)
    )


def _is_chat_receipt(state: str) -> Check:
    shape: Shape = {
        "at_unix": _is_int,
        "format": _one_of("chat-receipt/1"),
        "gen": _is_int,
        "id": _matches(RECEIPT_ID_PATTERN),
        "kind": _one_of("receipt"),
        "msg_id": _matches(ID_PATTERN),
        "seat_id": _is_str,
        "state": _one_of(state),
    }

    def accepts(value: object) -> bool:
        return (
            isinstance(value, dict)
            and not _shape_problems("", value, shape)
            and value["id"] == f"receipt-{state}-{value['msg_id']}"
        )

    return accepts


def _answer_receipt(state: str, detail: Shape) -> Check:
    return _shaped(
        {
            "answer_state": _one_of(state),
            "ask_id": _is_str,
            "command_kind": _one_of(*COMMAND_KINDS),
            "detail": _shaped(detail),
            "epoch": _is_int,
            "ledger_id": _is_str,
            "raw_card_id": _is_str,
            "recorded_at_unix": _is_int,
            "request_key": _is_str,
        }
    )


SEAT_NOTICE_SHAPE: Shape = {
    "ask_id": _nullable(_is_str),
    "created_at_unix": _is_int,
    "event": _is_str,
    "fleet": _is_str,
    "format": _one_of("seat-notice/1"),
    "id": _matches(ID_PATTERN),
    "kind": _one_of("fleet_notice"),
    "ledger_id": _is_str,
    "summary": _is_str,
    "urgent": _is_bool,
}
SEAT_DIR_SHAPE: Shape = {
    "entries": _equals(SEAT_DIR_ENTRIES),
    "format": _one_of("seat-dir/1"),
    "mode_dir": _one_of("0700"),
    "mode_file": _one_of("0600"),
}
PROOF_SHAPE: Shape = {
    "bytes": _is_int,
    "kind": _is_str,
    "label": _is_str,
    "sha256": _matches(HEX_64),
    "verified": _is_bool,
}
OFFER_KEYS = ("effect", "options", "proof", "risk", "what_changed")
FLEET_CARD_SHAPE: Shape = {
    "effect": _is_str,
    "offer_hash": _matches(HEX_64),
    "options": _list_of(_shaped({"door": _one_of(*DOORS), "key": _is_str, "label": _is_str})),
    "proof": _list_of(_shaped(PROOF_SHAPE)),
    "raw_card_id": _is_str,
    "rev": _is_int,
    "risk": _is_risk,
    "what_changed": _list_of(_is_str),
}
FLEET_ASK_SHAPE: Shape = {
    "card": _shaped(FLEET_CARD_SHAPE),
    "door": _one_of(*DOORS),
    "id": _is_str,
    "lifecycle": _one_of("waiting", "active", "stalled", "done"),
    "project": _is_str,
    "sort": _is_sort,
    "stage": _is_int,
    "stage_entered_at": _is_str,
    "stage_name": _is_str,
    "title": _is_str,
    "waiting_on": _one_of("captain", "commander", "worker", "none"),
}
FLEET_SHAPE: Shape = {
    "asks": _list_of(_shaped(FLEET_ASK_SHAPE)),
    "closed_recent": _is_list,
    "commander": _shaped({"home": _one_of("hosted", "local"), "seat_id": _is_str}),
    "digest": _matches(HEX_64),
    "epoch": _is_int,
    "fleet": _is_str,
    "format": _one_of("fleet/1"),
    "grace_until": _is_time,
    "health": _shaped(
        {
            "commander_notice": _one_of("ok", "failing"),
            "commander_waiter": _one_of("up", "down", "unconfirmed"),
            "since": _is_str,
            "writer": _one_of("up", "down"),
        }
    ),
    "ledger_id": _is_str,
    "lifecycle": _one_of("running", "paused", "restarting", "down", "moved"),
    "moved_to": _nullable(_shaped({"epoch": _is_int, "machine_uid": _is_str})),
    "seq": _is_int,
}
APPLIED_REPLY: Shape = {"result": _one_of("applied")}
SUPERSEDED_REPLY: Shape = {"current_rev": _is_int, "result": _one_of("hold_superseded")}
RESOLVED_REPLY: Shape = {"at": _is_str, "by": _is_str, "option": _is_str, "result": _one_of("already_resolved")}
VOIDED_REPLY: Shape = {"result": _one_of("voided")}
RESOLVE_REPLIES = (
    APPLIED_REPLY,
    SUPERSEDED_REPLY,
    RESOLVED_REPLY,
    {"result": _one_of("key_conflict")},
    {"result": _one_of("expired")},
    VOIDED_REPLY,
)
FENCE_REPLIES = (APPLIED_REPLY, SUPERSEDED_REPLY, RESOLVED_REPLY, VOIDED_REPLY)
CARD_RESOLVE_SHAPE: Shape = {
    "fence": _shaped(
        {
            "replies": _one_per_shape(FENCE_REPLIES),
            "request": _shaped(
                {
                    "op": _one_of("card_resolve_fence"),
                    "target_request_key": _is_str,
                    "void_if_absent": _is_true,
                }
            ),
        }
    ),
    "format": _one_of("card-resolve/1"),
    "replies": _one_per_shape(RESOLVE_REPLIES),
    "request": _shaped(
        {
            "ask_id": _is_str,
            "epoch": _is_int,
            "expected_offer_hash": _matches(HEX_64),
            "expected_rev": _is_int,
            "ledger_id": _is_str,
            "local_hold_token": _one_of(LOCAL_ONLY),
            "note_sha256": _matches(HEX_64),
            "op": _one_of("card_resolve"),
            "option_key": _is_str,
            "raw_card_id": _is_str,
            "request_key": _is_str,
        }
    ),
    "signed": _shaped(
        {
            "header": _shaped(
                {
                    "command_kind": _one_of(*COMMAND_KINDS),
                    "epoch": _is_int,
                    "expires_at_unix": _nullable(_is_int),
                    "key_id": _is_str,
                    "ledger_id": _is_str,
                    "machine_uid": _is_str,
                    "payload_sha256": _matches(HEX_64),
                    "request_key": _is_str,
                }
            ),
            "alg": _one_of(command_verify.ALG_COMPOSITE, command_verify.ALG_ED25519),
            "context": _one_of(SIGNED_CONTEXT),
            "key_source": _is_str,
            "message": _one_of(SIGNED_MESSAGE),
            "payload": _shaped(
                {
                    "ask_id": _is_str,
                    "note_sha256": _matches(HEX_64),
                    "offer_hash": _matches(HEX_64),
                    "option_key": _is_str,
                    "raw_card_id": _is_str,
                    "rev": _is_int,
                }
            ),
            "public_key_hex": _matches(command_verify.LOWER_HEX),
            "signature_hex": _matches(command_verify.LOWER_HEX),
        }
    ),
}
QUEUE_SHAPE: Shape = {
    "expected_order": _list_of(_list_of(_is_str)),
    "format": _one_of("queue-sort-vectors/1"),
    "rule": _is_str,
    "vectors": _list_of(_shaped({"ask_id": _is_str, "ledger_id": _is_str, "sort": _is_sort})),
}
CARD_SHAPE: Shape = {
    "answerStates": _equals(list(ANSWER_STATES)),
    "fleetCard": _shaped(
        {
            "answerState": _one_of(*ANSWER_STATES),
            "epoch": _is_int,
            "id": _is_str,
            "offerHash": _matches(HEX_64),
            "origin": _shaped(
                {
                    "askId": _is_str,
                    "commander": _is_str,
                    "fleet": _is_str,
                    "ledgerId": _is_str,
                    "machineLabel": _is_str,
                    "machineUid": _is_str,
                    "rawCardId": _is_str,
                }
            ),
            "proof": _list_of(_shaped(PROOF_SHAPE)),
            "rev": _is_int,
            "risk": _is_risk,
            "sort": _is_sort,
        }
    ),
    "format": _one_of("card/2"),
    "seatCard": _shaped(
        {
            "answerState": _one_of(*ANSWER_STATES),
            "id": _matches(ID_PATTERN),
            "seatId": _is_str,
            "sentAt": _is_int,
            "sort": _is_sort,
        }
    ),
}
ANSWER_RECEIPT_SHAPE: Shape = {
    "format": _one_of("answer-receipt/1"),
    "samples": _shaped(
        {
            "already_resolved": _answer_receipt("already_resolved", {"at": _is_str, "by": _is_str, "option": _is_str}),
            "applied": _answer_receipt("applied", {}),
            "superseded": _answer_receipt("superseded", {"current_rev": _is_int}),
            "voided": _answer_receipt("voided", {}),
        }
    ),
    "terminal_states": _equals(list(TERMINAL_ANSWER_STATES)),
}
CHAT_RECEIPT_SHAPE: Shape = {
    "delivered": _is_chat_receipt("delivered"),
    "format": _one_of("chat-receipt/1"),
    "read": _is_chat_receipt("read"),
    "states": _equals(list(RECEIPT_STATES)),
}
SHAPES: Mapping[str, Shape] = {
    "answer-receipt-1.json": ANSWER_RECEIPT_SHAPE,
    "card-2.json": CARD_SHAPE,
    "card-resolve-1.json": CARD_RESOLVE_SHAPE,
    "chat-receipt-1.json": CHAT_RECEIPT_SHAPE,
    "fleet-1.json": FLEET_SHAPE,
    "queue-sort-vectors.json": QUEUE_SHAPE,
    "seat-dir-1.json": SEAT_DIR_SHAPE,
    "seat-notice-1.json": SEAT_NOTICE_SHAPE,
}


def validate_seat_notice(value: object) -> list[str]:
    return _shape_problems("seat-notice/1", value, SEAT_NOTICE_SHAPE)


def contract_problems(name: str, value: object) -> list[str]:
    return _shape_problems(name, value, SHAPES[name])


def queue_order(vectors: list[Document]) -> list[list[str]]:
    ordered = sorted(vectors, key=lambda entry: (entry["sort"], entry["ask_id"], entry["ledger_id"]))
    return [[entry["ask_id"], entry["ledger_id"]] for entry in ordered]


def _mentions(value: object, mark: str) -> bool:
    if isinstance(value, str):
        return mark in value.lower()
    if isinstance(value, dict):
        return any(_mentions(name, mark) or _mentions(item, mark) for name, item in value.items())
    return isinstance(value, list) and any(_mentions(item, mark) for item in value)


def _fleet_problems(fleet: Document) -> list[str]:
    problems = []
    if fleet["digest"] != _digest({name: item for name, item in fleet.items() if name != "digest"}):
        problems.append("fleet-1.json: digest does not match the snapshot")
    for ask in fleet["asks"]:
        card = ask["card"]
        if card["offer_hash"] != _digest({name: card[name] for name in OFFER_KEYS}):
            problems.append(f"fleet-1.json: offer_hash of {card['raw_card_id']} does not match the offer")
    return problems


def _flipped(data: bytes) -> bytes:
    return bytes([data[0] ^ 1]) + data[1:]


def _signature_problem(signed: Document) -> str | None:
    alg, signature_hex = signed["alg"], signed["signature_hex"]
    public_key = bytes.fromhex(signed["public_key_hex"])
    message = canonical_json(signed["header"]).encode("utf-8")
    try:
        if not command_verify.validate_public_key(alg, public_key):
            return "signature does not verify"
        if not command_verify.signature_hex_valid(alg, signature_hex):
            return "signature does not verify"
        signature = bytes.fromhex(signature_hex)
        if not command_verify.verify_signature(alg, public_key, message, signature):
            return "signature does not verify"
        if command_verify.verify_signature(
            alg, public_key, _flipped(message), signature
        ) or command_verify.verify_signature(alg, public_key, message, _flipped(signature)):
            return "a flipped bit still verifies"
    except command_verify.OpenSSLRequiredError as required:
        return f"signature cannot be checked here ({required})"
    return None


def _card_resolve_problems(resolve: Document) -> list[str]:
    problems = []
    request, signed = resolve["request"], resolve["signed"]
    header, payload = signed["header"], signed["payload"]
    if header["payload_sha256"] != _digest(payload):
        problems.append("card-resolve-1.json: payload_sha256 does not match the payload")
    unsigned = _signature_problem(signed)
    if unsigned is not None:
        problems.append(f"card-resolve-1.json: {unsigned}")
    requested = [request[name] for name in ("request_key", "ledger_id", "epoch", "expected_rev", "expected_offer_hash")]
    requested += [request[name] for name in ("ask_id", "raw_card_id", "option_key", "note_sha256")]
    vouched = [header[name] for name in ("request_key", "ledger_id", "epoch")]
    vouched += [payload[name] for name in ("rev", "offer_hash", "ask_id", "raw_card_id", "option_key", "note_sha256")]
    if requested != vouched or resolve["fence"]["request"]["target_request_key"] != request["request_key"]:
        problems.append("card-resolve-1.json: request, fence and signed vector disagree")
    return problems


def _queue_problems(queue: Document) -> list[str]:
    problems = []
    vectors = queue["vectors"]
    if len(vectors) < MINIMUM_QUEUE_VECTORS:
        problems.append(f"queue-sort-vectors.json: fewer than {MINIMUM_QUEUE_VECTORS} vectors")
    if len({(entry["ask_id"], entry["ledger_id"]) for entry in vectors}) != len(vectors):
        problems.append("queue-sort-vectors.json: repeated ask_id and ledger_id pair")
    if queue["expected_order"] != queue_order(vectors):
        problems.append("queue-sort-vectors.json: expected_order is not the sorted order of vectors")
    return problems


def _card_problems(cards: Document) -> list[str]:
    problems = []
    fleet_card, seat_card = cards["fleetCard"], cards["seatCard"]
    origin = fleet_card["origin"]
    if fleet_card["id"] != f"fleet:{origin['ledgerId']}:{fleet_card['epoch']}:{origin['rawCardId']}":
        problems.append("card-2.json: fleetCard id is not fleet:<ledger_id>:<epoch>:<raw_card_id>")
    if seat_card["sort"] != [1, 1, 0, seat_card["sentAt"]]:
        problems.append("card-2.json: seatCard sort is not [1,1,0,sent_at]")
    return problems


def _binding_problems(fleet: Document, resolve: Document) -> list[str]:
    request = resolve["request"]
    wanted = [request[name] for name in ("ask_id", "raw_card_id", "expected_rev", "expected_offer_hash")]
    offered = [
        [ask["id"], *(ask["card"][name] for name in ("raw_card_id", "rev", "offer_hash"))] for ask in fleet["asks"]
    ]
    if [request["ledger_id"], request["epoch"]] != [fleet["ledger_id"], fleet["epoch"]] or wanted not in offered:
        return ["card-resolve-1.json: request does not match a card offered in fleet-1.json"]
    return []


DEEP_CHECKS: Mapping[str, Callable[[Document], list[str]]] = {
    "card-2.json": _card_problems,
    "card-resolve-1.json": _card_resolve_problems,
    "fleet-1.json": _fleet_problems,
    "queue-sort-vectors.json": _queue_problems,
}


def _read_document(path: pathlib.Path) -> Document | str:
    try:
        data = path.read_bytes()
        value = json.loads(data.decode("utf-8"))
        canonical = data == (canonical_json(value) + "\n").encode("utf-8")
    except OSError:
        return "missing or unreadable"
    except ValueError:
        return NOT_CANONICAL
    if not canonical or not isinstance(value, dict):
        return NOT_CANONICAL
    return value


def verify_checksums(directory: pathlib.Path) -> list[str]:
    try:
        lines = (directory / SUMS_NAME).read_bytes().decode("utf-8").split("\n")
    except (OSError, ValueError):
        return [f"{SUMS_NAME}: missing or unreadable"]
    problems = []
    if lines.pop():
        problems.append(f"{SUMS_NAME}: last line has no newline")
    listed: dict[str, str] = {}
    for number, line in enumerate(lines, 1):
        match = SUMS_LINE.fullmatch(line)
        if match is None or match[2] in listed:
            problems.append(f"{SUMS_NAME}: line {number} is malformed or repeated")
        else:
            listed[match[2]] = match[1]
    if list(listed) != sorted(listed):
        problems.append(f"{SUMS_NAME}: names are not sorted")
    for name, expected in listed.items():
        try:
            actual = sha256_hex((directory / name).read_bytes())
        except OSError:
            problems.append(f"{name}: listed in {SUMS_NAME} but missing")
            continue
        if actual != expected:
            problems.append(f"{name}: sha256 does not match {SUMS_NAME}")
    present = {path.name for path in directory.glob("*.json")}
    problems += [f"{name}: present but not listed in {SUMS_NAME}" for name in sorted(present - listed.keys())]
    problems += [f"{name}: required but not listed in {SUMS_NAME}" for name in CONTRACT_FILES if name not in listed]
    return problems


def verify_golden(directory: pathlib.Path) -> list[str]:
    problems = []
    documents: dict[str, Document] = {}
    for name in CONTRACT_FILES:
        loaded = _read_document(directory / name)
        if isinstance(loaded, str):
            problems.append(f"{name}: {loaded}")
            continue
        documents[name] = loaded
        found = contract_problems(name, loaded)
        if name == "fleet-1.json" and _mentions(loaded, HOLD_TOKEN_MARK):
            found.append(f"{name}: contains a hold token")
        if not found and name in DEEP_CHECKS:
            found = DEEP_CHECKS[name](loaded)
        problems += found
    if not problems:
        problems = _binding_problems(documents["fleet-1.json"], documents["card-resolve-1.json"])
    return problems


def verify_contracts(directory: pathlib.Path) -> list[str]:
    return verify_checksums(directory) + verify_golden(directory)
