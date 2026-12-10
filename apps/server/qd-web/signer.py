import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from typing import NoReturn

FIELD_PRIME = 2**255 - 19
GROUP_ORDER = 2**252 + 27742317777372353535851937790883648493
CURVE_D = -121665 * pow(121666, -1, FIELD_PRIME) % FIELD_PRIME
SQRT_MINUS_ONE = pow(2, (FIELD_PRIME - 1) // 4, FIELD_PRIME)
BASE_Y = 4 * pow(5, -1, FIELD_PRIME) % FIELD_PRIME
SCALAR_BITS = 256
SEED_BYTES = 32
SEED_LINE = re.compile(rb"[0-9a-f]{64}\n")
KEY_FILE_MODE = 0o400
KEY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
REQUEST_KEY = re.compile(r"[A-Za-z0-9_-]{8,80}")
HEX_64 = re.compile(r"[0-9a-f]{64}")
HEX_128 = re.compile(r"[0-9a-f]{128}")
FENCE_KIND = "card_resolve_fence"
FENCE_PREFIX = "fence-"
FENCE_REQUEST_KEY = re.compile(FENCE_PREFIX + REQUEST_KEY.pattern)
FENCED_KINDS = frozenset({"card_resolve", "rank_edit"})
PAYLOAD_KEYS = {
    "card_resolve": frozenset(
        {"ask_id", "raw_card_id", "rev", "offer_hash", "option_key", "note_sha256"}
    ),
    "rank_edit": frozenset({"ask_id", "captain_rank"}),
    "fetch_proof": frozenset({"ask_id", "proof_sha256"}),
    FENCE_KIND: frozenset({"target_request_key", "void_if_absent"}),
}
COMMAND_KINDS = tuple(PAYLOAD_KEYS)
HEADER_KEYS = frozenset(
    {
        "key_id",
        "command_kind",
        "machine_uid",
        "ledger_id",
        "epoch",
        "request_key",
        "expires_at_unix",
        "payload_sha256",
    }
)
ENVELOPE_KEYS = frozenset({"header", "payload", "signature_hex"})

Point = tuple[int, int, int, int]

IDENTITY: Point = (0, 1, 1, 0)


class SignerRefused(RuntimeError):
    pass


def _recover_x(y: int, sign: int) -> int | None:
    if y >= FIELD_PRIME:
        return None
    numerator = (y * y - 1) % FIELD_PRIME
    denominator = (CURVE_D * y * y + 1) % FIELD_PRIME
    x_squared = numerator * pow(denominator, -1, FIELD_PRIME) % FIELD_PRIME
    if x_squared == 0:
        return None if sign else 0
    x = pow(x_squared, (FIELD_PRIME + 3) // 8, FIELD_PRIME)
    if (x * x - x_squared) % FIELD_PRIME != 0:
        x = x * SQRT_MINUS_ONE % FIELD_PRIME
    if (x * x - x_squared) % FIELD_PRIME != 0:
        return None
    return x if x & 1 == sign else FIELD_PRIME - x


def _base_point() -> Point:
    x = _recover_x(BASE_Y, 0)
    if x is None:
        raise SignerRefused("curve base point is invalid")
    return (x, BASE_Y, 1, x * BASE_Y % FIELD_PRIME)


def _add(left: Point, right: Point) -> Point:
    a = (left[1] - left[0]) * (right[1] - right[0]) % FIELD_PRIME
    b = (left[1] + left[0]) * (right[1] + right[0]) % FIELD_PRIME
    c = 2 * left[3] * right[3] * CURVE_D % FIELD_PRIME
    d = 2 * left[2] * right[2] % FIELD_PRIME
    e, f, g, h = b - a, d - c, d + c, b + a
    return (
        e * f % FIELD_PRIME,
        g * h % FIELD_PRIME,
        f * g % FIELD_PRIME,
        e * h % FIELD_PRIME,
    )


def _multiply(scalar: int, point: Point) -> Point:
    total = IDENTITY
    for bit in reversed(range(SCALAR_BITS)):
        total = _add(total, total)
        added = _add(total, point)
        total = added if (scalar >> bit) & 1 else total
    return total


def _same(left: Point, right: Point) -> bool:
    return (left[0] * right[2] - right[0] * left[2]) % FIELD_PRIME == 0 and (
        left[1] * right[2] - right[1] * left[2]
    ) % FIELD_PRIME == 0


def _encode(point: Point) -> bytes:
    inverse = pow(point[2], -1, FIELD_PRIME)
    x = point[0] * inverse % FIELD_PRIME
    y = point[1] * inverse % FIELD_PRIME
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def _decode(encoded: bytes) -> Point | None:
    packed = int.from_bytes(encoded, "little")
    y = packed & ((1 << 255) - 1)
    x = _recover_x(y, packed >> 255)
    return None if x is None else (x, y, 1, x * y % FIELD_PRIME)


BASE = _base_point()


def _expand(seed: bytes) -> tuple[int, bytes]:
    if len(seed) != SEED_BYTES:
        raise SignerRefused("signing seed must be 32 bytes")
    digest = hashlib.sha512(seed).digest()
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    return scalar, digest[32:]


def _reduced(*parts: bytes) -> int:
    digest = hashlib.sha512(b"".join(parts)).digest()
    return int.from_bytes(digest, "little") % GROUP_ORDER


def public_key(seed: bytes) -> bytes:
    scalar, _ = _expand(seed)
    return _encode(_multiply(scalar, BASE))


def sign(seed: bytes, message: bytes) -> bytes:
    scalar, prefix = _expand(seed)
    public = _encode(_multiply(scalar, BASE))
    nonce = _reduced(prefix, message)
    commitment = _encode(_multiply(nonce, BASE))
    challenge = _reduced(commitment, public, message)
    response = (nonce + challenge * scalar) % GROUP_ORDER
    return commitment + response.to_bytes(32, "little")


def verify(public: bytes, message: bytes, signature: bytes) -> bool:
    if len(public) != 32 or len(signature) != 64:
        return False
    key_point = _decode(public)
    commitment = _decode(signature[:32])
    response = int.from_bytes(signature[32:], "little")
    if key_point is None or commitment is None or response >= GROUP_ORDER:
        return False
    challenge = _reduced(signature[:32], public, message)
    return _same(
        _multiply(response, BASE),
        _add(commitment, _multiply(challenge, key_point)),
    )


def canonical_json(value: object) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def payload_digest(payload: Mapping[str, object]) -> str:
    return sha256_hex(canonical_json(dict(payload)).encode("utf-8"))


def fence_request_key(target_request_key: str) -> str:
    return FENCE_PREFIX + target_request_key


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_text(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _payload_valid(kind: str, payload: Mapping[str, object]) -> bool:
    if set(payload) != PAYLOAD_KEYS[kind]:
        return False
    if kind == FENCE_KIND:
        return (
            _is_text(payload["target_request_key"])
            and payload["void_if_absent"] is True
        )
    if not _is_text(payload["ask_id"]):
        return False
    if kind == "rank_edit":
        return _is_int(payload["captain_rank"])
    if kind == "fetch_proof":
        proof = payload["proof_sha256"]
        return isinstance(proof, str) and HEX_64.fullmatch(proof) is not None
    note = payload["note_sha256"]
    offer = payload["offer_hash"]
    return (
        _is_text(payload["raw_card_id"])
        and _is_text(payload["option_key"])
        and _is_int(payload["rev"])
        and isinstance(offer, str)
        and HEX_64.fullmatch(offer) is not None
        and isinstance(note, str)
        and HEX_64.fullmatch(note) is not None
    )


def _header_valid(header: Mapping[str, object]) -> bool:
    if set(header) != HEADER_KEYS:
        return False
    kind = header["command_kind"]
    key_id = header["key_id"]
    request_key = header["request_key"]
    expires = header["expires_at_unix"]
    digest = header["payload_sha256"]
    if not isinstance(kind, str) or kind not in PAYLOAD_KEYS:
        return False
    fence = kind == FENCE_KIND
    expiry_valid = expires is None if fence else _is_int(expires)
    key_pattern = FENCE_REQUEST_KEY if fence else REQUEST_KEY
    return (
        isinstance(key_id, str)
        and KEY_ID.fullmatch(key_id) is not None
        and _is_text(header["machine_uid"])
        and _is_text(header["ledger_id"])
        and _is_int(header["epoch"])
        and isinstance(request_key, str)
        and key_pattern.fullmatch(request_key) is not None
        and expiry_valid
        and isinstance(digest, str)
        and HEX_64.fullmatch(digest) is not None
    )


@dataclass(frozen=True)
class SignedCommand:
    header: dict[str, object]
    payload: dict[str, object]
    signature_hex: str

    @property
    def kind(self) -> str:
        return str(self.header["command_kind"])

    @property
    def request_key(self) -> str:
        return str(self.header["request_key"])

    def envelope(self) -> dict[str, object]:
        return {
            "header": dict(self.header),
            "payload": dict(self.payload),
            "signature_hex": self.signature_hex,
        }


def verify_command(public: bytes, envelope: Mapping[str, object]) -> bool:
    if set(envelope) != ENVELOPE_KEYS:
        return False
    header = envelope["header"]
    payload = envelope["payload"]
    signature = envelope["signature_hex"]
    if (
        not isinstance(header, dict)
        or not isinstance(payload, dict)
        or not isinstance(signature, str)
        or HEX_128.fullmatch(signature) is None
        or not _header_valid(header)
        or not _payload_valid(str(header["command_kind"]), payload)
        or header["payload_sha256"] != payload_digest(payload)
    ):
        return False
    message = canonical_json(header).encode("utf-8")
    return verify(public, message, bytes.fromhex(signature))


class CommandSigner:
    __slots__ = ("_seed", "key_id", "public_key_hex")

    def __init__(self, seed: bytes, key_id: str) -> None:
        if KEY_ID.fullmatch(key_id) is None:
            raise SignerRefused("signing key id is invalid")
        self.public_key_hex = public_key(seed).hex()
        self._seed = bytes(seed)
        self.key_id = key_id

    @classmethod
    def load(cls, path: str | os.PathLike[str], key_id: str) -> "CommandSigner":
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            raise SignerRefused("signing key file is unavailable") from None
        try:
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) != KEY_FILE_MODE
                or metadata.st_nlink != 1
            ):
                raise SignerRefused("signing key file is unsafe")
            content = os.read(descriptor, 2 * SEED_BYTES + 2)
        finally:
            os.close(descriptor)
        if SEED_LINE.fullmatch(content) is None:
            raise SignerRefused("signing key file is malformed")
        return cls(bytes.fromhex(content[:-1].decode("ascii")), key_id)

    def _signed(
        self,
        kind: str,
        machine_uid: str,
        ledger_id: str,
        epoch: int,
        request_key: str,
        expires_at_unix: int | None,
        payload: Mapping[str, object],
    ) -> SignedCommand:
        body = dict(payload)
        if kind not in PAYLOAD_KEYS or not _payload_valid(kind, body):
            raise SignerRefused("command payload is invalid")
        header: dict[str, object] = {
            "key_id": self.key_id,
            "command_kind": kind,
            "machine_uid": machine_uid,
            "ledger_id": ledger_id,
            "epoch": epoch,
            "request_key": request_key,
            "expires_at_unix": expires_at_unix,
            "payload_sha256": payload_digest(body),
        }
        if not _header_valid(header):
            raise SignerRefused("command header is invalid")
        message = canonical_json(header).encode("utf-8")
        return SignedCommand(header, body, sign(self._seed, message).hex())

    def sign_pair(
        self,
        kind: str,
        *,
        machine_uid: str,
        ledger_id: str,
        epoch: int,
        request_key: str,
        expires_at_unix: int,
        payload: Mapping[str, object],
    ) -> tuple[SignedCommand, SignedCommand | None]:
        if kind == FENCE_KIND:
            raise SignerRefused("a fence is only signed beside its command")
        primary = self._signed(
            kind,
            machine_uid,
            ledger_id,
            epoch,
            request_key,
            expires_at_unix,
            payload,
        )
        if kind not in FENCED_KINDS:
            return primary, None
        fence = self._signed(
            FENCE_KIND,
            machine_uid,
            ledger_id,
            epoch,
            fence_request_key(request_key),
            None,
            {"target_request_key": request_key, "void_if_absent": True},
        )
        return primary, fence

    def __repr__(self) -> str:
        return f"CommandSigner(key_id={self.key_id!r}, <hidden>)"

    __str__ = __repr__

    def __reduce__(self) -> NoReturn:
        raise TypeError("a signing key cannot be copied out")
