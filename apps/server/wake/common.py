import ipaddress
import json
import os
import re
import socket
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlsplit

from notice import Limiter

_journal = Limiter()


def reset_journal(clock=None):
    global _journal
    _journal = Limiter() if clock is None else Limiter(clock)


def journal_tick(output=print):
    _journal.tick(lambda n: output(f"QD_WAKE_FAIL bot=all class=suppressed n={n}"))

BOT = re.compile(r"[a-z][a-z0-9-]{0,27}\Z")
ATTEMPT = re.compile(r"[a-f0-9]{32}\Z")
CLASSES = frozenset({"ok", "timeout", "4xx", "5xx", "refused-address", "refused-url", "tls", "refused-host", "refused-budget", "ledger-reset", "spool-unavailable", "wake-key-mismatch", "wake-key-leftover"})
HOUR = 3600
SPACING = 120
BOT_LIMIT = 30
ACCOUNT_LIMIT = 150
MAIL_GID = 2000
SENDER_PREFIX = "qdw-"
SENDER_USER_LIMIT = 32


class Refused(Exception):
    def __init__(self, category):
        self.category = category if category in CLASSES else "4xx"
        super().__init__(self.category)


def bot_name(value):
    if not isinstance(value, str) or not BOT.fullmatch(value) or len(SENDER_PREFIX + value) > SENDER_USER_LIMIT:
        raise Refused("4xx")
    return value


def emit(bot, category, failure=False, output=print):
    if bot != "all":
        bot_name(bot)
    if category not in CLASSES:
        raise Refused("4xx")
    _journal.send((bot, category), lambda: output(f"QD_WAKE_{'FAIL' if failure else 'SENT'} bot={bot} class={category}"), lambda n: output(f"QD_WAKE_FAIL bot=all class=suppressed n={n}"))


def utc_time(value):
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def timestamp(value):
    if not isinstance(value, str) or len(value) > 40 or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", value):
        raise ValueError
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or "T" not in value:
        raise ValueError
    return parsed.timestamp()


def json_object(raw):
    def unique(pairs):
        result = {}
        for name, value in pairs:
            if name in result:
                raise ValueError
            result[name] = value
        return result
    return json.loads(raw, object_pairs_hook=unique, parse_constant=lambda value: (_ for _ in ()).throw(ValueError()))


@dataclass(frozen=True)
class Endpoint:
    host: str
    target: str


def endpoint(value):
    try:
        if not isinstance(value, str) or not 1 <= len(value) <= 8192:
            raise ValueError
        if any(ord(character) < 33 or ord(character) > 126 for character in value) or "\\" in value or "#" in value:
            raise ValueError
        parsed = urlsplit(value)
        host = parsed.hostname
        if parsed.scheme != "https" or not host or parsed.netloc not in {host, host + ":443"}:
            raise ValueError
        if parsed.username is not None or parsed.password is not None or parsed.port not in {None, 443}:
            raise ValueError
        if host != host.lower() or len(host) > 253 or host.endswith(".") or ":" in host or "%" in host:
            raise ValueError
        labels = host.split(".")
        if not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
            raise ValueError
        if not re.search(r"[a-z]", labels[-1]):
            raise ValueError
        try:
            socket.inet_aton(host)
        except OSError:
            pass
        else:
            raise ValueError
        target = parsed.path or "/"
        if parsed.query:
            target += "?" + parsed.query
        return Endpoint(host, target)
    except (ValueError, TypeError, UnicodeError):
        raise Refused("refused-url") from None


def global_address(value):
    try:
        address = ipaddress.ip_address(value)
        if not address.is_global or address.is_multicast or address.is_unspecified or address.is_reserved:
            raise ValueError
        if address.version == 6:
            if address.ipv4_mapped is not None or address.sixtofour is not None or address.teredo is not None or address.is_site_local:
                raise ValueError
            if address in ipaddress.ip_network("64:ff9b::/96") or address in ipaddress.ip_network("64:ff9b:1::/48") or "%" in str(value):
                raise ValueError
        return address
    except ValueError:
        raise Refused("refused-address") from None


def credential(name, maximum=16384):
    directory = os.environ.get("CREDENTIALS_DIRECTORY", "")
    if not os.path.isabs(directory) or "/" in name or not name:
        raise Refused("4xx")
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o222 or not 0 < metadata.st_size <= maximum:
                raise Refused("4xx")
            with os.fdopen(descriptor, "rb", closefd=False) as source:
                result = source.read(maximum + 1)
            if len(result) > maximum:
                raise Refused("4xx")
            return result
        finally:
            os.close(descriptor)
    finally:
        os.close(directory_fd)


def peer_uid(connection):
    import struct
    return struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]


def socket_listener():
    if os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
        raise Refused("4xx")
    listener = socket.fromfd(3, socket.AF_UNIX, socket.SOCK_STREAM)
    if listener.family != socket.AF_UNIX:
        raise Refused("4xx")
    return listener


@dataclass(frozen=True)
class Wake:
    bot: str
    id: str
    at: str

    def as_dict(self):
        return {"op": "wake", "id": self.id, "at": self.at}


def wake_message(bot, raw):
    value = json_object(raw)
    if not isinstance(value, dict) or set(value) != {"op", "id", "at"} or value["op"] != "wake" or not isinstance(value["id"], str) or not ATTEMPT.fullmatch(value["id"]):
        raise Refused("4xx")
    timestamp(value["at"])
    return Wake(bot_name(bot), value["id"], value["at"])
