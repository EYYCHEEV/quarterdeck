import concurrent.futures
import hashlib
import io
import json
import os
import struct
import sys
import tempfile
import threading
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fleetbridge
import localguard
from fleetdesk import FleetDesk, machine_identity
from localbundle import Bundle
from localchat import ChatDesk
from localevents import EventFeed
from localmedia import BlobStore
from localroutes import LocalApp, Request, Response
from localstore import LocalStore
from seatsock import SeatDesk

SOURCE = Path(__file__).resolve().parent.parent
CONTRACT = SOURCE.parent / "api" / "home-v2" / "contract.json"
PORT = 8123
HOST = f"127.0.0.1:{PORT}"
ORIGIN = f"http://{HOST}"
LEDGER_A = "11111111-1111-4111-8111-111111111111"
LEDGER_B = "22222222-2222-4222-8222-222222222222"
HTML_PAGE = b"<!doctype html><html><body><script>1</script>proof</body></html>"

Json = dict[str, Any]


def contract() -> Json:
    loaded: Json = json.loads(CONTRACT.read_text(encoding="utf-8"))
    return loaded


def _chunk(kind: bytes, data: bytes) -> bytes:
    checksum = zlib.crc32(kind + data)
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)


def png(note: bytes = b"Comment\x00made on example.test") -> bytes:
    header = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0)
    pixels = zlib.compress(b"\x00\x00")
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"tEXt", note)
        + _chunk(b"IDAT", pixels)
        + _chunk(b"IEND", b"")
    )


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def proof(data: bytes, label: str = "check log") -> Json:
    return {
        "kind": "check",
        "label": label,
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
        "verified": True,
    }


def card(
    raw_card_id: str = "card-a42-3",
    rev: int = 3,
    *,
    door: str = "one_way",
    proofs: list[Json] | None = None,
) -> Json:
    offer: Json = {
        "effect": "Deploy the update on example.test",
        "options": [
            {"key": "A", "label": "Approve deploy", "door": door},
            {"key": "B", "label": "Hold", "door": "two_way"},
        ],
        "proof": proofs or [],
        "risk": [
            {
                "axis": "Blast radius",
                "level": 1,
                "source": "LEDGER",
                "detail": "1 file touched",
            }
        ],
        "what_changed": ["Re-ran the checks"],
    }
    offer_hash = hashlib.sha256(fleetbridge.canonical(offer)).hexdigest()
    return {**offer, "raw_card_id": raw_card_id, "rev": rev, "offer_hash": offer_hash}


def ask(
    ask_id: str = "a42",
    *,
    held: Json | None = None,
    waiting_on: str = "captain",
    lifecycle: str = "waiting",
    sort: list[int] | None = None,
    project: str = "workstation",
) -> Json:
    made: Json = {
        "id": ask_id,
        "title": f"Ask {ask_id}",
        "project": project,
        "stage": 4,
        "stage_name": "review",
        "lifecycle": lifecycle,
        "door": "one_way",
        "waiting_on": waiting_on,
        "stage_entered_at": "2026-12-09T20:10:00Z",
        "sort": sort or [1, 1, -2, 1796847000],
    }
    if held is not None:
        made["card"] = held
    return made


def sealed(document: Json) -> Json:
    return {**document, "digest": fleetbridge.digest_of(document)}


def snapshot(
    ledger_id: str = LEDGER_A,
    *,
    epoch: int = 3,
    seq: int = 10,
    fleet: str = "main",
    lifecycle: str = "running",
    grace_until: object = None,
    asks: list[Json] | None = None,
    commander: str = "bot-a",
    waiter: str = "up",
    since: str = "2026-12-09T21:00:00Z",
) -> Json:
    return sealed(
        {
            "format": "fleet/1",
            "ledger_id": ledger_id,
            "epoch": epoch,
            "seq": seq,
            "fleet": fleet,
            "lifecycle": lifecycle,
            "grace_until": grace_until,
            "moved_to": None,
            "commander": {"seat_id": commander, "home": "local"},
            "health": {
                "writer": "up",
                "commander_waiter": waiter,
                "commander_notice": "ok",
                "since": since,
            },
            "asks": [ask(held=card())] if asks is None else asks,
            "closed_recent": [],
        }
    )


def write_projection(sfleet_home: Path, name: str, document: Json) -> Path:
    fleet_dir = sfleet_home / "fleets" / name
    (fleet_dir / "projection").mkdir(mode=0o700, parents=True, exist_ok=True)
    fleet_dir.chmod(0o700)
    staged = fleet_dir / "projection" / "fleet-1.json.new"
    staged.write_text(json.dumps(document), encoding="utf-8")
    staged.replace(fleet_dir / "projection" / "fleet-1.json")
    return fleet_dir


def write_tokens(fleet_dir: Path, document: Json) -> None:
    path = fleet_dir / "projection" / "hold-tokens.json"
    path.write_text(json.dumps(document), encoding="utf-8")


class Transport:
    def __init__(self) -> None:
        self.replies: list[Json | Exception] = []
        self.calls: list[Json] = []

    def __call__(self, _fleet_dir: Path, request: Json) -> Json:
        self.calls.append(request)
        if not self.replies:
            raise fleetbridge.SockFailedError("no reply was planned")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


@dataclass
class Reply:
    status: int
    headers: list[tuple[str, str]]
    body: bytes
    response: Response

    @property
    def json(self) -> Any:
        return json.loads(self.body)

    def header(self, name: str) -> str | None:
        found = localguard.header_values(self.headers, name)
        return found[0] if found else None

    def content(self) -> bytes:
        stream = self.response.stream
        if stream is None:
            return self.body
        return b"".join(stream(threading.Event()))


def forbidden_read(_count: int) -> bytes:
    raise AssertionError("the request body was read")


Result = TypeVar("Result")


def promptly(call: Callable[[], Result], fifo: Path, seconds: float = 5.0) -> Result:
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(call).result(seconds)
    except concurrent.futures.TimeoutError:
        os.close(os.open(fifo, os.O_RDWR | os.O_NONBLOCK))
        raise AssertionError("the call waited on a FIFO") from None
    finally:
        pool.shutdown(wait=True)


class Home:
    def __init__(self, *, read_only: bool = False, bundle: Path | None = None) -> None:
        self._folder = tempfile.TemporaryDirectory()
        self.root = Path(self._folder.name)
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.sfleet = self.root / "sfleet"
        self.clock = Clock()
        self.transport = Transport()
        self._read_only = read_only
        self._bundle = bundle
        self.cookie = ""
        self.csrf = ""
        self.tokens: dict[str, str] = {}
        self._build()

    def _build(self) -> None:
        self.store = LocalStore(self.home, self.clock)
        self.blobs = BlobStore(self.home, self.store)
        self.watcher = fleetbridge.FleetWatcher(self.sfleet, self.clock)
        self.fleet = FleetDesk(
            self.store,
            self.watcher,
            self.blobs,
            machine_identity(self.home),
            transport=self.transport,
            read_only=self._read_only,
            clock=self.clock,
        )
        self.sessions = localguard.Sessions(self.home, self.clock)
        self.feed = EventFeed(self.store, keepalive=0.01)
        self.app = LocalApp(
            store=self.store,
            sessions=self.sessions,
            chat=ChatDesk(self.store, self.watcher.waiters_down, self.watcher.ledger_ids, self.clock),
            fleet=self.fleet,
            blobs=self.blobs,
            feed=self.feed,
            bundle=None if self._bundle is None else Bundle.load(self._bundle),
        )
        self.app.port = PORT
        self.seats = SeatDesk(self.store, self.blobs, self.clock)

    def reopen(self) -> None:
        self.store.close()
        self.cookie = self.csrf = ""
        self._build()

    def close(self) -> None:
        self.store.close()
        self._folder.cleanup()

    def raw(
        self,
        method: str,
        target: str,
        headers: list[tuple[str, str]],
        payload: bytes = b"",
    ) -> Reply:
        request = Request(method, target, tuple(headers), io.BytesIO(payload).read)
        response = self.app.handle(request)
        return Reply(response.status, response.headers, response.body, response)

    def call(
        self,
        method: str,
        target: str,
        body: Json | None = None,
        *,
        headers: dict[str, str | None] | None = None,
        session: bool = True,
        csrf: bool = True,
    ) -> Reply:
        sent = {"Host": HOST}
        payload = b""
        if method not in ("GET", "HEAD"):
            sent["Origin"] = ORIGIN
            sent["Sec-Fetch-Site"] = "same-origin"
        if body is not None:
            full = {**body, "csrf": self.csrf} if csrf and session else body
            payload = json.dumps(full).encode("utf-8")
            sent["Content-Type"] = "application/json"
            sent["Content-Length"] = str(len(payload))
        if session and self.cookie:
            sent["Cookie"] = f"{localguard.SESSION_COOKIE}={self.cookie}"
        for name, value in (headers or {}).items():
            if value is None:
                sent.pop(name, None)
            else:
                sent[name] = value
        return self.raw(method, target, list(sent.items()), payload)

    def login(self) -> Reply:
        token = localguard.mint_bootstrap(self.home, self.clock)
        reply = self.call("POST", "/captain/api/session", {"bootstrap": token}, session=False)
        cookie = reply.header("Set-Cookie") or ""
        self.cookie = cookie.partition(";")[0].partition("=")[2]
        self.csrf = reply.json["csrf"]
        return reply

    def bare(self, request: Json, payload: bytes = b"") -> Json:
        line = json.dumps(request).encode("utf-8") + b"\n"
        return self.seats.handle(line, io.BytesIO(payload).read)

    def seat(self, request: Json, payload: bytes = b"") -> Json:
        seat_id = request.get("seat_id")
        held = self.tokens.get(seat_id) if isinstance(seat_id, str) else None
        reply = self.bare(request if held is None or "token" in request else {**request, "token": held}, payload)
        if isinstance(seat_id, str) and isinstance(reply.get("token"), str):
            self.tokens[seat_id] = reply["token"]
        return reply

    def register(self, seat_id: str = "bot-a", tier: str = "A") -> None:
        reply = self.seat(
            {
                "op": "register",
                "seat_id": seat_id,
                "name": seat_id.title(),
                "kind": "plain",
                "cli_kind": "omp",
                "push_tier": tier,
                "fleet_ledger_id": None,
            }
        )
        if not reply["ok"]:
            raise AssertionError(reply)

    def say(self, seat_id: str, text: str, client_id: str, **extra: Any) -> Json:
        body = {"text": text, "clientId": client_id, **extra}
        reply = self.call("POST", f"/captain/api/chat/{seat_id}/send", body)
        if reply.status != 200:
            raise AssertionError(reply.body)
        sent: Json = reply.json
        return sent

    def receipt(self, seat_id: str, message_id: str, state: str) -> Json:
        return self.seat(
            {
                "format": "chat-receipt/1",
                "kind": "receipt",
                "id": f"receipt-{state}-{message_id}",
                "msg_id": message_id,
                "seat_id": seat_id,
                "state": state,
                "gen": 1,
                "at_unix": int(self.clock()),
            }
        )

    def bot_reply(self, seat_id: str, client_id: str, body: str, answers: list[str], **extra: Any) -> Json:
        return self.seat(
            {
                "format": "chat-reply/1",
                "kind": "reply",
                "id": "reply-" + client_id,
                "seat_id": seat_id,
                "client_id": client_id,
                "body": body,
                "answers": answers,
                "gen": 1,
                "at_unix": int(self.clock()),
                **extra,
            }
        )

    def upload(self, seat_id: str, data: bytes, name: str = "file.bin") -> Json:
        request = {"op": "media", "seat_id": seat_id, "size": len(data), "name": name}
        return self.seat(request, data)

    def keep(self, data: bytes) -> Json:
        headers = [
            ("Host", HOST),
            ("Origin", ORIGIN),
            ("Sec-Fetch-Site", "same-origin"),
            ("Cookie", f"{localguard.SESSION_COOKIE}={self.cookie}"),
            ("Content-Length", str(len(data))),
            ("X-Csrf-Token", self.csrf),
        ]
        reply = self.raw("POST", "/captain/media", headers, data)
        if reply.status != 200:
            raise AssertionError(reply.body)
        kept: Json = reply.json
        return kept
