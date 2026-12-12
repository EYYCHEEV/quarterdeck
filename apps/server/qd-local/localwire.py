import re
from datetime import UTC, datetime
from typing import Any

FEATURES = (
    "quote",
    "delivered",
    "read",
    "answers",
    "media-range",
    "fleet-ledger",
    "forward",
    "preferences",
)
THEMES = ("system", "light", "dark")
SEAT_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
MESSAGE_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
REQUEST_KEY = re.compile(r"[A-Za-z0-9_-]{8,80}")
LEDGER_ID = re.compile(r"[0-9a-f-]{36}")
ASK_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,28}")
RAW_CARD_ID = re.compile(r"[A-Za-z0-9._-]{1,80}")
CARD_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}")
CONTROL = re.compile(r"[\x00-\x1f\x7f\ud800-\udfff]")
UNSTORABLE = re.compile(r"[\x00\ud800-\udfff]")

Json = dict[str, Any]


class RefusedError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        *,
        extra: Json | None = None,
        headers: list[tuple[str, str]] | None = None,
    ) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.extra = extra or {}
        self.headers = headers or []


def iso(unix: float) -> str:
    return datetime.fromtimestamp(int(unix), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def whole(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def label(value: object, limit: int) -> str | None:
    if not isinstance(value, str) or not 0 < len(value) <= limit:
        return None
    if CONTROL.search(value) is not None:
        return None
    return value


def prose(value: object, limit: int) -> str | None:
    if not isinstance(value, str) or len(value) > limit:
        return None
    if UNSTORABLE.search(value) is not None:
        return None
    return value
