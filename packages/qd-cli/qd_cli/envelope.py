import hashlib
import json
import re
from dataclasses import dataclass
from typing import TypeGuard

from qd_cli.contracts import ID_PATTERN, canonical_json, validate_seat_notice

CHAT_FORMAT = "seat-chat/1"
NOTICE_FORMAT = "seat-notice/1"
RECEIPT_FORMAT = "chat-receipt/1"
REPLY_FORMAT = "chat-reply/1"
KIND_CHAT = "captain_chat"
KIND_NOTICE = "fleet_notice"
KIND_RECEIPT = "receipt"
KIND_REPLY = "reply"
STATE_DELIVERED = "delivered"
STATE_READ = "read"
RECEIPT_STATES = frozenset({STATE_DELIVERED, STATE_READ})
CHAT_REQUIRED = frozenset({"format", "id", "kind", "sender", "sent_at_unix", "text"})
CHAT_OPTIONAL = frozenset({"attachments", "forwardedFrom", "quote"})
ORIGIN_KEYS = frozenset({"at", "from", "messageId", "seatId", "textSha256"})
ORIGIN_SENDERS = frozenset({"bot", "captain"})
ORIGIN_SEAT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
ORIGIN_DIGEST = re.compile(r"[0-9a-f]{64}")
MAX_ORIGIN_ID_CHARS = 200
MAX_ORIGIN_AT_CHARS = 40
RECEIPT_KEYS = frozenset({"at_unix", "format", "gen", "id", "kind", "msg_id", "seat_id", "state"})
REPLY_KEYS = frozenset({"answers", "at_unix", "body", "client_id", "format", "gen", "id", "kind", "seat_id"})
LONE_SURROGATE = re.compile("[\ud800-\udfff]")


@dataclass(frozen=True)
class Envelope:
    id: str
    kind: str
    raw: dict[str, object]
    urgent: bool = False
    sender: str = ""
    text: str = ""
    msg_id: str = ""
    state: str = ""
    client_id: str = ""
    answers: tuple[str, ...] = ()
    gen: int = 0
    seat_id: str = ""
    forwarded_from: dict[str, object] | None = None


def is_token(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and ID_PATTERN.fullmatch(value) is not None


def is_int(value: object) -> TypeGuard[int]:
    return type(value) is int


def encodable(value: object) -> bool:
    if isinstance(value, str):
        return value.isascii() or LONE_SURROGATE.search(value) is None
    if isinstance(value, dict):
        return all(encodable(key) and encodable(item) for key, item in value.items())
    if isinstance(value, list):
        return all(encodable(item) for item in value)
    return True


def is_origin(value: object) -> TypeGuard[dict[str, object]]:
    if not isinstance(value, dict) or set(value) != ORIGIN_KEYS:
        return False
    seat_id, message_id, at, digest = value["seatId"], value["messageId"], value["at"], value["textSha256"]
    return (
        isinstance(seat_id, str)
        and ORIGIN_SEAT.fullmatch(seat_id) is not None
        and isinstance(message_id, str)
        and 1 <= len(message_id) <= MAX_ORIGIN_ID_CHARS
        and value["from"] in ORIGIN_SENDERS
        and isinstance(at, str)
        and 1 <= len(at) <= MAX_ORIGIN_AT_CHARS
        and isinstance(digest, str)
        and ORIGIN_DIGEST.fullmatch(digest) is not None
    )


def validate_chat(value: object) -> list[str]:
    if not isinstance(value, dict):
        return ["captain chat envelope is not an object"]
    keys = set(value)
    problems = [f"missing key {key}" for key in sorted(CHAT_REQUIRED - keys)]
    problems += [f"unknown key {key}" for key in sorted(keys - CHAT_REQUIRED - CHAT_OPTIONAL)]
    if problems:
        return problems
    if value["format"] != CHAT_FORMAT or value["kind"] != KIND_CHAT:
        problems.append("format or kind is not seat-chat/1 captain_chat")
    if not is_token(value["id"]):
        problems.append("id is not a safe token")
    if not isinstance(value["sender"], str) or not isinstance(value["text"], str):
        problems.append("sender and text must be strings")
    if not is_int(value["sent_at_unix"]):
        problems.append("sent_at_unix must be an integer")
    if not isinstance(value.get("quote", {}), dict) or not isinstance(value.get("attachments", []), list):
        problems.append("quote must be an object and attachments a list")
    if "forwardedFrom" in value and not is_origin(value["forwardedFrom"]):
        problems.append("forwardedFrom is not the origin of a forwarded message")
    return problems


def validate_receipt(value: object) -> list[str]:
    if not isinstance(value, dict) or set(value) != RECEIPT_KEYS:
        return ["receipt does not have exactly the chat-receipt/1 keys"]
    problems = []
    if value["format"] != RECEIPT_FORMAT or value["kind"] != KIND_RECEIPT:
        problems.append("format or kind is not chat-receipt/1 receipt")
    if value["state"] not in RECEIPT_STATES:
        problems.append("state is not delivered or read")
    if not is_token(value["msg_id"]) or not is_token(value["seat_id"]):
        problems.append("msg_id and seat_id must be safe tokens")
    if value["id"] != f"receipt-{value['state']}-{value['msg_id']}":
        problems.append("id does not name the state and the message")
    if not is_int(value["gen"]) or not is_int(value["at_unix"]):
        problems.append("gen and at_unix must be integers")
    return problems


def validate_reply(value: object) -> list[str]:
    if not isinstance(value, dict) or set(value) != REPLY_KEYS:
        return ["reply does not have exactly the chat-reply/1 keys"]
    problems = []
    if value["format"] != REPLY_FORMAT or value["kind"] != KIND_REPLY:
        problems.append("format or kind is not chat-reply/1 reply")
    answers = value["answers"]
    if not isinstance(answers, list) or not all(is_token(answer) for answer in answers):
        problems.append("answers must be a list of safe tokens")
    if not is_token(value["client_id"]) or not is_token(value["seat_id"]):
        problems.append("client_id and seat_id must be safe tokens")
    if value["id"] != reply_id(str(value["client_id"])):
        problems.append("id does not name the client id")
    if not isinstance(value["body"], str) or not value["body"]:
        problems.append("body must be a non-empty string")
    if not is_int(value["gen"]) or not is_int(value["at_unix"]):
        problems.append("gen and at_unix must be integers")
    return problems


def text_of(raw: dict[str, object], key: str) -> str:
    value = raw.get(key)
    return value if isinstance(value, str) else ""


def int_of(raw: dict[str, object], key: str) -> int:
    value = raw.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def envelope_from(raw: dict[str, object]) -> Envelope | None:
    if not encodable(raw):
        return None
    kind = raw.get("kind")
    identity = text_of(raw, "id")
    if kind == KIND_NOTICE and not validate_seat_notice(raw):
        sender = f"sfleet:{text_of(raw, 'fleet')}"
        return Envelope(
            identity, KIND_NOTICE, raw, urgent=raw["urgent"] is True, sender=sender, text=text_of(raw, "summary")
        )
    if kind == KIND_CHAT and not validate_chat(raw):
        origin = raw.get("forwardedFrom")
        return Envelope(
            identity,
            KIND_CHAT,
            raw,
            urgent=True,
            sender=text_of(raw, "sender"),
            text=text_of(raw, "text"),
            forwarded_from=origin if is_origin(origin) else None,
        )
    if kind == KIND_RECEIPT and not validate_receipt(raw):
        return Envelope(
            identity,
            KIND_RECEIPT,
            raw,
            msg_id=text_of(raw, "msg_id"),
            state=text_of(raw, "state"),
            gen=int_of(raw, "gen"),
            seat_id=text_of(raw, "seat_id"),
        )
    if kind == KIND_REPLY and not validate_reply(raw):
        answers = raw["answers"]
        listed = tuple(answer for answer in answers if isinstance(answer, str)) if isinstance(answers, list) else ()
        return Envelope(
            identity,
            KIND_REPLY,
            raw,
            text=text_of(raw, "body"),
            client_id=text_of(raw, "client_id"),
            answers=listed,
            gen=int_of(raw, "gen"),
            seat_id=text_of(raw, "seat_id"),
        )
    return None


def parse_envelope(data: bytes) -> Envelope | None:
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return envelope_from(raw) if isinstance(raw, dict) else None


def chat_envelope(msg_id: str, sender: str, text: str, sent_at_unix: int) -> dict[str, object]:
    return {
        "format": CHAT_FORMAT,
        "id": msg_id,
        "kind": KIND_CHAT,
        "sender": sender,
        "sent_at_unix": sent_at_unix,
        "text": text,
    }


def notice_envelope(
    msg_id: str,
    summary: str,
    urgent: bool,
    created_at_unix: int,
    fleet: str,
    ask_id: str | None,
    event: str,
    ledger_id: str,
) -> dict[str, object]:
    return {
        "ask_id": ask_id,
        "created_at_unix": created_at_unix,
        "event": event,
        "fleet": fleet,
        "format": NOTICE_FORMAT,
        "id": msg_id,
        "kind": KIND_NOTICE,
        "ledger_id": ledger_id,
        "summary": summary,
        "urgent": urgent,
    }


def receipt_id(state: str, msg_id: str) -> str:
    return f"receipt-{state}-{msg_id}"


def receipt_envelope(state: str, msg_id: str, seat_id: str, gen: int, at_unix: int) -> dict[str, object]:
    return {
        "at_unix": at_unix,
        "format": RECEIPT_FORMAT,
        "gen": gen,
        "id": receipt_id(state, msg_id),
        "kind": KIND_RECEIPT,
        "msg_id": msg_id,
        "seat_id": seat_id,
        "state": state,
    }


def reply_id(client_id: str) -> str:
    return f"reply-{client_id}"


def reply_digest(body: str, seat_id: str) -> str:
    return hashlib.sha256(canonical_json({"body": body, "seat_id": seat_id}).encode("utf-8")).hexdigest()


def reply_envelope(
    body: str,
    client_id: str,
    answers: list[str],
    seat_id: str,
    gen: int,
    at_unix: int,
) -> dict[str, object]:
    return {
        "answers": answers,
        "at_unix": at_unix,
        "body": body,
        "client_id": client_id,
        "format": REPLY_FORMAT,
        "gen": gen,
        "id": reply_id(client_id),
        "kind": KIND_REPLY,
        "seat_id": seat_id,
    }
