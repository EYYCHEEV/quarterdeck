import socket
import struct
import sys
from collections.abc import Callable

LINUX_CREDENTIALS = "=iII"
MAC_LOCAL_LEVEL = 0
MAC_LOCAL_PEERCRED = 1
MAC_CREDENTIALS = "=II"
MAC_CREDENTIAL_BYTES = 76

PeerUid = Callable[[socket.socket], int]


def peer_uid(connection: socket.socket) -> int:
    if sys.platform == "linux":
        raw = connection.getsockopt(
            socket.SOL_SOCKET,
            socket.SO_PEERCRED,
            struct.calcsize(LINUX_CREDENTIALS),
        )
        _pid, uid, _gid = struct.unpack(LINUX_CREDENTIALS, raw)
        return int(uid)
    raw = connection.getsockopt(
        MAC_LOCAL_LEVEL, MAC_LOCAL_PEERCRED, MAC_CREDENTIAL_BYTES
    )
    _version, uid = struct.unpack_from(MAC_CREDENTIALS, raw)
    return int(uid)
