import base64
import hmac
import json
import os
import sqlite3
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from common import utc_time, reset_journal

KEY = b"placeholder-inbound-test-only"
NOW = 1800000000.0


class SafeTest(unittest.TestCase):
    def setUp(self):
        original = socket.socket
        def local_socket(family=socket.AF_INET, *args, **kwargs):
            if family != socket.AF_UNIX:
                raise AssertionError("real network forbidden")
            return original(family, *args, **kwargs)
        for target, replacement in (("socket.socket", local_socket), ("socket.getaddrinfo", self.forbidden), ("socket.create_connection", self.forbidden), ("subprocess.run", self.forbidden), ("subprocess.Popen", self.forbidden)):
            active = patch(target, replacement)
            active.start()
            self.addCleanup(active.stop)
        if not os.environ.get("TMPDIR") or not Path(os.environ["TMPDIR"]).is_dir():
            raise RuntimeError("valid TMPDIR required")
        self.temporary = tempfile.TemporaryDirectory(prefix="qd-wake-test-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.now = [NOW]
        reset_journal(self.clock)

    @staticmethod
    def forbidden(*args, **kwargs):
        raise AssertionError("external boundary not replaced")

    def clock(self):
        return self.now[0]

    def event(self, identity="event-1", bot="bot-a", offset=0, event_type="message-ingest.ham", **fields):
        data = {"to": bot + "@example.invalid", "subject": "placeholder-private-subject", "from": "placeholder-private-sender", "body": "placeholder-private-body"}
        data.update(fields)
        return {"id": identity, "createdAt": utc_time(self.clock() + offset), "type": event_type, "data": data}

    def signed(self, events, raw=None):
        raw = raw if raw is not None else json.dumps({"events": events}, separators=(",", ":")).encode()
        return raw, base64.b64encode(hmac.digest(KEY, raw, "sha256")).decode()


def seed_ledger(path):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists() and not path.is_symlink():
        path.write_text(json.dumps({"version": 1, "blocked_until": 0, "attempts": []}))
        path.chmod(0o600)
    return path


def seed_queue(path):
    from verify.service import Verifier
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists() and not path.is_symlink():
        with sqlite3.connect(path) as connection:
            Verifier.schema(connection)
        path.chmod(0o600)
    return path


def unit_parser(text):
    import configparser
    parser = configparser.ConfigParser(interpolation=None, strict=True)
    parser.optionxform = str
    credentials = []
    rows = []
    for row in text.splitlines():
        if row.startswith("LoadCredential="):
            credentials.append(row.split("=", 1)[1])
        else:
            rows.append(row)
    parser.read_string("\n".join(rows))
    if credentials:
        parser["Service"]["LoadCredential"] = "\n".join(credentials)
    return parser


def verifier_forward(verifier):
    import io
    import os
    from unittest.mock import patch
    from intake.service import frame
    from verify.service import handle
    def forward(raw, signature):
        class Wire:
            def __init__(self):
                self.raw = io.BytesIO(frame(raw, signature))
                self.result = b""
            def settimeout(self, value):
                pass
            def recv(self, count):
                return self.raw.read(count)
            def sendall(self, value):
                self.result += value
        wire = Wire()
        with patch("verify.service.peer_uid", return_value=os.getuid()):
            handle(wire, os.getuid(), verifier)
        return int(wire.result[:3])
    return forward
