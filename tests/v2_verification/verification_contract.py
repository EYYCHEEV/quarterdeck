import copy
import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Protocol, TypeAlias, TypeGuard

JSON: TypeAlias = "bool | int | float | str | list[JSON] | dict[str, JSON] | None"
Op: TypeAlias = "dict[str, JSON]"

SEED = 20261210
BASE_CLOCK = 1796860800

SEAT_A = "bot-a"
SEAT_B = "bot-b"
SEAT_C = "bot-c"
SEATS = (SEAT_A, SEAT_B, SEAT_C)
MACHINE_DEVBOX = "devbox-s1"
MACHINE_LAPTOP = "m3-max"
MACHINES = (MACHINE_DEVBOX, MACHINE_LAPTOP)
FLEET_MAIN = "main"
FLEET_SIDE = "side"
CAPTAIN = "captain"
ANONYMOUS = "anonymous"
CAPTAIN_REALM = "captain"
MACHINE_PREFIX = "machine:"

ID_PATTERN = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}")
SHA_PATTERN = re.compile(r"[0-9a-f]{64}")
WAKE_LINE = re.compile(r"qd: (0|[1-9][0-9]*) new \((0|[1-9][0-9]*) urgent\)")
FORGED_SENDER = re.compile(r"(?im)^\s*(from|sender|x-qd-sender|reply-to)\s*:")
HTML_START = re.compile(r"\s*(?:<!doctype\s+html|<html[\s>])", re.IGNORECASE)

CHAT_LIMIT = 131072
MEDIA_LIMIT = 20 * 1024 * 1024
SPOOL_LIMIT = 1024 * 1024
INLINE_LIMIT = 65536
REPEAT_CAP = 64 * 1024 * 1024
COMMAND_TTL = 30
SEND_LIMIT = 10
SEND_WINDOW = 60
SNIFF_BYTES = 512

THEMES = ("system", "light", "dark")
MAIN_VIEWS = ("home", "projects", "chats")
OFFER_FIELDS = ("effect", "options", "proof", "risk", "what_changed")
PRIVILEGED_VERBS = frozenset(
    {
        "card_resolve",
        "card_resolve_fence",
        "rank_edit",
        "rank_edit_fence",
        "fetch_proof",
        "hold_resolve",
        "ask_redispatch",
        "ask_unblock_stranded",
    }
)
SPOOL_ALLOWLIST = frozenset({"ask_create"})
DETERMINISTIC_CHANNELS = frozenset({"web", "uplink", "human_tty"})
SOCK_ACTORS = frozenset({"web", "uplink", "human_tty", "commander"})
APPROVE_DECISIONS = ("approve", "approved")
RESUME_DECISIONS = (*APPROVE_DECISIONS, "answer", "resolved", "resume")
CANCEL_DECISIONS = ("deny", "denied", "cancel")
HOLD_DECISIONS = frozenset({*RESUME_DECISIONS, *CANCEL_DECISIONS, "rework", "revise_plan"})
RESULT_STATUS = {
    "applied": 200,
    "ok": 200,
    "noted": 200,
    "hold_superseded": 409,
    "already_resolved": 409,
    "key_conflict": 409,
    "expired": 410,
    "voided": 410,
    "rejected": 403,
}
SETTLED_ANSWERS = frozenset({"applied", "already_resolved"})
RECEIPT_RANK = {"sent": 0, "delivered": 1, "read": 2}
SAFE_LINK_SCHEMES = ("https://", "http://", "mailto:")
OCTETS = "application/octet-stream"
HTML_MIME = "text/html; charset=utf-8"
PLAIN_MIME = "text/plain; charset=utf-8"
RENDER_SAFE_HTML_TYPES = ("text/plain", OCTETS)
PROOF_CSP = (
    "sandbox; default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'; script-src 'none'; "
    "connect-src 'none'; form-action 'none'; frame-ancestors 'self'"
)
SHELL_CSP = "default-src 'self'; frame-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
FRAME_FALLBACK = ("frame-src", "child-src", "default-src")
HTML_MARKERS = (b"<!doctype html", b"<html", b"<script", b"<meta", b"<body", b"<iframe", b"<svg", b"<head")
TEXT_CONTROLS = frozenset(range(32)) - {9, 10, 12, 13}
CRASH_TYPES = (
    ArithmeticError,
    AssertionError,
    AttributeError,
    BufferError,
    EOFError,
    ImportError,
    LookupError,
    MemoryError,
    NameError,
    OSError,
    ReferenceError,
    RuntimeError,
    SyntaxError,
    TypeError,
    ValueError,
)


@dataclass(frozen=True)
class Reply:
    status: int
    code: str
    body: dict[str, JSON] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def accepted(self) -> bool:
        return 200 <= self.status < 300

    def to_json(self) -> dict[str, JSON]:
        headers: dict[str, JSON] = dict(self.headers)
        return {"status": self.status, "code": self.code, "body": self.body, "headers": headers}


class SystemUnderTest(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def parallel(self) -> bool: ...

    def reset(self, seed: int) -> None: ...

    def apply(self, op: Op) -> Reply: ...

    def observe(self) -> dict[str, JSON]: ...

    def close(self) -> None: ...


def reply_from_json(value: JSON) -> Reply:
    record = as_dict(value)
    headers = {name: text for name, text in as_dict(record.get("headers")).items() if isinstance(text, str)}
    return Reply(as_int(record.get("status")), as_str(record.get("code")), as_dict(record.get("body")), headers)


def as_dict(value: JSON) -> dict[str, JSON]:
    return value if isinstance(value, dict) else {}


def as_list(value: JSON) -> list[JSON]:
    return value if isinstance(value, list) else []


def as_str(value: JSON, default: str = "") -> str:
    return value if isinstance(value, str) else default


def is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def as_int(value: JSON, default: int = 0) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def dig(value: JSON, *path: str) -> JSON:
    node = value
    for name in path:
        node = as_dict(node).get(name)
    return node


def jlist(items: Iterable[JSON]) -> list[JSON]:
    return list(items)


def strings(value: JSON) -> list[str]:
    return [item for item in as_list(value) if isinstance(item, str)]


def clone(value: JSON) -> JSON:
    return copy.deepcopy(value)


def canonical_json(value: JSON) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def parse_object(data: bytes) -> dict[str, JSON] | None:
    try:
        parsed: JSON = json.loads(data)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def text_sha256(text: str) -> str:
    return sha256_hex(text.encode("utf-8", "surrogatepass"))


def digest_of(value: JSON) -> str:
    return text_sha256(canonical_json(value))


def offer_hash(card: Mapping[str, JSON]) -> str:
    return digest_of({name: card.get(name) for name in OFFER_FIELDS})


def fleet_digest(document: Mapping[str, JSON]) -> str:
    return digest_of({name: value for name, value in document.items() if name != "digest"})


def global_card_id(ledger_id: str, epoch: int, raw_card_id: str) -> str:
    return f"fleet:{ledger_id}:{epoch}:{raw_card_id}"


def global_ask_key(ledger_id: str, epoch: int, ask_id: str) -> str:
    return f"{ledger_id}:{epoch}:{ask_id}"


def queue_key(entry: Mapping[str, JSON]) -> tuple[tuple[int, ...], str, str]:
    order = tuple(as_int(part) for part in as_list(entry.get("sort")))
    named = as_str(entry.get("askId")) or as_str(entry.get("cardId"))
    return order, named.rsplit(":", 1)[-1], as_str(entry.get("ledgerId"))


def is_privileged(verb: JSON) -> TypeGuard[str]:
    return isinstance(verb, str) and verb in PRIVILEGED_VERBS


def realm_of(seat_id: str) -> str:
    return f"seat:{seat_id}"


def fleet_realm(ledger_id: str) -> str:
    return f"fleet:{ledger_id}"


def actor_of(op: Mapping[str, JSON]) -> str:
    return as_str(op.get("actor"), ANONYMOUS)


def machine_of(actor: str) -> str | None:
    return actor.removeprefix(MACHINE_PREFIX) if actor.startswith(MACHINE_PREFIX) else None


def is_safe_id(value: JSON) -> bool:
    return isinstance(value, str) and ID_PATTERN.fullmatch(value) is not None


def forward_stamp(seat_id: str, message: Mapping[str, JSON]) -> dict[str, JSON]:
    return {
        "seatId": seat_id,
        "messageId": message.get("id"),
        "from": CAPTAIN if message.get("sender") == CAPTAIN else "bot",
        "at": message.get("at"),
        "textSha256": text_sha256(as_str(message.get("text"))),
    }


def content_size(op: Mapping[str, JSON]) -> int | None:
    repeat = op.get("content_repeat")
    if isinstance(repeat, dict):
        unit, count = repeat.get("unit"), repeat.get("count")
        if isinstance(unit, str) and isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            size = len(unit.encode("utf-8", "surrogatepass")) * count
            return size if size <= REPEAT_CAP else None
        return None
    data = content_bytes(op)
    return None if data is None else len(data)


def content_bytes(op: Mapping[str, JSON]) -> bytes | None:
    repeat = op.get("content_repeat")
    if isinstance(repeat, dict):
        size = content_size(op)
        unit, count = repeat.get("unit"), repeat.get("count")
        if size is None or not isinstance(unit, str) or not isinstance(count, int):
            return None
        return unit.encode("utf-8", "surrogatepass") * count
    encoded = op.get("content_hex")
    if isinstance(encoded, str):
        try:
            return bytes.fromhex(encoded)
        except ValueError:
            return None
    text = op.get("content")
    if isinstance(text, str):
        return text.encode("utf-8", "surrogatepass")
    return None


def range_header(span: JSON) -> str | None:
    if span is None:
        return None
    if isinstance(span, str):
        return span
    if isinstance(span, list) and len(span) == 2 and all(is_int(edge) for edge in span):
        return f"bytes={span[0]}-{span[1]}"
    return f"bytes={json.dumps(span)}"


def text_kind(head: bytes) -> str | None:
    if not head or any(octet in TEXT_CONTROLS for octet in head):
        return None
    for cut in range(4):
        try:
            text = head[: len(head) - cut].decode("utf-8")
        except UnicodeDecodeError:
            continue
        return HTML_MIME if HTML_START.match(text.removeprefix("\ufeff")) is not None else PLAIN_MIME
    return None


def sniff_mime(data: bytes) -> str:
    head = data[:SNIFF_BYTES]
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    if head[4:8] == b"ftyp":
        return "video/mp4"
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    return text_kind(head) or OCTETS


def looks_html(data: bytes) -> bool:
    head = data[:4096].lower()
    return any(marker in head for marker in HTML_MARKERS)


def status_code(status: int) -> str:
    return f"http_{status}"


def csp_directives(policy: str) -> dict[str, list[str]]:
    directives: dict[str, list[str]] = {}
    for part in policy.split(";"):
        words = part.split()
        if words:
            directives.setdefault(words[0].lower(), words[1:])
    return directives


INERT_DIRECTIVES = csp_directives(PROOF_CSP)


def frame_sources(policy: str) -> list[str] | None:
    directives = csp_directives(policy)
    return next((directives[name] for name in FRAME_FALLBACK if name in directives), None)


def inert_html_problems(headers: Mapping[str, str]) -> list[str]:
    directives = csp_directives(headers.get("content-security-policy", ""))
    problems = [
        f"missing {name} {' '.join(wanted)}".strip()
        for name, wanted in INERT_DIRECTIVES.items()
        if name not in directives or set(directives[name]) != set(wanted)
    ]
    if headers.get("x-content-type-options", "").lower() != "nosniff":
        problems.append("missing nosniff")
    return problems


def media_problems(headers: Mapping[str, str], data: bytes | None) -> list[str]:
    served = headers.get("content-type", "").split(";")[0].strip().lower()
    problems = [] if headers.get("x-content-type-options", "").lower() == "nosniff" else ["missing nosniff"]
    html_like = data is not None and looks_html(data)
    if served == "text/html" or (html_like and served not in RENDER_SAFE_HTML_TYPES):
        problems.extend(problem for problem in inert_html_problems(headers) if problem not in problems)
    if html_like and served not in ("text/html", *RENDER_SAFE_HTML_TYPES):
        problems.append(f"html bytes served as {served or 'nothing'}")
    return problems


def live_links(text: str) -> list[str]:
    targets = re.findall(r"\[[^\]\n]*\]\(\s*([^)\s]+)[^)]*\)", text)
    return [target for target in targets if target.lower().startswith(SAFE_LINK_SCHEMES)]


def tampered_envelope(envelope: Mapping[str, JSON], tampers: JSON) -> dict[str, JSON] | None:
    if not isinstance(tampers, list):
        return None
    original = as_dict(clone(dict(envelope)))
    changed = as_dict(clone(dict(envelope)))
    for tamper in tampers:
        path = as_str(as_dict(tamper).get("path")).split(".")
        if path[0] not in ("header", "payload", "signature_hex"):
            return None
        node = changed
        for part in path[:-1]:
            inner = node.get(part)
            if not isinstance(inner, dict):
                return None
            node = inner
        node[path[-1]] = clone(as_dict(tamper).get("value"))
    return None if changed == original else changed
