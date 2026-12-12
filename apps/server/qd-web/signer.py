import ctypes
import functools
import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from ctypes import POINTER, byref, c_char_p, c_int, c_long, c_size_t, c_ubyte, c_uint, c_void_p
from dataclasses import dataclass
from typing import NoReturn

import command_verify
from command_verify import ALG_COMPOSITE, ALG_ED25519, COMMAND_CONTEXT, RFC10073_LABEL

SIGNING_KEY_FORMAT = "command-signing-key/2"
SIGNING_KEY_FIELDS = frozenset({"format", "alg", "private_key_hex"})
KEY_FILE_BYTES = 2048
KEY_FILE_MODE = 0o400
MLDSA87_SEED_BYTES = 32
ED25519_SEED_BYTES = 32
EVP_PKEY_EC = 408
SELECT_KEYPAIR = 0x87
GROUP_NAME_BYTES = 64
P384_GROUPS = (b"secp384r1", b"P-384")
P384_KEYGEN = (command_verify.text(b"group", command_verify.P384_GROUP),)
RFC5915_P384 = re.compile(rb"\x30(?:[\x00-\x7f]|\x81[\x80-\xff])\x02\x01\x01\x04\x30")
KEY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
REQUEST_KEY = re.compile(r"[A-Za-z0-9_-]{8,80}")
HEX_64 = re.compile(r"[0-9a-f]{64}")
FENCE_KIND = "card_resolve_fence"
FENCE_PREFIX = "fence-"
FENCE_REQUEST_KEY = re.compile(FENCE_PREFIX + REQUEST_KEY.pattern)
FENCED_KINDS = frozenset({"card_resolve", "rank_edit"})
PAYLOAD_KEYS = {
    "card_resolve": frozenset({"ask_id", "raw_card_id", "rev", "offer_hash", "option_key", "note_sha256"}),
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
SIGN_SYMBOLS: tuple[command_verify.Symbol, ...] = (
    ("OSSL_PARAM_BLD_push_int", c_int, (c_void_p, c_char_p, c_int)),
    ("OSSL_PARAM_BLD_push_uint", c_int, (c_void_p, c_char_p, c_uint)),
    ("EVP_PKEY_new_raw_private_key_ex", c_void_p, (c_void_p, c_char_p, c_char_p, c_char_p, c_size_t)),
    ("EVP_PKEY_keygen_init", c_int, (c_void_p,)),
    ("EVP_PKEY_CTX_set_params", c_int, (c_void_p, c_void_p)),
    ("EVP_PKEY_keygen", c_int, (c_void_p, POINTER(c_void_p))),
    ("EVP_PKEY_set_int_param", c_int, (c_void_p, c_char_p, c_int)),
    ("EVP_PKEY_get_utf8_string_param", c_int, (c_void_p, c_char_p, c_char_p, c_size_t, POINTER(c_size_t))),
    ("EVP_PKEY_get_octet_string_param", c_int, (c_void_p, c_char_p, c_char_p, c_size_t, POINTER(c_size_t))),
    ("d2i_PrivateKey", c_void_p, (c_int, POINTER(c_void_p), POINTER(POINTER(c_ubyte)), c_long)),
    ("i2d_PrivateKey", c_int, (c_void_p, POINTER(POINTER(c_ubyte)))),
    ("EVP_PKEY_sign_message_init", c_int, (c_void_p, c_void_p, c_void_p)),
    ("EVP_PKEY_sign", c_int, (c_void_p, c_char_p, POINTER(c_size_t), c_char_p, c_size_t)),
    ("EVP_DigestSignInit_ex", c_int, (c_void_p, c_void_p, c_char_p, c_void_p, c_char_p, c_void_p, c_void_p)),
    ("EVP_DigestSign", c_int, (c_void_p, c_char_p, POINTER(c_size_t), c_char_p, c_size_t)),
    ("OPENSSL_cleanse", None, (c_void_p, c_size_t)),
)


class SignerRefusedError(RuntimeError):
    pass


@functools.cache
def _bound(lib: ctypes.CDLL) -> ctypes.CDLL:
    command_verify.bind(lib, SIGN_SYMBOLS)
    return lib


def libcrypto() -> command_verify.LibCrypto:
    crypto = command_verify.load_libcrypto()
    _bound(crypto.lib)
    return crypto


@contextmanager
def _openssl(refusal: str) -> Iterator[command_verify.LibCrypto]:
    try:
        yield libcrypto()
    except command_verify.OpenSSLRequiredError as required:
        raise SignerRefusedError(str(required)) from None
    except command_verify.OpenSSLCallError:
        raise SignerRefusedError(refusal) from None


def _integer(name: bytes, value: int) -> command_verify.Push:
    return lambda lib, builder: lib.OSSL_PARAM_BLD_push_int(builder, name, value)


def _unsigned(name: bytes, value: int) -> command_verify.Push:
    return lambda lib, builder: lib.OSSL_PARAM_BLD_push_uint(builder, name, value)


def _sized(lib: ctypes.CDLL, call: Callable[[object, int, object], object]) -> bytes:
    size = c_size_t()
    command_verify.expect_one(lib, call(None, 0, byref(size)))
    out = ctypes.create_string_buffer(size.value)
    try:
        command_verify.expect_one(lib, call(out, len(out), byref(size)))
        return out.raw[: size.value]
    finally:
        lib.OPENSSL_cleanse(out, len(out))


def octet_param(lib: ctypes.CDLL, key: int, name: bytes) -> bytes:
    return _sized(lib, lambda out, room, size: lib.EVP_PKEY_get_octet_string_param(key, name, out, room, size))


def _group_name(lib: ctypes.CDLL, key: int) -> bytes:
    name = ctypes.create_string_buffer(GROUP_NAME_BYTES)
    size = c_size_t()
    command_verify.expect_one(lib, lib.EVP_PKEY_get_utf8_string_param(key, b"group", name, len(name), byref(size)))
    return name.raw[: size.value]


@contextmanager
def mldsa87_seed_key(lib: ctypes.CDLL, seed: bytes) -> Iterator[int]:
    if len(seed) != MLDSA87_SEED_BYTES:
        raise command_verify.OpenSSLCallError
    pushes = (command_verify.octets(b"seed", seed),)
    with command_verify.key_from_data(lib, b"ML-DSA-87", SELECT_KEYPAIR, pushes) as key:
        yield key


@contextmanager
def p384_der_key(lib: ctypes.CDLL, der: bytes) -> Iterator[int]:
    if RFC5915_P384.match(der) is None:
        raise command_verify.OpenSSLCallError
    buffer = (c_ubyte * len(der)).from_buffer_copy(der)
    cursor = ctypes.cast(buffer, POINTER(c_ubyte))
    try:
        key = lib.d2i_PrivateKey(EVP_PKEY_EC, None, byref(cursor), len(der))
        consumed = (ctypes.cast(cursor, c_void_p).value or 0) - ctypes.addressof(buffer)
    finally:
        lib.OPENSSL_cleanse(buffer, len(der))
    with command_verify.owned(lib, key, lib.EVP_PKEY_free) as handle:
        if consumed != len(der) or _group_name(lib, handle) not in P384_GROUPS:
            raise command_verify.OpenSSLCallError
        command_verify.public_check(lib, handle)
        yield handle


@contextmanager
def ed25519_seed_key(lib: ctypes.CDLL, seed: bytes) -> Iterator[int]:
    if len(seed) != ED25519_SEED_BYTES:
        raise command_verify.OpenSSLCallError
    key = lib.EVP_PKEY_new_raw_private_key_ex(None, b"ED25519", None, seed, len(seed))
    with command_verify.owned(lib, key, lib.EVP_PKEY_free) as handle:
        yield handle


@contextmanager
def generated_key(lib: ctypes.CDLL, algorithm: bytes, pushes: Sequence[command_verify.Push] = ()) -> Iterator[int]:
    slot = c_void_p()
    named = lib.EVP_PKEY_CTX_new_from_name(None, algorithm, None)
    with command_verify.owned(lib, named, lib.EVP_PKEY_CTX_free) as context:
        command_verify.expect_one(lib, lib.EVP_PKEY_keygen_init(context))
        if pushes:
            with command_verify.ossl_params(lib, pushes) as params:
                command_verify.expect_one(lib, lib.EVP_PKEY_CTX_set_params(context, params))
        command_verify.expect_one(lib, lib.EVP_PKEY_keygen(context, byref(slot)))
    with command_verify.owned(lib, slot.value, lib.EVP_PKEY_free) as key:
        yield key


def ec_private_der(lib: ctypes.CDLL, key: int) -> bytes:
    command_verify.expect_one(lib, lib.EVP_PKEY_set_int_param(key, b"include-public", 0))
    size = int(lib.i2d_PrivateKey(key, None))
    command_verify.expect_one(lib, size > 0)
    buffer = (c_ubyte * size)()
    cursor = ctypes.cast(buffer, POINTER(c_ubyte))
    try:
        command_verify.expect_one(lib, lib.i2d_PrivateKey(key, byref(cursor)) == size)
        return bytes(buffer)
    finally:
        lib.OPENSSL_cleanse(buffer, size)


def mldsa87_sign(
    crypto: command_verify.LibCrypto,
    key: int,
    message: bytes,
    *,
    context: bytes,
    deterministic: bool = False,
    test_entropy: bytes | None = None,
) -> bytes:
    lib = crypto.lib
    pushes = [command_verify.octets(b"context-string", context)]
    if deterministic:
        pushes.append(_integer(b"deterministic", 1))
    if test_entropy is not None:
        pushes.append(command_verify.octets(b"test-entropy", test_entropy))
    with command_verify.key_operation(lib, key) as operation:
        with command_verify.ossl_params(lib, pushes) as params:
            command_verify.expect_one(lib, lib.EVP_PKEY_sign_message_init(operation, crypto.mldsa87, params))
        return _sized(lib, lambda out, _, size: lib.EVP_PKEY_sign(operation, out, size, message, len(message)))


def _digest_sign(
    lib: ctypes.CDLL, key: int, digest: bytes | None, message: bytes, pushes: Sequence[command_verify.Push]
) -> bytes:
    with command_verify.owned(lib, lib.EVP_MD_CTX_new(), lib.EVP_MD_CTX_free) as state:
        with command_verify.ossl_params(lib, pushes) as params:
            command_verify.expect_one(lib, lib.EVP_DigestSignInit_ex(state, None, digest, None, None, key, params))
        return _sized(lib, lambda out, _, size: lib.EVP_DigestSign(state, out, size, message, len(message)))


def p384_sign(lib: ctypes.CDLL, key: int, message: bytes, *, deterministic_rfc6979: bool = False) -> bytes:
    pushes = (_unsigned(b"nonce-type", 1),) if deterministic_rfc6979 else ()
    return _digest_sign(lib, key, command_verify.P384_DIGEST, message, pushes)


@contextmanager
def _composite_keys(lib: ctypes.CDLL, private_key: bytes) -> Iterator[tuple[int, int]]:
    seed, der = private_key[:MLDSA87_SEED_BYTES], private_key[MLDSA87_SEED_BYTES:]
    with mldsa87_seed_key(lib, seed) as mldsa, p384_der_key(lib, der) as ecdsa:
        yield mldsa, ecdsa


def composite_sign(
    crypto: command_verify.LibCrypto,
    private_key: bytes,
    message: bytes,
    *,
    ctx: bytes = COMMAND_CONTEXT,
    deterministic: bool = False,
    test_entropy: bytes | None = None,
    deterministic_rfc6979: bool = False,
) -> bytes:
    prime = command_verify.rfc10073_m_prime(message, ctx)
    with _composite_keys(crypto.lib, private_key) as (mldsa, ecdsa):
        return mldsa87_sign(
            crypto, mldsa, prime, context=RFC10073_LABEL, deterministic=deterministic, test_entropy=test_entropy
        ) + p384_sign(crypto.lib, ecdsa, prime, deterministic_rfc6979=deterministic_rfc6979)


def public_key(private_key: bytes, alg: str = ALG_COMPOSITE) -> bytes:
    with _openssl("signing key is invalid") as crypto:
        lib = crypto.lib
        if alg == ALG_COMPOSITE:
            with _composite_keys(lib, private_key) as (mldsa, ecdsa):
                return octet_param(lib, mldsa, b"pub") + octet_param(lib, ecdsa, b"pub")
        if alg == ALG_ED25519:
            with ed25519_seed_key(lib, private_key) as key:
                return octet_param(lib, key, b"pub")
    raise SignerRefusedError("signing algorithm is unsupported")


def sign(
    private_key: bytes,
    message: bytes,
    *,
    alg: str = ALG_COMPOSITE,
    ctx: bytes = COMMAND_CONTEXT,
    deterministic: bool = False,
    test_entropy: bytes | None = None,
    deterministic_rfc6979: bool = False,
) -> bytes:
    if len(ctx) > command_verify.MAX_CONTEXT_BYTES:
        raise SignerRefusedError("signing context is too long")
    with _openssl("signing key is invalid") as crypto:
        if alg == ALG_COMPOSITE:
            return composite_sign(
                crypto,
                private_key,
                message,
                ctx=ctx,
                deterministic=deterministic,
                test_entropy=test_entropy,
                deterministic_rfc6979=deterministic_rfc6979,
            )
        if alg == ALG_ED25519:
            with ed25519_seed_key(crypto.lib, private_key) as key:
                return _digest_sign(crypto.lib, key, None, message, ())
    raise SignerRefusedError("signing algorithm is unsupported")


def verify(
    public: bytes, message: bytes, signature: bytes, *, alg: str = ALG_COMPOSITE, ctx: bytes = COMMAND_CONTEXT
) -> bool:
    return command_verify.verify_signature(alg, public, message, signature, ctx=ctx)


def generate_keypair(alg: str = ALG_COMPOSITE) -> tuple[bytes, bytes]:
    with _openssl("key generation failed") as crypto:
        lib = crypto.lib
        if alg == ALG_COMPOSITE:
            with generated_key(lib, b"ML-DSA-87") as mldsa, generated_key(lib, b"EC", P384_KEYGEN) as ecdsa:
                private_key = octet_param(lib, mldsa, b"seed") + ec_private_der(lib, ecdsa)
        elif alg == ALG_ED25519:
            with generated_key(lib, b"ED25519") as key:
                private_key = octet_param(lib, key, b"priv")
        else:
            raise SignerRefusedError("signing algorithm is unsupported")
    return private_key, public_key(private_key, alg)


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
        return _is_text(payload["target_request_key"]) and payload["void_if_absent"] is True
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


def verify_command(public: bytes, envelope: Mapping[str, object], *, alg: str = ALG_COMPOSITE) -> bool:
    if set(envelope) != ENVELOPE_KEYS:
        return False
    header = envelope["header"]
    payload = envelope["payload"]
    signature = envelope["signature_hex"]
    if (
        not isinstance(header, dict)
        or not isinstance(payload, dict)
        or not isinstance(signature, str)
        or not command_verify.signature_hex_valid(alg, signature)
        or not _header_valid(header)
        or not _payload_valid(str(header["command_kind"]), payload)
        or header["payload_sha256"] != payload_digest(payload)
    ):
        return False
    message = canonical_json(header).encode("utf-8")
    return verify(public, message, bytes.fromhex(signature), alg=alg)


def _signing_key(content: bytes) -> tuple[bytes, str]:
    try:
        document = json.loads(content.decode("ascii"))
    except (ValueError, RecursionError):
        raise SignerRefusedError("signing key file is malformed") from None
    if not isinstance(document, dict) or set(document) != SIGNING_KEY_FIELDS:
        raise SignerRefusedError("signing key file is malformed")
    alg, encoded = document["alg"], document["private_key_hex"]
    if (
        document["format"] != SIGNING_KEY_FORMAT
        or not isinstance(alg, str)
        or not isinstance(encoded, str)
        or command_verify.LOWER_HEX.fullmatch(encoded) is None
    ):
        raise SignerRefusedError("signing key file is malformed")
    return bytes.fromhex(encoded), alg


class CommandSigner:
    __slots__ = ("_private_key", "alg", "key_id", "public_key_hex")

    def __init__(self, private_key: bytes, key_id: str, alg: str = ALG_COMPOSITE) -> None:
        if KEY_ID.fullmatch(key_id) is None:
            raise SignerRefusedError("signing key id is invalid")
        self.public_key_hex = public_key(private_key, alg).hex()
        self._private_key = bytes(private_key)
        self.key_id = key_id
        self.alg = alg

    @classmethod
    def load(cls, path: str | os.PathLike[str], key_id: str) -> "CommandSigner":
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            raise SignerRefusedError("signing key file is unavailable") from None
        try:
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) != KEY_FILE_MODE
                or metadata.st_nlink != 1
            ):
                raise SignerRefusedError("signing key file is unsafe")
            content = os.read(descriptor, KEY_FILE_BYTES + 1)
        finally:
            os.close(descriptor)
        if len(content) > KEY_FILE_BYTES:
            raise SignerRefusedError("signing key file is malformed")
        private_key, alg = _signing_key(content)
        return cls(private_key, key_id, alg)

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
            raise SignerRefusedError("command payload is invalid")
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
            raise SignerRefusedError("command header is invalid")
        message = canonical_json(header).encode("utf-8")
        return SignedCommand(header, body, sign(self._private_key, message, alg=self.alg).hex())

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
            raise SignerRefusedError("a fence is only signed beside its command")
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
        return f"CommandSigner(key_id={self.key_id!r}, alg={self.alg!r}, <hidden>)"

    __str__ = __repr__

    def __reduce__(self) -> NoReturn:
        raise TypeError("a signing key cannot be copied out")
