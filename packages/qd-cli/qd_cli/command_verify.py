from __future__ import annotations

import base64
import contextlib
import ctypes
import hashlib
import os
import re
import sys
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from ctypes import c_char_p, c_int, c_size_t, c_uint, c_ulong, c_void_p
from dataclasses import dataclass
from typing import Any

ALG_COMPOSITE = "mldsa87-ecdsa-p384-sha512"
ALG_ED25519 = "ed25519"
KEYS_FORMAT = "command-keys/2"
KEY_FILE_FORMAT = "command-key/2"
COMMAND_CONTEXT = b"quarterdeck-command/2"
RFC10073_PREFIX = b"CompositeAlgorithmSignatures2025"
RFC10073_LABEL = b"COMPSIG-MLDSA87-ECDSA-P384-SHA512"
MLDSA87_PUB_BYTES = 2592
MLDSA87_SIG_BYTES = 4627
P384_PUB_BYTES = 97
COMPOSITE_PUB_BYTES = 2689
COMPOSITE_SIG_MIN_BYTES = 4635
COMPOSITE_SIG_MAX_BYTES = 4731
ED25519_PUB_BYTES = 32
ED25519_SIG_BYTES = 64
SIGNATURE_BYTES = {
    ALG_COMPOSITE: (COMPOSITE_SIG_MIN_BYTES, COMPOSITE_SIG_MAX_BYTES),
    ALG_ED25519: (ED25519_SIG_BYTES, ED25519_SIG_BYTES),
}
LOWER_HEX = re.compile(r"(?:[0-9a-f]{2})+")
MAX_CONTEXT_BYTES = 255
ECDSA_SIG_MIN_BYTES = COMPOSITE_SIG_MIN_BYTES - MLDSA87_SIG_BYTES
ECDSA_SIG_MAX_BYTES = COMPOSITE_SIG_MAX_BYTES - MLDSA87_SIG_BYTES
P384_ORDER = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFC7634D81F4372DDF581A0DB248B0A77AECEC196ACCC52973
P384_GROUP = b"secp384r1"
P384_DIGEST = b"SHA384"
P384_UNCOMPRESSED = 4
OPENSSL_REQUIRED = "openssl_3_5_required"
SELF_TEST_FAILED = "openssl_self_test_failed"
OPENSSL_MINIMUM = 0x30500000
OPENSSL_LINKED = "OpenSSL 3."
SELECT_PUBLIC_KEY = 0x86
LIBCRYPTO_FALLBACK = "libcrypto.so.3"
LIBCRYPTO_SO = re.compile(r"libcrypto\.so\.3(?:\.[0-9.]+)?")
LIBCRYPTO_DYLIB = re.compile(r"libcrypto\.3(?:\.[0-9.]+)?\.dylib")
FIELD_PRIME = 2**255 - 19
GROUP_ORDER = 2**252 + 27742317777372353535851937790883648493
CURVE_D = -121665 * pow(121666, -1, FIELD_PRIME) % FIELD_PRIME
SQRT_MINUS_ONE = pow(2, (FIELD_PRIME - 1) // 4, FIELD_PRIME)
COFACTOR = 8
BASE_X = 15112221349535400772501151409588531511454012693041857206046113283949847762202
BASE_Y = 46316835694926478169428394003475163141307993866256225615783033603165251855960
SELF_TEST_MESSAGE = b"The quick brown fox jumps over the lazy dog."
SELF_TEST_CONTEXT = b"The lethargic, colorless dog sat beneath the energetic, stationary fox."
SELF_TEST_PUBLIC = (
    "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"
    "6w=="
)
SELF_TEST_SIGNATURE = (
    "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"
    "jppz3JY7jKiCJY3kXvdK28RJWGdqUYmhT44="
)
SELF_TEST_SIGNATURE_WITH_CONTEXT = (
    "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"
    "D6wWt5q68jw2TI1/Bs1Y0aCzQu14D7vey2I="
)

Point = tuple[int, int, int, int]
Push = Callable[[ctypes.CDLL, int], object]
Symbol = tuple[str, Any, tuple[Any, ...]]

IDENTITY: Point = (0, 1, 1, 0)
BASE: Point = (BASE_X, BASE_Y, 1, BASE_X * BASE_Y % FIELD_PRIME)
VERSION_SYMBOLS: tuple[Symbol, ...] = (("OpenSSL_version_num", c_ulong, ()),)
VERIFY_SYMBOLS: tuple[Symbol, ...] = (
    ("ERR_clear_error", None, ()),
    ("EVP_SIGNATURE_fetch", c_void_p, (c_void_p, c_char_p, c_char_p)),
    ("EVP_SIGNATURE_free", None, (c_void_p,)),
    ("OSSL_PARAM_BLD_new", c_void_p, ()),
    ("OSSL_PARAM_BLD_free", None, (c_void_p,)),
    ("OSSL_PARAM_BLD_push_utf8_string", c_int, (c_void_p, c_char_p, c_char_p, c_size_t)),
    ("OSSL_PARAM_BLD_push_octet_string", c_int, (c_void_p, c_char_p, c_char_p, c_size_t)),
    ("OSSL_PARAM_BLD_to_param", c_void_p, (c_void_p,)),
    ("OSSL_PARAM_free", None, (c_void_p,)),
    ("EVP_PKEY_CTX_new_from_name", c_void_p, (c_void_p, c_char_p, c_char_p)),
    ("EVP_PKEY_CTX_new_from_pkey", c_void_p, (c_void_p, c_void_p, c_char_p)),
    ("EVP_PKEY_CTX_free", None, (c_void_p,)),
    ("EVP_PKEY_fromdata_init", c_int, (c_void_p,)),
    ("EVP_PKEY_fromdata", c_int, (c_void_p, ctypes.POINTER(c_void_p), c_int, c_void_p)),
    ("EVP_PKEY_new_raw_public_key_ex", c_void_p, (c_void_p, c_char_p, c_char_p, c_char_p, c_size_t)),
    ("EVP_PKEY_public_check", c_int, (c_void_p,)),
    ("EVP_PKEY_free", None, (c_void_p,)),
    ("EVP_PKEY_verify_message_init", c_int, (c_void_p, c_void_p, c_void_p)),
    ("EVP_PKEY_verify", c_int, (c_void_p, c_char_p, c_size_t, c_char_p, c_size_t)),
    ("EVP_MD_CTX_new", c_void_p, ()),
    ("EVP_MD_CTX_free", None, (c_void_p,)),
    ("EVP_DigestVerifyInit_ex", c_int, (c_void_p, c_void_p, c_char_p, c_void_p, c_char_p, c_void_p, c_void_p)),
    ("EVP_DigestVerify", c_int, (c_void_p, c_char_p, c_size_t, c_char_p, c_size_t)),
)


class OpenSSLRequiredError(RuntimeError):
    pass


class OpenSSLCallError(RuntimeError):
    pass


class KeyReuseError(ValueError):
    pass


@dataclass(frozen=True)
class PinnedKey:
    key_id: str
    alg: str
    public_key: bytes


@dataclass(frozen=True)
class LibCrypto:
    lib: ctypes.CDLL
    mldsa87: int


LOAD_LOCK = threading.Lock()
LOADED: list[LibCrypto | OpenSSLRequiredError] = []


def rfc10073_m_prime(message: bytes, ctx: bytes = COMMAND_CONTEXT) -> bytes:
    if len(ctx) > MAX_CONTEXT_BYTES:
        raise ValueError("ctx is longer than 255 bytes")
    return RFC10073_PREFIX + RFC10073_LABEL + bytes([len(ctx)]) + ctx + hashlib.sha512(message).digest()


def parse_strict_ecdsa_der_sig(der: bytes) -> tuple[int, int] | None:
    if not ECDSA_SIG_MIN_BYTES <= len(der) <= ECDSA_SIG_MAX_BYTES or der[0] != 0x30 or der[1] != len(der) - 2:
        return None
    values = []
    position = 2
    for _ in range(2):
        if position + 2 > len(der) or der[position] != 0x02:
            return None
        body = der[position + 2 : position + 2 + der[position + 1]]
        if not body or len(body) != der[position + 1] or body[0] & 0x80:
            return None
        if len(body) > 1 and body[0] == 0 and not body[1] & 0x80:
            return None
        values.append(int.from_bytes(body, "big"))
        position += 2 + len(body)
    if position != len(der) or not all(0 < value < P384_ORDER for value in values):
        return None
    return values[0], values[1]


def bind(lib: ctypes.CDLL, symbols: Sequence[Symbol]) -> None:
    try:
        for name, restype, argtypes in symbols:
            function = getattr(lib, name)
            function.restype = restype
            function.argtypes = list(argtypes)
    except AttributeError:
        raise OpenSSLRequiredError(OPENSSL_REQUIRED) from None


def expect_one(lib: ctypes.CDLL, rc: object) -> None:
    if rc != 1:
        lib.ERR_clear_error()
        raise OpenSSLCallError


@contextlib.contextmanager
def owned(lib: ctypes.CDLL, handle: int | None, free: Callable[[int], object]) -> Iterator[int]:
    if not handle:
        lib.ERR_clear_error()
        raise OpenSSLCallError
    try:
        yield handle
    finally:
        free(handle)


def octets(name: bytes, value: bytes) -> Push:
    return lambda lib, builder: lib.OSSL_PARAM_BLD_push_octet_string(builder, name, value, len(value))


def text(name: bytes, value: bytes) -> Push:
    return lambda lib, builder: lib.OSSL_PARAM_BLD_push_utf8_string(builder, name, value, 0)


@contextlib.contextmanager
def ossl_params(lib: ctypes.CDLL, pushes: Sequence[Push]) -> Iterator[int]:
    with owned(lib, lib.OSSL_PARAM_BLD_new(), lib.OSSL_PARAM_BLD_free) as builder:
        for push in pushes:
            expect_one(lib, push(lib, builder))
        with owned(lib, lib.OSSL_PARAM_BLD_to_param(builder), lib.OSSL_PARAM_free) as params:
            yield params


@contextlib.contextmanager
def key_from_data(lib: ctypes.CDLL, algorithm: bytes, selection: int, pushes: Sequence[Push]) -> Iterator[int]:
    slot = c_void_p()
    with owned(lib, lib.EVP_PKEY_CTX_new_from_name(None, algorithm, None), lib.EVP_PKEY_CTX_free) as context:
        expect_one(lib, lib.EVP_PKEY_fromdata_init(context))
        with ossl_params(lib, pushes) as params:
            expect_one(lib, lib.EVP_PKEY_fromdata(context, ctypes.byref(slot), selection, params))
    with owned(lib, slot.value, lib.EVP_PKEY_free) as key:
        yield key


@contextlib.contextmanager
def key_operation(lib: ctypes.CDLL, key: int) -> Iterator[int]:
    with owned(lib, lib.EVP_PKEY_CTX_new_from_pkey(None, key, None), lib.EVP_PKEY_CTX_free) as operation:
        yield operation


def public_check(lib: ctypes.CDLL, key: int) -> None:
    with key_operation(lib, key) as operation:
        expect_one(lib, lib.EVP_PKEY_public_check(operation))


@contextlib.contextmanager
def mldsa87_public(lib: ctypes.CDLL, public: bytes) -> Iterator[int]:
    if len(public) != MLDSA87_PUB_BYTES:
        raise OpenSSLCallError
    with key_from_data(lib, b"ML-DSA-87", SELECT_PUBLIC_KEY, (octets(b"pub", public),)) as key:
        yield key


@contextlib.contextmanager
def p384_public(lib: ctypes.CDLL, public: bytes) -> Iterator[int]:
    if len(public) != P384_PUB_BYTES or public[0] != P384_UNCOMPRESSED:
        raise OpenSSLCallError
    with key_from_data(lib, b"EC", SELECT_PUBLIC_KEY, (text(b"group", P384_GROUP), octets(b"pub", public))) as key:
        public_check(lib, key)
        yield key


def digest_verify(lib: ctypes.CDLL, key: int, digest: bytes | None, message: bytes, signature: bytes) -> None:
    with owned(lib, lib.EVP_MD_CTX_new(), lib.EVP_MD_CTX_free) as state:
        expect_one(lib, lib.EVP_DigestVerifyInit_ex(state, None, digest, None, None, key, None))
        expect_one(lib, lib.EVP_DigestVerify(state, signature, len(signature), message, len(message)))


def mldsa87_verify(crypto: LibCrypto, public: bytes, message: bytes, signature: bytes, context: bytes) -> bool:
    if len(signature) != MLDSA87_SIG_BYTES or len(context) > MAX_CONTEXT_BYTES:
        return False
    lib = crypto.lib
    try:
        with mldsa87_public(lib, public) as key, key_operation(lib, key) as operation:
            with ossl_params(lib, (octets(b"context-string", context),)) as params:
                expect_one(lib, lib.EVP_PKEY_verify_message_init(operation, crypto.mldsa87, params))
            expect_one(lib, lib.EVP_PKEY_verify(operation, signature, len(signature), message, len(message)))
    except OpenSSLCallError:
        return False
    return True


def p384_verify(
    crypto: LibCrypto, public: bytes, message: bytes, signature: bytes, digest: bytes = P384_DIGEST
) -> bool:
    if parse_strict_ecdsa_der_sig(signature) is None:
        return False
    try:
        with p384_public(crypto.lib, public) as key:
            digest_verify(crypto.lib, key, digest, message, signature)
    except OpenSSLCallError:
        return False
    return True


def composite_verify(crypto: LibCrypto, public: bytes, message: bytes, signature: bytes, ctx: bytes) -> bool:
    if len(public) != COMPOSITE_PUB_BYTES or len(ctx) > MAX_CONTEXT_BYTES:
        return False
    prime = rfc10073_m_prime(message, ctx)
    return mldsa87_verify(
        crypto, public[:MLDSA87_PUB_BYTES], prime, signature[:MLDSA87_SIG_BYTES], RFC10073_LABEL
    ) and p384_verify(crypto, public[MLDSA87_PUB_BYTES:], prime, signature[MLDSA87_SIG_BYTES:])


def flipped(data: bytes, index: int) -> bytes:
    return data[:index] + bytes([data[index] ^ 1]) + data[index + 1 :]


def self_test(crypto: LibCrypto) -> bool:
    public = base64.b64decode(SELF_TEST_PUBLIC)
    for ctx, encoded in ((b"", SELF_TEST_SIGNATURE), (SELF_TEST_CONTEXT, SELF_TEST_SIGNATURE_WITH_CONTEXT)):
        signature = base64.b64decode(encoded)
        if not composite_verify(crypto, public, SELF_TEST_MESSAGE, signature, ctx):
            return False
        for index in (0, len(signature) - 1):
            if composite_verify(crypto, public, SELF_TEST_MESSAGE, flipped(signature, index), ctx):
                return False
    return True


def dyld_libcrypto() -> str:
    images = ctypes.CDLL(None)
    images._dyld_image_count.restype = c_uint
    images._dyld_image_count.argtypes = []
    images._dyld_get_image_name.restype = c_char_p
    images._dyld_get_image_name.argtypes = [c_uint]
    for index in range(images._dyld_image_count()):
        path = os.fsdecode(images._dyld_get_image_name(index) or b"")
        if LIBCRYPTO_DYLIB.fullmatch(os.path.basename(path)):
            return path
    raise OpenSSLRequiredError(OPENSSL_REQUIRED)


def mapped_libcrypto() -> str:
    with contextlib.suppress(OSError), open("/proc/self/maps", encoding="utf-8", errors="replace") as maps:
        for line in maps:
            path = line.split(None, 5)[-1].rstrip("\n")
            if LIBCRYPTO_SO.fullmatch(os.path.basename(path)):
                return path
    return LIBCRYPTO_FALLBACK


def open_libcrypto() -> LibCrypto:
    import ssl

    if not ssl.OPENSSL_VERSION.startswith(OPENSSL_LINKED):
        raise OpenSSLRequiredError(OPENSSL_REQUIRED)
    try:
        lib = ctypes.CDLL(dyld_libcrypto() if sys.platform == "darwin" else mapped_libcrypto())
    except OSError:
        raise OpenSSLRequiredError(OPENSSL_REQUIRED) from None
    bind(lib, VERSION_SYMBOLS)
    if lib.OpenSSL_version_num() < OPENSSL_MINIMUM:
        raise OpenSSLRequiredError(OPENSSL_REQUIRED)
    bind(lib, VERIFY_SYMBOLS)
    mldsa87 = lib.EVP_SIGNATURE_fetch(None, b"ML-DSA-87", None)
    if not mldsa87:
        lib.ERR_clear_error()
        raise OpenSSLRequiredError(OPENSSL_REQUIRED)
    crypto = LibCrypto(lib, mldsa87)
    passed = False
    try:
        passed = self_test(crypto)
    finally:
        if not passed:
            lib.EVP_SIGNATURE_free(mldsa87)
    if not passed:
        raise OpenSSLRequiredError(SELF_TEST_FAILED)
    return crypto


def load_libcrypto() -> LibCrypto:
    with LOAD_LOCK:
        if not LOADED:
            try:
                LOADED.append(open_libcrypto())
            except OpenSSLRequiredError as refused:
                LOADED.append(refused)
        loaded = LOADED[0]
    if isinstance(loaded, OpenSSLRequiredError):
        raise OpenSSLRequiredError(str(loaded))
    return loaded


def recover_x(y: int, sign: int) -> int | None:
    if y >= FIELD_PRIME:
        return None
    x_squared = (y * y - 1) * pow(CURVE_D * y * y + 1, -1, FIELD_PRIME) % FIELD_PRIME
    if x_squared == 0:
        return None if sign else 0
    x = pow(x_squared, (FIELD_PRIME + 3) // 8, FIELD_PRIME)
    if (x * x - x_squared) % FIELD_PRIME != 0:
        x = x * SQRT_MINUS_ONE % FIELD_PRIME
    if (x * x - x_squared) % FIELD_PRIME != 0:
        return None
    return x if x & 1 == sign else FIELD_PRIME - x


def add(left: Point, right: Point) -> Point:
    a = (left[1] - left[0]) * (right[1] - right[0]) % FIELD_PRIME
    b = (left[1] + left[0]) * (right[1] + right[0]) % FIELD_PRIME
    c = 2 * left[3] * right[3] * CURVE_D % FIELD_PRIME
    d = 2 * left[2] * right[2] % FIELD_PRIME
    e, f, g, h = b - a, d - c, d + c, b + a
    return (e * f % FIELD_PRIME, g * h % FIELD_PRIME, f * g % FIELD_PRIME, e * h % FIELD_PRIME)


def multiply(scalar: int, point: Point) -> Point:
    total = IDENTITY
    while scalar:
        if scalar & 1:
            total = add(total, point)
        point = add(point, point)
        scalar >>= 1
    return total


def same(left: Point, right: Point) -> bool:
    return (left[0] * right[2] - right[0] * left[2]) % FIELD_PRIME == 0 and (
        left[1] * right[2] - right[1] * left[2]
    ) % FIELD_PRIME == 0


def large_order_point(encoded: bytes) -> Point | None:
    packed = int.from_bytes(encoded, "little")
    y = packed & ((1 << 255) - 1)
    x = recover_x(y, packed >> 255)
    if x is None:
        return None
    point = (x, y, 1, x * y % FIELD_PRIME)
    return None if same(multiply(COFACTOR, point), IDENTITY) else point


def ed25519_openssl_verify(lib: ctypes.CDLL, public: bytes, message: bytes, signature: bytes) -> bool:
    try:
        key = lib.EVP_PKEY_new_raw_public_key_ex(None, b"ED25519", None, public, len(public))
        with owned(lib, key, lib.EVP_PKEY_free) as handle:
            digest_verify(lib, handle, None, message, signature)
    except OpenSSLCallError:
        return False
    return True


def ed25519_verify(public: bytes, message: bytes, signature: bytes) -> bool:
    if len(public) != ED25519_PUB_BYTES or len(signature) != ED25519_SIG_BYTES:
        return False
    key, commitment = large_order_point(public), large_order_point(signature[:32])
    response = int.from_bytes(signature[32:], "little")
    if key is None or commitment is None or response >= GROUP_ORDER:
        return False
    try:
        lib = load_libcrypto().lib
    except OpenSSLRequiredError:
        digest = hashlib.sha512(signature[:32] + public + message).digest()
        challenge = int.from_bytes(digest, "little") % GROUP_ORDER
        return same(multiply(response, BASE), add(commitment, multiply(challenge, key)))
    return ed25519_openssl_verify(lib, public, message, signature)


def key_loads(key: contextlib.AbstractContextManager[int]) -> bool:
    try:
        with key:
            return True
    except OpenSSLCallError:
        return False


def validate_public_key(alg: str, public_key: bytes) -> bool:
    if alg == ALG_ED25519:
        return len(public_key) == ED25519_PUB_BYTES and large_order_point(public_key) is not None
    if alg != ALG_COMPOSITE or len(public_key) != COMPOSITE_PUB_BYTES:
        return False
    lib = load_libcrypto().lib
    return key_loads(mldsa87_public(lib, public_key[:MLDSA87_PUB_BYTES])) and key_loads(
        p384_public(lib, public_key[MLDSA87_PUB_BYTES:])
    )


def validate_key_ring(keys: Mapping[str, PinnedKey]) -> None:
    seen: set[bytes] = set()
    for key in keys.values():
        parts = {key.public_key}
        if key.alg == ALG_COMPOSITE:
            parts |= {key.public_key[:MLDSA87_PUB_BYTES], key.public_key[MLDSA87_PUB_BYTES:]}
        if seen & parts:
            raise KeyReuseError("key_reuse")
        seen |= parts


def signature_hex_valid(alg: str, signature_hex: str) -> bool:
    low, high = SIGNATURE_BYTES.get(alg, (1, 0))
    return low <= len(signature_hex) // 2 <= high and LOWER_HEX.fullmatch(signature_hex) is not None


def verify_signature(
    alg: str, public_key: bytes, message: bytes, signature: bytes, *, ctx: bytes = COMMAND_CONTEXT
) -> bool:
    if alg == ALG_COMPOSITE:
        return composite_verify(load_libcrypto(), public_key, message, signature, ctx)
    return alg == ALG_ED25519 and ed25519_verify(public_key, message, signature)
