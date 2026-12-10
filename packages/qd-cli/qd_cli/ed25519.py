import hashlib

FIELD_PRIME = 2**255 - 19
GROUP_ORDER = 2**252 + 27742317777372353535851937790883648493
CURVE_D = -121665 * pow(121666, -1, FIELD_PRIME) % FIELD_PRIME
SQRT_MINUS_ONE = pow(2, (FIELD_PRIME - 1) // 4, FIELD_PRIME)

Point = tuple[int, int, int, int]

IDENTITY: Point = (0, 1, 1, 0)
COFACTOR = 8


def _recover_x(y: int, sign: int) -> int | None:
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


def _decode(encoded: bytes) -> Point | None:
    packed = int.from_bytes(encoded, "little")
    y = packed & ((1 << 255) - 1)
    x = _recover_x(y, packed >> 255)
    return None if x is None else (x, y, 1, x * y % FIELD_PRIME)


def _add(left: Point, right: Point) -> Point:
    a = (left[1] - left[0]) * (right[1] - right[0]) % FIELD_PRIME
    b = (left[1] + left[0]) * (right[1] + right[0]) % FIELD_PRIME
    c = 2 * left[3] * right[3] * CURVE_D % FIELD_PRIME
    d = 2 * left[2] * right[2] % FIELD_PRIME
    e, f, g, h = b - a, d - c, d + c, b + a
    return (e * f % FIELD_PRIME, g * h % FIELD_PRIME, f * g % FIELD_PRIME, e * h % FIELD_PRIME)


def _multiply(scalar: int, point: Point) -> Point:
    total = IDENTITY
    while scalar:
        if scalar & 1:
            total = _add(total, point)
        point = _add(point, point)
        scalar >>= 1
    return total


def _same(left: Point, right: Point) -> bool:
    return (left[0] * right[2] - right[0] * left[2]) % FIELD_PRIME == 0 and (
        left[1] * right[2] - right[1] * left[2]
    ) % FIELD_PRIME == 0


BASE_X = 15112221349535400772501151409588531511454012693041857206046113283949847762202
BASE_Y = 46316835694926478169428394003475163141307993866256225615783033603165251855960
BASE: Point = (BASE_X, BASE_Y, 1, BASE_X * BASE_Y % FIELD_PRIME)


def verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    if len(public_key) != 32 or len(signature) != 64:
        return False
    key_point = _decode(public_key)
    commitment = _decode(signature[:32])
    response = int.from_bytes(signature[32:], "little")
    if key_point is None or commitment is None or response >= GROUP_ORDER:
        return False
    if _same(_multiply(COFACTOR, key_point), IDENTITY):
        return False
    digest = hashlib.sha512(signature[:32] + public_key + message).digest()
    challenge = int.from_bytes(digest, "little") % GROUP_ORDER
    return _same(_multiply(response, BASE), _add(commitment, _multiply(challenge, key_point)))
