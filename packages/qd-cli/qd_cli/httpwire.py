import http.client
import ipaddress
import os
import pathlib
import ssl
import stat
import urllib.parse
from collections.abc import Callable, Iterable, Mapping

from qd_cli.wire import WireConfigError

TIMEOUT_SECONDS = 30.0
MAX_KEY_BYTES = 4096
MAX_ANSWER_BYTES = 16 * 1024 * 1024
LINK_ERRORS = (OSError, http.client.HTTPException)

HttpBody = bytes | Iterable[bytes] | None
HttpCall = Callable[[str, str, Mapping[str, str], HttpBody], tuple[int, bytes]]


class Secret:
    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def bearer(self) -> str:
        return f"Bearer {self._value}"

    def __repr__(self) -> str:
        return "Secret(<hidden>)"

    def __str__(self) -> str:
        return "Secret(<hidden>)"

    def __reduce__(self) -> str:
        raise TypeError("a secret cannot be copied out")


def read_secret(path: pathlib.Path) -> Secret:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as error:
        raise WireConfigError(f"the key file cannot be opened ({type(error).__name__})") from error
    try:
        info = os.fstat(descriptor)
        private = stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and not stat.S_IMODE(info.st_mode) & 0o077
        data = os.read(descriptor, MAX_KEY_BYTES + 1) if private else b""
    finally:
        os.close(descriptor)
    text = data.decode("ascii", "replace").strip()
    if not private or not text or len(data) > MAX_KEY_BYTES or any(not 33 <= ord(char) <= 126 for char in text):
        raise WireConfigError("the key file must be a private file that holds exactly one key")
    return Secret(text)


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_origin(url: str) -> urllib.parse.SplitResult:
    parts = urllib.parse.urlsplit(url)
    if parts.username is not None or parts.password is not None or not parts.hostname:
        raise WireConfigError("the URL must name a host and carry no user information")
    if parts.scheme != "https" and not (parts.scheme == "http" and is_loopback(parts.hostname)):
        raise WireConfigError("the URL must be HTTPS, or plain HTTP on a loopback address")
    return parts


def origin_of(url: str) -> tuple[str, str | None, int | None]:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or {"https": 443, "http": 80}.get(parts.scheme)


def selector_of(parts: urllib.parse.SplitResult) -> str:
    return (parts.path or "/") + (f"?{parts.query}" if parts.query else "")


def open_connection(parts: urllib.parse.SplitResult, timeout: float = TIMEOUT_SECONDS) -> http.client.HTTPConnection:
    host = parts.hostname or ""
    if parts.scheme == "https":
        return http.client.HTTPSConnection(host, parts.port, timeout=timeout, context=ssl.create_default_context())
    return http.client.HTTPConnection(host, parts.port, timeout=timeout)


def http_call(method: str, url: str, headers: Mapping[str, str], body: HttpBody) -> tuple[int, bytes]:
    parts = check_origin(url)
    connection = open_connection(parts)
    try:
        connection.request(method, selector_of(parts), body=body, headers=dict(headers))
        answer = connection.getresponse()
        data = answer.read(MAX_ANSWER_BYTES + 1)
    finally:
        connection.close()
    if len(data) > MAX_ANSWER_BYTES:
        raise OSError("the answer was too large")
    return answer.status, data
