import contextlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from localfiles import read_plain
from localwire import RefusedError, whole

BIND_HOST = "127.0.0.1"
SESSION_COOKIE = "qd-local-session"
BOOTSTRAP_FILE = "bootstrap-token"
BOOTSTRAP_SECONDS = 120
BOOTSTRAP_TOKEN = re.compile(r"[0-9a-f]{32}")
SESSION_TOKEN = re.compile(r"[0-9a-f]{64}")
SESSIONS_KEPT = 64
SAFE_METHODS = ("GET", "HEAD")
SAFE_SITES = ("same-origin", "none")

Headers = Iterable[tuple[str, str]]


class BindRefusedError(ValueError):
    pass


@dataclass(frozen=True)
class Session:
    cookie: str
    csrf: str


def check_bind(host: object) -> str:
    if host != BIND_HOST:
        raise BindRefusedError("qd-local listens on 127.0.0.1 only")
    return BIND_HOST


def header_values(headers: Headers, name: str) -> list[str]:
    wanted = name.lower()
    return [value for key, value in headers if key.lower() == wanted]


def check_host(headers: Headers, port: int) -> str:
    hosts = header_values(headers, "host")
    if len(hosts) != 1 or hosts[0] not in (f"127.0.0.1:{port}", f"localhost:{port}"):
        raise RefusedError(421, "misdirected")
    return hosts[0]


def check_fetch(method: str, headers: Headers, host: str) -> None:
    expected = ["http://" + host]
    origins = header_values(headers, "origin")
    sites = header_values(headers, "sec-fetch-site")
    if method in SAFE_METHODS:
        if origins and origins != expected:
            raise RefusedError(403, "forbidden")
        if len(sites) > 1 or (sites and sites[0] not in SAFE_SITES):
            raise RefusedError(403, "forbidden")
        return
    if origins != expected or sites != ["same-origin"]:
        raise RefusedError(403, "forbidden")


def same(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def mint_bootstrap(home: Path, clock: Callable[[], float] = time.time) -> str:
    path = home / BOOTSTRAP_FILE
    token = secrets.token_hex(16)
    record = json.dumps({"token": token, "created_at": int(clock())})
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(record)
    return token


def session_cookie(session: Session) -> str:
    return f"{SESSION_COOKIE}={session.cookie}; HttpOnly; SameSite=Strict; Path=/"


class Sessions:
    def __init__(self, home: Path, clock: Callable[[], float] = time.time) -> None:
        self._path = home / BOOTSTRAP_FILE
        self._clock = clock
        self._lock = threading.Lock()
        self._held: list[Session] = []

    def _offered(self) -> str | None:
        try:
            record = json.loads(read_plain(self._path, 256, private=True))
        except (OSError, ValueError):
            return None
        if not isinstance(record, dict):
            return None
        token, created = record.get("token"), whole(record.get("created_at"))
        if not isinstance(token, str) or created is None:
            return None
        if not 0 <= self._clock() - created <= BOOTSTRAP_SECONDS:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self._path)
            return None
        return token

    def exchange(self, candidate: object) -> Session | None:
        if not isinstance(candidate, str):
            return None
        if BOOTSTRAP_TOKEN.fullmatch(candidate) is None:
            return None
        with self._lock:
            offered = self._offered()
            if offered is None or not same(offered, candidate):
                return None
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self._path)
            session = Session(secrets.token_hex(32), secrets.token_hex(32))
            self._held.append(session)
            del self._held[:-SESSIONS_KEPT]
            return session

    def find(self, headers: Headers) -> Session | None:
        offered = [
            pair.strip().partition("=")[2]
            for value in header_values(headers, "cookie")
            for pair in value.split(";")
            if pair.strip().partition("=")[0] == SESSION_COOKIE
        ]
        if len(offered) != 1 or SESSION_TOKEN.fullmatch(offered[0]) is None:
            return None
        with self._lock:
            held = list(self._held)
        found = None
        for session in held:
            if same(session.cookie, offered[0]):
                found = session
        return found

    @staticmethod
    def csrf_ok(session: Session, candidate: object) -> bool:
        return isinstance(candidate, str) and same(session.csrf, candidate)
