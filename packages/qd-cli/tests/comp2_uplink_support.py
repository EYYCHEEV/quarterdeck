import contextlib
import hashlib
import http.server
import importlib
import json
import os
import pathlib
import queue
import re
import socket
import sqlite3
import sys
import threading
import urllib.parse
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any, TypeVar
from unittest import mock

from qd_cli.command_verify import ALG_COMPOSITE, ALG_ED25519, KEY_FILE_FORMAT, KEYS_FORMAT
from qd_cli.contracts import canonical_json
from qd_cli.fsutil import sha256_hex
from qd_cli.media_upload import MediaFacts
from qd_cli.uplink import (
    CARD_RESOLVE,
    FENCE,
    FLEET_FILE,
    HOLD_TOKENS_FILE,
    KEY_MODE,
    KEY_SUFFIX,
    KEYS_FILE,
    LEDGER_FILE,
    PROJECTION_DIR,
    SOCKET_NAME,
    LinkDownError,
    ServerRefusedError,
)

EPOCH = 1_796_847_000
LEDGER_A = "00000000-0000-4000-8000-00000000000a"
LEDGER_B = "00000000-0000-4000-8000-00000000000b"
MACHINE = "machine-host-a"
KEY_ID = "qd-web-test-1"
SEAT = "bot-a"
OFFER_KEYS = ("effect", "options", "proof", "risk", "what_changed")
RECEIPT_FORMAT = "request-receipt/1"
SERVER_NONCE = re.compile(r"[A-Za-z0-9_-]{8,80}")
SNAPSHOT_BODY = frozenset({"session_nonce", "snapshot"})
FLAT_FIELDS = {"rev": "expected_rev", "offer_hash": "expected_offer_hash"}
ENVELOPE_KEYS = frozenset({"header", "payload", "signature_hex"})
DIRECT_PLAN = b'{"expiresIn":0,"headers":{},"mode":"direct","url":null}'
END = object()
LEDGER_TABLES = (
    "PRAGMA journal_mode=WAL;"
    "CREATE TABLE asks (id TEXT PRIMARY KEY, proof_path TEXT, proof_sha256 TEXT, hold_token TEXT);"
    "CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, ask_id TEXT, kind TEXT, payload_json TEXT NOT NULL);"
)
Result = TypeVar("Result")


def promptly(action: Callable[[], Result], timeout: float = 5.0) -> Result:
    finished: queue.Queue[Result] = queue.Queue()
    threading.Thread(target=lambda: finished.put(action()), daemon=True).start()
    try:
        return finished.get(timeout=timeout)
    except queue.Empty:
        raise AssertionError("the call blocked or failed") from None


QD_WEB = pathlib.Path(__file__).resolve().parents[3] / "apps" / "server" / "qd-web"
P384_DER_HEAD = bytes.fromhex("303e0201010430")
P384_DER_TAIL = bytes.fromhex("a00706052b81040022")

with mock.patch.object(sys, "path", [str(QD_WEB), *sys.path]):
    hosted_signer: Any = importlib.import_module("signer")


def private_key(label: bytes, alg: str) -> bytes:
    seed = hashlib.sha256(label).digest()
    if alg == ALG_ED25519:
        return seed
    return seed + P384_DER_HEAD + hashlib.sha384(label).digest() + P384_DER_TAIL


def write_pin(path: pathlib.Path, document: Mapping[str, object], mode: int = KEY_MODE) -> pathlib.Path:
    if path.exists():
        path.chmod(0o644)
    path.write_text(canonical_json(dict(document)) + "\n", encoding="utf-8")
    path.chmod(mode)
    return path


def pin_ring(directory: pathlib.Path, entries: Iterable[Mapping[str, object]], mode: int = KEY_MODE) -> pathlib.Path:
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o755)
    return write_pin(directory / KEYS_FILE, {"format": KEYS_FORMAT, "keys": [dict(entry) for entry in entries]}, mode)


class Signer:
    def __init__(self, label: bytes = b"comp2 uplink test signer", alg: str = ALG_COMPOSITE) -> None:
        self.alg = alg
        self.private = private_key(label, alg)
        self.public: bytes = hosted_signer.public_key(self.private, alg)

    def sign(self, message: bytes) -> bytes:
        signature: bytes = hosted_signer.sign(self.private, message, alg=self.alg)
        return signature

    def entry(self, key_id: str = KEY_ID) -> dict[str, object]:
        return {"alg": self.alg, "key_id": key_id, "public_key": self.public.hex()}

    def pin(self, directory: pathlib.Path, key_id: str = KEY_ID, mode: int = KEY_MODE) -> pathlib.Path:
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o755)
        return write_pin(directory / f"{key_id}{KEY_SUFFIX}", {"format": KEY_FILE_FORMAT, **self.entry(key_id)}, mode)

    def command(
        self,
        kind: str,
        payload: dict[str, object],
        request_key: str,
        ledger_id: str = LEDGER_A,
        epoch: int = 3,
        expires_at_unix: int | None = EPOCH + 30,
        machine_uid: str = MACHINE,
        key_id: str = KEY_ID,
    ) -> dict[str, object]:
        header = {
            "command_kind": kind,
            "epoch": epoch,
            "expires_at_unix": expires_at_unix,
            "key_id": key_id,
            "ledger_id": ledger_id,
            "machine_uid": machine_uid,
            "payload_sha256": sha256_hex(canonical_json(payload).encode("utf-8")),
            "request_key": request_key,
        }
        return self.envelope(header, payload)

    def envelope(self, header: dict[str, object], payload: dict[str, object]) -> dict[str, object]:
        signature = self.sign(canonical_json(header).encode("utf-8"))
        return {"header": header, "payload": payload, "signature_hex": signature.hex()}


def proof_entry(data: bytes, label: str = "pytest 99/99") -> dict[str, object]:
    return {"bytes": len(data), "kind": "check", "label": label, "sha256": sha256_hex(data), "verified": True}


def fleet_card(raw_card_id: str, rev: int, proofs: Iterable[dict[str, object]] = ()) -> dict[str, object]:
    offer: dict[str, object] = {
        "effect": "Deploy the prep script update on host-a",
        "options": [{"door": "one_way", "key": "A", "label": "Approve deploy"}],
        "proof": list(proofs),
        "risk": [],
        "what_changed": [f"Revision {rev}"],
    }
    offer_hash = sha256_hex(canonical_json({name: offer[name] for name in OFFER_KEYS}).encode("utf-8"))
    return {**offer, "offer_hash": offer_hash, "raw_card_id": raw_card_id, "rev": rev}


def digested(document: Mapping[str, object]) -> dict[str, object]:
    plain = {name: item for name, item in document.items() if name != "digest"}
    return {**plain, "digest": sha256_hex(canonical_json(plain).encode("utf-8"))}


def fleet_document(
    ledger_id: str = LEDGER_A,
    epoch: int = 3,
    seq: int = 10,
    fleet: str = "main",
    rev: int = 3,
    proofs: Iterable[dict[str, object]] = (),
    lifecycle: str = "running",
) -> dict[str, object]:
    ask = {
        "card": fleet_card(f"card-a42-{rev}", rev, proofs),
        "door": "one_way",
        "id": "a42",
        "lifecycle": "waiting",
        "project": "workstation",
        "sort": [1, 1, -2, EPOCH],
        "stage": 4,
        "stage_entered_at": "2026-12-09T20:10:00Z",
        "stage_name": "review",
        "title": "Fix the prep script group permission check",
        "waiting_on": "captain",
    }
    return digested(
        {
            "asks": [ask],
            "closed_recent": [],
            "commander": {"home": "local", "seat_id": SEAT},
            "epoch": epoch,
            "fleet": fleet,
            "format": "fleet/1",
            "grace_until": None,
            "health": {
                "commander_notice": "ok",
                "commander_waiter": "up",
                "since": "2026-12-09T21:00:00Z",
                "writer": "up",
            },
            "ledger_id": ledger_id,
            "lifecycle": lifecycle,
            "moved_to": None,
            "seq": seq,
        }
    )


def card_of(document: Mapping[str, object]) -> dict[str, object]:
    asks = document["asks"]
    assert isinstance(asks, list)
    card = asks[0]["card"]
    assert isinstance(card, dict)
    return card


def resolve_payload(document: Mapping[str, object], option_key: str = "A", note: str = "") -> dict[str, object]:
    card = card_of(document)
    return {
        "ask_id": "a42",
        "note_sha256": sha256_hex(note.encode("utf-8")),
        "offer_hash": card["offer_hash"],
        "option_key": option_key,
        "raw_card_id": card["raw_card_id"],
        "rev": card["rev"],
    }


def write_atomic(path: pathlib.Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".tmp-{path.name}-{os.urandom(4).hex()}")
    temporary.write_bytes(data)
    temporary.chmod(0o600)
    os.rename(temporary, path)


def write_fleet(fleets_root: pathlib.Path, name: str, document: Mapping[str, object]) -> pathlib.Path:
    root = fleets_root / name
    write_atomic(root / PROJECTION_DIR / FLEET_FILE, (canonical_json(dict(document)) + "\n").encode("utf-8"))
    return root


class FakeLedger:
    def __init__(self, root: pathlib.Path) -> None:
        self.path = root / LEDGER_FILE
        root.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(self.path)) as ledger:
            ledger.executescript(LEDGER_TABLES)

    def write(self, statement: str, *values: object) -> None:
        with contextlib.closing(sqlite3.connect(self.path)) as ledger, ledger:
            ledger.execute(statement, values)

    def ask(self, ask_id: str, proof_path: str | None = None, proof_sha256: str | None = None) -> None:
        self.write("INSERT OR REPLACE INTO asks VALUES (?, ?, ?, NULL)", ask_id, proof_path, proof_sha256)

    def hold(self, ask_id: str, hold_token: str) -> None:
        self.write("UPDATE asks SET hold_token = ? WHERE id = ?", hold_token, ask_id)

    def event(self, ask_id: str, kind: str, payload: object) -> None:
        recorded = payload if isinstance(payload, str) else canonical_json(payload)
        self.write("INSERT INTO events (ask_id, kind, payload_json) VALUES (?, ?, ?)", ask_id, kind, recorded)

    def put(self, ask_id: str, key: str, data: bytes, kind: str = "proof_put") -> None:
        self.event(ask_id, kind, {"key": key, "sha256": sha256_hex(data), "size_bytes": len(data)})


def write_hold_token(root: pathlib.Path, document: Mapping[str, object], hold_token: str) -> None:
    card = card_of(document)
    entry = {
        "hold_token": hold_token,
        "offer_hash": card["offer_hash"],
        "raw_card_id": card["raw_card_id"],
        "rev": card["rev"],
    }
    body = canonical_json({"format": "hold-tokens/1", "tokens": [entry]}) + "\n"
    write_atomic(root / PROJECTION_DIR / HOLD_TOKENS_FILE, body.encode("utf-8"))


def snapshot_ack(snapshot: Mapping[str, object], fences: Iterable[object] = ()) -> dict[str, object]:
    return {
        "fences": list(fences),
        "highestSeen": {"epoch": snapshot.get("epoch"), "seq": snapshot.get("seq")},
        "ledgerId": snapshot.get("ledger_id"),
        "ledgerState": "current",
        "outcome": "advance",
        "reason": "",
    }


def sse_frame(identifier: int, kind: str, data: object) -> bytes:
    body = json.dumps(data, separators=(",", ":"), sort_keys=True)
    return f"id: {identifier}\nevent: {kind}\ndata: {body}\n\n".encode()


def ledger_reply(outcome: str, request: Mapping[str, object] | None = None, **detail: object) -> dict[str, object]:
    asked = request or {}
    key = asked.get("target_request_key") if asked.get("op") == FENCE else asked.get("request_key")
    reply: dict[str, object] = {
        **detail,
        "command_kind": asked.get("op"),
        "detail": dict(detail),
        "format": RECEIPT_FORMAT,
        "ok": outcome == "applied",
        "outcome": outcome,
        "replayed": False,
        "request_key": key,
        "result": outcome,
    }
    if outcome != "applied":
        reply["error"] = outcome
    return reply


def refused_reply(error: str, detail: object = None) -> dict[str, object]:
    result = "key_conflict" if error == "key_conflict" else "rejected"
    return {
        "detail": {"reason": error} if detail is None else detail,
        "error": error,
        "ok": False,
        "outcome": result,
        "replayed": False,
        "result": result,
    }


def writer_problem(request: Mapping[str, object]) -> str | None:
    nested, kind = request.get("command"), request.get("op")
    if not isinstance(nested, dict) or set(nested) != ENVELOPE_KEYS:
        return "invalid_envelope"
    header, payload = nested["header"], nested["payload"]
    if not isinstance(header, dict) or not isinstance(payload, dict):
        return "invalid_envelope"
    if header.get("command_kind") != kind:
        return "command_kind_mismatch"
    vouched = {FLAT_FIELDS.get(name, name): value for name, value in payload.items()}
    vouched.update(ledger_id=header.get("ledger_id"), epoch=header.get("epoch"))
    if kind != FENCE:
        vouched["request_key"] = header.get("request_key")
    if any(name in request and request[name] != value for name, value in vouched.items()):
        return "command_mismatch"
    if kind != CARD_RESOLVE:
        return None
    note, token = request.get("note", ""), request.get("local_hold_token")
    if not isinstance(note, str) or (token is not None and not isinstance(token, str)):
        return "invalid_payload"
    if note and sha256_hex(note.encode("utf-8")) != payload.get("note_sha256"):
        return "note_hash_mismatch"
    return None


class FakeStream:
    def __init__(self) -> None:
        self.items: queue.Queue[object] = queue.Queue()
        self.closed = threading.Event()

    def __iter__(self) -> Iterator[object]:
        while True:
            item = self.items.get()
            if item is END:
                return
            yield item

    def close(self) -> None:
        self.closed.set()
        self.items.put(END)


class FakeServer:
    def __init__(self) -> None:
        self.events: list[tuple[object, ...]] = []
        self.snapshots: list[tuple[str, dict[str, object]]] = []
        self.receipts: list[dict[str, object]] = []
        self.media: list[tuple[str, int, list[bytes]]] = []
        self.described: list[MediaFacts] = []
        self.streams: list[FakeStream] = []
        self.fences: dict[str, list[object]] = {}
        self.refused_ledgers: set[str] = set()
        self.refused_receipts: set[str] = set()
        self.down = False
        self.receipt_seen = threading.Event()

    def open_commands(self) -> FakeStream:
        if self.down:
            raise LinkDownError("the command stream is not reachable")
        self.events.append(("open",))
        stream = FakeStream()
        self.streams.append(stream)
        return stream

    def post_snapshot(self, session_nonce: str, snapshot: Mapping[str, object]) -> dict[str, object]:
        if self.down:
            raise LinkDownError("the server is not reachable")
        ledger_id = str(snapshot["ledger_id"])
        self.events.append(("snapshot", session_nonce, ledger_id, snapshot["epoch"], snapshot["seq"]))
        self.snapshots.append((session_nonce, dict(snapshot)))
        if SERVER_NONCE.fullmatch(session_nonce) is None:
            raise ServerRefusedError("HTTP 400")
        if ledger_id in self.refused_ledgers:
            raise ServerRefusedError("HTTP 503")
        return snapshot_ack(snapshot, self.fences.pop(ledger_id, []))

    def post_answer_receipt(self, receipt: Mapping[str, object]) -> None:
        if self.down:
            raise LinkDownError("the server is not reachable")
        if receipt["request_key"] in self.refused_receipts:
            raise ServerRefusedError("HTTP 503")
        self.events.append(("receipt", receipt["request_key"], receipt["answer_state"]))
        self.receipts.append(dict(receipt))
        self.receipt_seen.set()

    def post_media(self, request_key: str, media: MediaFacts, chunks: Iterable[bytes]) -> None:
        if self.down:
            raise LinkDownError("the server is not reachable")
        self.events.append(("media", request_key, media.size))
        self.described.append(media)
        self.media.append((request_key, media.size, [bytes(chunk) for chunk in chunks]))

    def snapshot_events(self) -> list[tuple[object, ...]]:
        return [event for event in self.events if event[0] == "snapshot"]

    def nonces(self) -> list[object]:
        return list(dict.fromkeys(event[1] for event in self.snapshot_events()))

    def receipt_states(self) -> list[tuple[object, object]]:
        return [(item["request_key"], item["answer_state"]) for item in self.receipts]


class FakeLedgerSockets:
    def __init__(self, timeline: list[tuple[object, ...]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.timeline: list[tuple[object, ...]] = [] if timeline is None else timeline
        self.down: set[str] = set()
        self.faults: dict[str, BaseException] = {}
        self.recorded: dict[str, dict[str, object]] = {}
        self.fresh: Callable[[Mapping[str, object]], dict[str, object]] = lambda request: ledger_reply(
            "applied", request
        )

    def __call__(self, path: pathlib.Path, request: Mapping[str, object]) -> dict[str, object]:
        fleet = path.parent.name
        if path.name != SOCKET_NAME or path.parent.parent.name != "fleets":
            raise FileNotFoundError(str(path))
        if fleet in self.faults:
            raise self.faults[fleet]
        if fleet in self.down:
            raise ConnectionRefusedError("the fleet writer is down")
        asked = json.loads(canonical_json(dict(request)))
        self.calls.append((fleet, asked))
        self.timeline.append(("socket", fleet, asked["op"]))
        problem = writer_problem(asked)
        if problem is not None:
            return refused_reply(problem)
        if asked["op"] == FENCE:
            target = str(asked["target_request_key"])
            voided = ledger_reply("voided", asked, target_request_key=target)
            replayed = target in self.recorded
            return {**self.recorded.setdefault(target, voided), "replayed": replayed}
        return self.recorded.setdefault(str(asked["request_key"]), self.fresh(asked))

    def answer(self, outcome: str, **detail: object) -> None:
        self.fresh = lambda request: ledger_reply(outcome, request, **detail)

    def answer_raw(self, reply: Mapping[str, object]) -> None:
        self.fresh = lambda _request: dict(reply)

    def ops(self) -> list[tuple[str, object]]:
        return [(fleet, request["op"]) for fleet, request in self.calls]


class LoopbackHttp:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        self.replies: dict[tuple[str, str], tuple[int, bytes]] = {}
        self.snapshot_status: dict[str, int] = {}
        self.max_snapshot_bytes = 8 * 1024 * 1024
        self.frames: list[bytes] = []
        self.release = threading.Event()
        self.seen = threading.Condition()

        def dispatch(handler: http.server.BaseHTTPRequestHandler) -> None:
            self.serve(handler)

        handler = type(
            "Handler",
            (http.server.BaseHTTPRequestHandler,),
            {
                "do_GET": dispatch,
                "do_POST": dispatch,
                "do_PUT": dispatch,
                "log_message": lambda *_args: None,
                "protocol_version": "HTTP/1.1",
            },
        )
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    def snapshot_reply(self, headers: Mapping[str, str], query: str, body: bytes) -> tuple[int, bytes]:
        if len(body) > self.max_snapshot_bytes:
            return 413, b'{"error":"too large"}'
        try:
            document = json.loads(body)
        except ValueError:
            return 400, b'{"error":"bad request"}'
        strict = headers.get("Content-Type") == "application/json" and not query
        if not strict or not isinstance(document, dict) or set(document) != SNAPSHOT_BODY:
            return 400, b'{"error":"bad request"}'
        snapshot = document["snapshot"]
        status = self.snapshot_status.get(str(snapshot.get("ledger_id")), 200)
        if status != 200:
            return status, b'{"error":"refused"}'
        return 200, canonical_json(snapshot_ack(snapshot)).encode("utf-8")

    def serve(self, handler: http.server.BaseHTTPRequestHandler) -> None:
        length = int(handler.headers.get("Content-Length") or 0)
        body = handler.rfile.read(length) if length else b""
        parts = urllib.parse.urlsplit(handler.path)
        headers = dict(handler.headers.items())
        with self.seen:
            self.requests.append((handler.command, handler.path, headers, body))
            self.seen.notify_all()
        if handler.command == "GET" and parts.path == "/bot/fleet/commands":
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(b": keepalive\n\n" + b"".join(self.frames))
            handler.wfile.flush()
            self.release.wait(10)
            handler.close_connection = True
            return
        route = (handler.command, parts.path)
        if route in self.replies:
            status, payload = self.replies[route]
        elif route == ("POST", "/bot/fleet/snapshot"):
            status, payload = self.snapshot_reply(headers, parts.query, body)
        elif route == ("POST", "/bot/media/plan"):
            status, payload = 200, DIRECT_PLAN
        else:
            status, payload = 200, b'{"ok":true}'
        handler.send_response(status)
        handler.send_header("Content-Length", str(len(payload)))
        handler.end_headers()
        handler.wfile.write(payload)

    def wait_for(self, method: str, path: str, timeout: float = 5.0) -> tuple[str, str, dict[str, str], bytes]:
        def found() -> tuple[str, str, dict[str, str], bytes] | None:
            return next((item for item in self.requests if item[0] == method and item[1].startswith(path)), None)

        with self.seen:
            self.seen.wait_for(lambda: found() is not None, timeout)
            request = found()
        if request is None:
            raise AssertionError(f"no {method} {path} arrived")
        return request

    def posted(self, path: str) -> list[tuple[dict[str, str], bytes]]:
        with self.seen:
            return [(headers, body) for verb, route, headers, body in self.requests if (verb, route) == ("POST", path)]

    def paths(self, method: str) -> list[str]:
        with self.seen:
            return [path for verb, path, _, _ in self.requests if verb == method]

    def close(self) -> None:
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(5)


class LineSocketServer:
    def __init__(
        self,
        path: pathlib.Path,
        answer: Callable[[dict[str, object]], Mapping[str, object] | bytes],
        drip_seconds: float = 0.0,
    ) -> None:
        self.path = path
        self.answer = answer
        self.drip_seconds = drip_seconds
        self.requests: list[dict[str, object]] = []
        self.stopped = threading.Event()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(path))
        self.listener.listen(8)
        self.listener.settimeout(0.05)
        self.thread = threading.Thread(target=self.accept, daemon=True)
        self.thread.start()

    def accept(self) -> None:
        while not self.stopped.is_set():
            try:
                connection, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with connection:
                self.serve(connection)

    def serve(self, connection: socket.socket) -> None:
        connection.settimeout(5)
        try:
            with connection.makefile("rb") as stream:
                request = json.loads(stream.readline().decode("utf-8"))
            self.requests.append(request)
            answered = self.answer(request)
            data = answered if isinstance(answered, bytes) else (canonical_json(dict(answered)) + "\n").encode("utf-8")
            if not self.drip_seconds:
                connection.sendall(data)
                return
            for index in range(len(data)):
                if self.stopped.wait(self.drip_seconds):
                    return
                connection.sendall(data[index : index + 1])
        except (OSError, ValueError):
            return

    def close(self) -> None:
        self.stopped.set()
        self.thread.join(5)
        self.listener.close()
        self.path.unlink(missing_ok=True)
