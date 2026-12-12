import json
import os
import pathlib
import socket
import stat
import struct
import time
from collections.abc import Iterable, Mapping

from qd_cli.contracts import canonical_json

TIMEOUT_SECONDS = 5.0
MAX_LINE_BYTES = 1024 * 1024
READ_BYTES = 65536
PEER_FORMAT = "3i"
FAILURES = (OSError, EOFError, ValueError, RecursionError)
PEER_CLOSED = (BrokenPipeError, ConnectionResetError)


def check_socket(path: pathlib.Path) -> None:
    info = os.lstat(path)
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
        raise PermissionError("not a private socket")


def check_peer(connection: socket.socket) -> None:
    option = getattr(socket, "SO_PEERCRED", None)
    if option is None:
        return
    packed = connection.getsockopt(socket.SOL_SOCKET, option, struct.calcsize(PEER_FORMAT))
    _pid, uid, _gid = struct.unpack(PEER_FORMAT, packed)
    if uid != os.geteuid():
        raise PermissionError("peer uid mismatch")


def reject_constant(name: str) -> object:
    raise ValueError(f"{name} is not JSON")


def parse_object(line: bytes) -> dict[str, object]:
    reply = json.loads(line.decode("utf-8"), parse_constant=reject_constant)
    if not isinstance(reply, dict):
        raise ValueError("expected a JSON object")
    return reply


def allow(connection: socket.socket, deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("the peer did not answer in time")
    connection.settimeout(remaining)


def send_body(connection: socket.socket, body: Iterable[bytes], deadline: float) -> None:
    try:
        for chunk in body:
            allow(connection, deadline)
            connection.sendall(chunk)
    except PEER_CLOSED:
        return


def read_line(connection: socket.socket, deadline: float) -> bytes:
    held = bytearray()
    while b"\n" not in held:
        if len(held) > MAX_LINE_BYTES:
            raise ValueError("the JSON line is too long")
        allow(connection, deadline)
        chunk = connection.recv(READ_BYTES)
        if not chunk:
            raise EOFError("incomplete JSON line")
        held += chunk
    line = bytes(held[: held.index(b"\n") + 1])
    if len(line) > MAX_LINE_BYTES:
        raise ValueError("the JSON line is too long")
    return line


def call(
    path: pathlib.Path,
    request: Mapping[str, object],
    body: Iterable[bytes] = (),
    timeout: float = TIMEOUT_SECONDS,
) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    check_socket(path)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        allow(connection, deadline)
        connection.connect(str(path))
        check_peer(connection)
        connection.sendall((canonical_json(dict(request)) + "\n").encode("utf-8"))
        send_body(connection, body, deadline)
        line = read_line(connection, deadline)
    return parse_object(line)
