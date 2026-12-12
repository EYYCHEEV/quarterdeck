import argparse
import atexit
import contextlib
import functools
import hmac
import http.client
import http.server
import importlib
import importlib.util
import json
import os
import pathlib
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
import types
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import real_fleet
import verification_contract as vc
from real_seat import SeatRuntime
from verification_contract import JSON, Op, Reply

HERE = pathlib.Path(__file__).resolve().parent
REPOSITORY = HERE.parents[1]
DIST = REPOSITORY / "apps" / "quarterdeck" / "dist"
QD_CLI = REPOSITORY / "packages" / "qd-cli"
MODULES = (
    "application",
    "approval_security",
    "cards",
    "checker_adapter",
    "mail_gateway",
    "qd_jmap",
    "server",
    "signer",
    "v2_http",
    "v2_store",
)
ACCOUNT = "captain"
SEATS = vc.SEATS
COMMANDERS = (vc.SEAT_A, vc.SEAT_B)
SOCK_PEERS = ("web", "human_tty", "commander", "worker", "uplink")
SETTLED_WORDS = ("hold_superseded", "already_resolved", "key_conflict", "expired", "voided")
BAD_WORDS = ("unknown_op", "command_mismatch", "command_kind_mismatch", "note_hash_mismatch")
SPOOL_WORDS = {"not an owned spool file": "rejected_symlink", "not a spoolable command": "rejected_not_spoolable"}
FLEET_MACHINES = {vc.FLEET_MAIN: vc.MACHINE_DEVBOX, vc.FLEET_SIDE: vc.MACHINE_LAPTOP}
LINK_STATES = ("connected", "silent", "offline")
MAIL_LIMIT = 16 * 1024 * 1024
REFUSAL_STATUS = {"too_large": 413, "bad_request": 400}
ACTOR_REASON = (
    "sfleet stamps this peer class from kernel facts the hosted stack cannot offer: web needs a bridge pid "
    "(hosted commands arrive signed through the uplink) and human_tty needs a real login terminal"
)
CLOCK_REASON = (
    "sfleet judges expiry by its host clock (sfleet/db.py _parse_command, time.time) and has no clock hook: "
    "clock_advance moved only the hosted home, so the two clocks disagree about this envelope"
)
EXPIRY_AHEAD = 3600
SESSION_URL = "https://jmap.invalid/session"
COOKIE = "qd-approval"
KEY_ID = "qd-web-1"
CSRF_SECONDS = 300
CSRF_POOL = 8
FRESH_SECONDS = 600
CLOCK_LIMIT = 172800
TICK_SECONDS = 0.05
KEEPALIVE = b": keepalive\n\n"
INSTALLING = ("bind", "advance", "refresh")
BOTS_SECONDS = 20.0
SETTLE_SECONDS = 3.0
HTTP_SECONDS = 20.0
QUIET = (OSError, RuntimeError, ValueError, http.client.HTTPException)


@dataclass(frozen=True)
class Product:
    application: Any
    approval_security: Any
    cards: Any
    checker_adapter: Any
    mail_gateway: Any
    qd_jmap: Any
    server: Any
    signer: Any
    v2_http: Any
    v2_store: Any
    stalwart: Any


class RefusedError(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.reply = Reply(status, code)


def load_file(name: str, path: pathlib.Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"{path} cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@functools.cache
def product() -> Product:
    root = pathlib.Path(tempfile.mkdtemp(prefix="v3-p-", dir="/tmp"))
    atexit.register(shutil.rmtree, root, ignore_errors=True)
    deploy = REPOSITORY / "deploy"
    sys.path.insert(0, str(deploy))
    try:
        lane = load_file("qd_server_lane", deploy / "server_lane.py")
    finally:
        sys.path.remove(str(deploy))
    lane.assemble_qd_web(root)
    sys.path.insert(0, str(root / "qd-web"))
    loaded = {name: importlib.import_module(name) for name in MODULES}
    return Product(stalwart=load_file("fake_stalwart", REPOSITORY / "mail" / "fake_stalwart.py"), **loaded)


def need_text(op: Mapping[str, JSON], name: str) -> str:
    value = op.get(name)
    if not isinstance(value, str) or not value:
        raise RefusedError(400, "bad_request")
    return value


def http_call(
    port: int,
    method: str,
    path: str,
    headers: Mapping[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=HTTP_SECONDS)
    try:
        connection.request(method, path, body=body, headers=dict(headers or {}))
        response = connection.getresponse()
        return response.status, {name.lower(): value for name, value in response.getheaders()}, response.read()
    finally:
        connection.close()


def bearer_call(
    port: int, bearer: str, method: str, path: str, document: JSON = None, data: bytes | None = None
) -> tuple[int, dict[str, JSON]]:
    headers = {"Authorization": f"Bearer {bearer}"}
    body = data
    if document is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(document).encode("utf-8")
    status, _, raw = http_call(port, method, path, headers, body)
    return status, vc.parse_object(raw) or {}


def refusal_of(status: int, body: Mapping[str, JSON]) -> Reply:
    return Reply(status, vc.as_str(body.get("error"), vc.status_code(status)), dict(body))


class Clock:
    def __init__(self) -> None:
        self._offset = 0.0
        self._last = 0

    def __call__(self) -> float:
        return time.time() + self._offset

    def advance(self, seconds: int) -> None:
        self._offset += seconds

    def monotonic(self) -> float:
        return time.monotonic() + self._offset

    def stamp(self) -> str:
        micro = max(self._last + 1, int(self() * 1_000_000))
        self._last = micro
        whole = datetime.fromtimestamp(micro // 1_000_000, UTC).strftime("%Y-%m-%dT%H:%M:%S")
        return f"{whole}.{micro % 1_000_000:06d}Z"


class Ticker:
    def __init__(self, seconds: float, work: Callable[[], None]) -> None:
        self._seconds = seconds
        self._work = work
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="v3-ticker", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self._seconds):
            with contextlib.suppress(*QUIET):
                self._work()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join()


class LoopbackGateStandIn:
    def __init__(self, shop: Product, clock: Clock, origin: str, sessions: tuple[str, ...]) -> None:
        self._shop = shop
        self._clock = clock
        self._origin = origin
        self._sessions = sessions
        self._lock = threading.Lock()
        self._csrf: dict[str, dict[str, float]] = {}

    def seam(self) -> types.SimpleNamespace:
        return types.SimpleNamespace(
            authenticate=self.authenticate,
            admit_post=self.admit_post,
            authorize_post=self.authorize_post,
            issue_csrf=self.issue_csrf,
            fresh_until=self.fresh_until,
        )

    def authenticate(self, request: Any) -> str:
        found = [
            pair.strip().partition("=")[2]
            for name, value in request.headers.items()
            if name.lower() == "cookie"
            for pair in value.split(";")
            if pair.strip().partition("=")[0] == COOKIE
        ]
        known = [
            one for one in self._sessions if len(found) == 1 and hmac.compare_digest(found[0].encode(), one.encode())
        ]
        if not known:
            raise self._shop.application.AuthenticationRequiredError("approval session required")
        return known[0]

    def admit_post(self, request: Any) -> str:
        origins = [value for name, value in request.headers.items() if name.lower() == "origin"]
        if origins != [self._origin]:
            raise self._shop.approval_security.ApprovalRefusedError("approval origin is invalid")
        return self.authenticate(request)

    def authorize_post(self, request: Any, csrf: str) -> str:
        owner = self.admit_post(request)
        with self._lock:
            expires = self._csrf.get(owner, {}).pop(csrf, None)
        if expires is None or expires <= self._clock():
            raise self._shop.approval_security.ApprovalRefusedError("card csrf is invalid")
        return owner

    def issue_csrf(self, owner: object) -> str:
        word = secrets.token_urlsafe(32)
        with self._lock:
            pool = self._csrf.setdefault(str(owner), {})
            pool[word] = self._clock() + CSRF_SECONDS
            for stale in list(pool)[:-CSRF_POOL]:
                del pool[stale]
        return word

    def fresh_until(self, _owner: object) -> float:
        return self._clock() + FRESH_SECONDS


@dataclass(frozen=True)
class MachineSide:
    httpwire: Any
    uplink: Any


@functools.cache
def machine_side() -> MachineSide:
    sys.path.insert(0, str(QD_CLI))
    return MachineSide(importlib.import_module("qd_cli.httpwire"), importlib.import_module("qd_cli.uplink"))


class Tape:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen: dict[str, dict[str, JSON]] = {}
        self._fences: dict[str, dict[str, JSON]] = {}
        self._installed: dict[str, JSON] = {}
        self._position = (-1, -1)

    def note(self, raw: JSON) -> None:
        record = vc.as_dict(raw)
        envelope = record if "header" in record else vc.as_dict(record.get("command"))
        kind = vc.as_str(vc.dig(envelope, "header", "command_kind"))
        with self._lock:
            if kind.endswith("_fence"):
                self._fences[vc.as_str(vc.dig(envelope, "payload", "target_request_key"))] = envelope
            elif kind:
                self._seen[vc.as_str(vc.dig(envelope, "header", "request_key"))] = envelope

    def pushed(self, snapshot: dict[str, JSON], ack: Mapping[str, JSON]) -> None:
        with self._lock:
            self._position = (vc.as_int(snapshot.get("epoch")), vc.as_int(snapshot.get("seq")))
            if ack.get("outcome") in INSTALLING:
                self._installed[vc.as_str(snapshot.get("ledger_id"))] = snapshot
        for fence in vc.as_list(ack.get("fences")):
            self.note(fence)

    def reached(self, position: tuple[int, int]) -> bool:
        with self._lock:
            return self._position >= position

    def installed(self) -> dict[str, JSON]:
        with self._lock:
            return dict(self._installed)

    def captured(self, request_key: str) -> dict[str, JSON] | None:
        with self._lock:
            envelope, fence = self._seen.get(request_key), self._fences.get(request_key)
        return None if envelope is None else {"envelope": vc.clone(envelope), "fence": vc.clone(fence)}

    def fenced(self, request_key: str) -> bool:
        with self._lock:
            return request_key in self._fences

    def request_keys(self) -> set[str]:
        with self._lock:
            return {*self._seen, *self._fences}


class RecordedStream:
    def __init__(self, stream: Any, tape: Tape) -> None:
        self._stream = stream
        self._tape = tape
        self.ended = threading.Event()

    def __iter__(self) -> Iterator[JSON]:
        try:
            for raw in self._stream:
                self._tape.note(raw)
                yield raw
        finally:
            self.ended.set()

    def close(self) -> None:
        self._stream.close()


class Recorder:
    def __init__(self, server: Any, tape: Tape, refused: type[Exception]) -> None:
        self._server = server
        self._tape = tape
        self._refused = refused
        self._streams: list[RecordedStream] = []

    def seam(self) -> types.SimpleNamespace:
        return types.SimpleNamespace(
            open_commands=self.open_commands,
            post_snapshot=self.post_snapshot,
            post_answer_receipt=self._server.post_answer_receipt,
            post_media=self._server.post_media,
        )

    def open_commands(self) -> RecordedStream:
        stream = RecordedStream(self._server.open_commands(), self._tape)
        self._streams.append(stream)
        return stream

    def post_snapshot(self, session_nonce: str, snapshot: dict[str, JSON]) -> dict[str, JSON]:
        try:
            ack: dict[str, JSON] = self._server.post_snapshot(session_nonce, snapshot)
        except self._refused:
            self._tape.pushed(snapshot, {})
            raise
        self._tape.pushed(snapshot, ack)
        return ack

    def drain(self) -> None:
        for stream in self._streams:
            stream.ended.wait(SETTLE_SECONDS)


@dataclass
class Link:
    uid: str
    fleet: str
    bearer: str
    tape: Tape = field(default_factory=Tape)
    state: str = "offline"
    uplink: Any = None
    recorder: Recorder | None = None
    halt: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    idle: socket.socket | None = None
    listener: threading.Thread | None = None


def frames(response: http.client.HTTPResponse) -> Iterator[tuple[str, JSON]]:
    kind, data = "", ""
    while True:
        line = response.fp.readline()
        if not line:
            return
        text = line.decode("utf-8").rstrip("\n")
        if text.startswith("event: "):
            kind = text.removeprefix("event: ")
        elif text.startswith("data: "):
            data = text.removeprefix("data: ")
        elif not text:
            if kind:
                yield kind, json.loads(data)
            kind, data = "", ""


class MachineLinks:
    def __init__(
        self,
        port: int,
        home: real_fleet.SfleetHome,
        fleets_root: pathlib.Path,
        keys: pathlib.Path,
        state: pathlib.Path,
        bearers: Mapping[str, str],
        clock: Clock,
    ) -> None:
        self._port = port
        self._home = home
        self._fleets_root = fleets_root
        self._keys = keys
        self._state = state
        self._clock = clock
        self._links = {uid: Link(uid, fleet, bearers[f"machine:{uid}"]) for fleet, uid in FLEET_MACHINES.items()}

    def start(self) -> None:
        for link in self._links.values():
            link.state = "connected"
            self._launch(link)
        self.sync()

    def stop(self) -> None:
        for link in self._links.values():
            link.halt.set()
        for uid in self._links:
            self.link(uid, "offline")

    def sessions(self) -> dict[str, JSON]:
        return {uid: "" if link.uplink is None else link.uplink.session_nonce for uid, link in self._links.items()}

    def installed(self) -> dict[str, JSON]:
        held: dict[str, JSON] = {}
        for link in self._links.values():
            held.update(link.tape.installed())
        return held

    def captured(self, uid: str, request_key: str) -> dict[str, JSON] | None:
        link = self._links.get(uid)
        return None if link is None else link.tape.captured(request_key)

    def keys(self) -> set[str]:
        return {key for link in self._links.values() for key in link.tape.request_keys()}

    def waits_for(self, uid: str, request_key: str) -> bool:
        link = self._links.get(uid)
        if link is None:
            return False
        return link.thread is not None or (link.idle is not None and not link.tape.fenced(request_key))

    def link(self, uid: str, state: str) -> None:
        link = self._links[uid]
        before, link.state = link.state, state
        if state == "silent" and link.idle is None:
            self._hold(link)
        if state != "connected":
            self._retire(link)
        if state != "silent":
            self._release(link)
        if state == "connected" and before != "connected":
            self._launch(link)
            self.sync()

    def sync(self) -> None:
        deadline = time.monotonic() + SETTLE_SECONDS
        for link in self._links.values():
            with contextlib.suppress(real_fleet.SfleetRefusedError, TimeoutError):
                self._await(link, deadline)

    def _await(self, link: Link, deadline: float) -> None:
        if link.thread is None:
            return
        document = self._home.snapshot(link.fleet)
        position = (vc.as_int(document.get("epoch")), vc.as_int(document.get("seq")))
        while not self._caught_up(link, position) and time.monotonic() < deadline:
            time.sleep(0.005)

    def _caught_up(self, link: Link, position: tuple[int, int]) -> bool:
        fleet = link.uplink.fleets.get(link.fleet)
        if fleet is None:
            return False
        if fleet.retry_at > self._clock():
            return True
        return link.tape.reached(position) and not link.uplink.heartbeat_due(fleet)

    def _launch(self, link: Link) -> None:
        side = machine_side()
        config = side.uplink.UplinkConfig(
            machine_uid=link.uid,
            fleets_root=self._fleets_root,
            fleets=(link.fleet,),
            state_dir=self._state / f"uplink-{link.uid}",
            tick_seconds=TICK_SECONDS,
        )
        server = side.uplink.HttpUplinkServer(f"http://127.0.0.1:{self._port}", side.httpwire.Secret(link.bearer))
        link.recorder = Recorder(server, link.tape, side.uplink.ServerRefusedError)
        link.uplink = side.uplink.Uplink(
            config,
            link.recorder.seam(),
            side.uplink.KeyRing(self._keys),
            clock=self._clock,
            monotonic=self._clock.monotonic,
        )
        link.halt = threading.Event()
        link.thread = threading.Thread(
            target=link.uplink.run, args=(link.halt,), name=f"v3-uplink-{link.uid}", daemon=True
        )
        link.thread.start()

    def _retire(self, link: Link) -> None:
        thread, link.thread = link.thread, None
        if thread is None or link.recorder is None:
            return
        link.halt.set()
        thread.join()
        link.recorder.drain()

    def _hold(self, link: Link) -> None:
        connection = http.client.HTTPConnection("127.0.0.1", self._port, timeout=HTTP_SECONDS)
        connection.request("GET", "/bot/fleet/commands", headers={"Authorization": f"Bearer {link.bearer}"})
        held = connection.sock
        response = connection.getresponse()
        if held is None or response.status != 200 or response.fp.read(len(KEEPALIVE)) != KEEPALIVE:
            response.close()
            connection.close()
            return
        held.settimeout(None)
        link.idle = held
        link.listener = threading.Thread(
            target=self._listen, args=(link.tape, response), name=f"v3-silent-{link.uid}", daemon=True
        )
        link.listener.start()

    def _listen(self, tape: Tape, response: http.client.HTTPResponse) -> None:
        with contextlib.closing(response), contextlib.suppress(*QUIET):
            for _, data in frames(response):
                tape.note(data)

    def _release(self, link: Link) -> None:
        idle, listener = link.idle, link.listener
        link.idle, link.listener = None, None
        if idle is None or listener is None:
            return
        with contextlib.suppress(OSError):
            idle.shutdown(socket.SHUT_RDWR)
        listener.join()
        idle.close()


class MailFrontServer(http.server.ThreadingHTTPServer):
    def __init__(self) -> None:
        self.transport: Callable[..., Any] | None = None
        super().__init__(("127.0.0.1", 0), MailHandler)


class MailHandler(http.server.BaseHTTPRequestHandler):
    server: MailFrontServer

    def route(self) -> None:
        transport = self.server.transport
        declared = self.headers.get("Content-Length") or "0"
        length = int(declared) if declared.isdigit() else 0
        if transport is None or not self.path.startswith("/jmap") or length > MAIL_LIMIT:
            self.send_error(413 if length > MAIL_LIMIT else 404)
            return
        body = self.rfile.read(length) if length else None
        try:
            status, answer = transport(
                self.command, self.path, {"Authorization": self.headers.get("Authorization", "")}, body
            )
        except OSError:
            self.send_error(503)
            return
        data = bytes(answer)
        self.send_response(int(status))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def quiet(*_args: object) -> None:
    return


TRAITS: tuple[tuple[type, str, object], ...] = (
    (MailHandler, "do_GET", MailHandler.route),
    (MailHandler, "do_POST", MailHandler.route),
    (MailHandler, "log_message", quiet),
    (MailFrontServer, "daemon_threads", True),
)
for kind, trait, value in TRAITS:
    setattr(kind, trait, value)


def private(path: pathlib.Path, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="ascii") as held:
        held.write(text + "\n")


@dataclass
class Run:
    folder: pathlib.Path
    app: Any
    updates: Any
    mailbox: Any
    boxes: dict[str, Any]
    home: real_fleet.SfleetHome
    links: MachineLinks
    bots: Ticker
    seats: SeatRuntime
    keys: set[str] = field(default_factory=set)


class HostedStack:
    def __init__(self, answer_wait_seconds: float | None = None) -> None:
        self._shop = product()
        self._wait = answer_wait_seconds
        self._root = pathlib.Path(tempfile.mkdtemp(prefix="v3-h-", dir="/tmp"))
        self._clock = Clock()
        self._session = secrets.token_urlsafe(32)
        self._browser_session = secrets.token_urlsafe(32)
        self._run: Run | None = None
        self._count = 0
        self._refresh = threading.Lock()
        self._signing = self._root / "signing"
        private_key, public_key = self._shop.signer.generate_keypair()
        signing_key = {
            "format": self._shop.signer.SIGNING_KEY_FORMAT,
            "alg": self._shop.signer.ALG_COMPOSITE,
            "private_key_hex": private_key.hex(),
        }
        self._signing.write_text(json.dumps(signing_key) + "\n", encoding="ascii")
        os.chmod(self._signing, 0o400)
        self._key = (KEY_ID, str(self._shop.signer.ALG_COMPOSITE), str(public_key.hex()))
        self._keys = self._root / "keys"
        self._keys.mkdir(mode=0o700)
        pinned = self._keys / f"{KEY_ID}.pub"
        entry = {"format": "command-key/2", "key_id": KEY_ID, "alg": self._key[1], "public_key": self._key[2]}
        pinned.write_text(json.dumps(entry) + "\n", encoding="ascii")
        os.chmod(pinned, 0o444)
        self._template = self._root / "template"
        self._template.mkdir(mode=0o700)
        self._bearers = self._enrol()
        self._handler = self._shop.server.handler_for(None)
        self._httpd = self._shop.server.PrivateServer(("127.0.0.1", 0), self._handler)
        self._port = int(self._httpd.server_address[1])
        self._origin = f"http://127.0.0.1:{self._port}"
        self._server = threading.Thread(
            target=self._httpd.serve_forever, kwargs={"poll_interval": 0.05}, name="v3-hosted", daemon=True
        )
        self._server.start()
        self._mail = MailFrontServer()
        self._mail_url = f"http://127.0.0.1:{int(self._mail.server_address[1])}/jmap/session"
        self._mail_server = threading.Thread(
            target=self._mail.serve_forever, kwargs={"poll_interval": 0.05}, name="v3-hosted-mail", daemon=True
        )
        self._mail_server.start()
        atexit.register(self.close)

    def _enrol(self) -> dict[str, str]:
        names = self._shop.v2_http
        store = self._shop.v2_store.V2Store(
            self._template / names.STATE_FILE, self._template / names.PROJECTION_FILE, clock=self._clock
        )
        bearers: dict[str, str] = {}
        try:
            for uid in FLEET_MACHINES.values():
                bearers[f"machine:{uid}"] = str(store.mint_credential("machine", label=uid, machine_uid=uid)[1])
            for seat in SEATS:
                kind = "commander" if seat in COMMANDERS else "plain"
                bearers[seat] = str(store.mint_credential(kind, label=seat, seat_id=seat, push_tier="A")[1])
        finally:
            store.close()
        return bearers

    def wire_config(self) -> dict[str, JSON]:
        credentials: dict[str, JSON] = {name: {"bearer": bearer} for name, bearer in self._bearers.items()}
        credentials[vc.CAPTAIN] = {
            "cookie": f"{COOKIE}={self._session}",
            "browser_cookie": f"{COOKIE}={self._browser_session}",
        }
        return {
            "format": "v2-wire-config/1",
            "name": "hosted",
            "base_url": self._origin,
            "credentials": credentials,
        }

    def browser_url(self) -> str:
        return f"{self._origin}/"

    def reset(self, seed: int) -> None:
        del seed
        self._halt()
        shop = self._shop
        self._count += 1
        folder = self._root / f"r{self._count}"
        folder.mkdir(mode=0o700)
        self._clock = Clock()
        clock = self._clock
        clocked = type("ClockedStalwart", (shop.stalwart.FakeStalwart,), {"tick": lambda _fake: clock.stamp()})
        stalwart = clocked((ACCOUNT, *SEATS))
        guard = threading.Lock()

        def transport(method: str, url: str, headers: Any, body: bytes | None = None) -> Any:
            with guard:
                return stalwart(method, url, headers, body)

        self._mail.transport = transport
        keys = folder / "seat-keys"
        keys.mkdir(mode=0o700)
        for seat in SEATS:
            private(keys / f"{seat}.token", self._bearers[seat])
            private(keys / f"{seat}.mail", str(stalwart.key_of(seat)))

        def box(name: str) -> tuple[Any, Any]:
            credential = shop.qd_jmap.Credential(bytearray(stalwart.key_of(name).encode("ascii")))
            return shop.qd_jmap.Mailbox(shop.qd_jmap.Jmap(SESSION_URL, credential, transport)), credential

        inbox, credential = box(ACCOUNT)
        mailbox = shop.mail_gateway.CaptainMailbox(inbox, credential, account_name=ACCOUNT, oversight_bot=vc.SEAT_A)
        checker = shop.checker_adapter.LaneAChecker(
            {"format": 1, "steward": vc.SEAT_A, "captain": ACCOUNT, "projects": {}}
        )
        gate = LoopbackGateStandIn(shop, self._clock, self._origin, (self._session, self._browser_session))
        bots = folder / "chat-bots.json"
        self._write_bots(bots)
        shutil.copytree(self._template, folder / "state")
        config = shop.server.RuntimeConfig(
            8080, SESSION_URL, "/k", "/r", "/g", "/a", str(DIST), str(bots), (), COMMANDERS, str(folder / "state")
        )
        environment = {shop.v2_http.SIGNING_KEY_FILE: str(self._signing), shop.v2_http.SIGNING_KEY_ID: KEY_ID}
        app, updates = shop.server.assemble(
            config,
            mailbox=mailbox,
            checker=checker,
            gate=gate.seam(),
            state=None,
            clock=self._clock,
            environment=environment,
        )
        if self._wait is not None:
            vars(app.v2.captain)["_wait_seconds"] = self._wait
        self._handler.application = app
        app.v2.start()
        updates.start()
        fleets = folder / "f"
        home = real_fleet.SfleetHome(fleets)
        links = MachineLinks(self._port, home, fleets / "fleets", self._keys, folder, self._bearers, self._clock)
        runtime = SeatRuntime(
            folder / "seats", folder / "outside", self._environment(folder), functools.partial(self._seat_env, keys)
        )
        self._run = Run(
            folder,
            app,
            updates,
            mailbox,
            {seat: box(seat)[0] for seat in SEATS},
            home,
            links,
            Ticker(BOTS_SECONDS, functools.partial(self._write_bots, bots)),
            runtime,
        )
        home.start(bridge_pid=None, command_key=self._key, machines=FLEET_MACHINES, commander_home="hosted")
        links.start()

    def _environment(self, folder: pathlib.Path) -> dict[str, str]:
        return {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(folder),
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def _seat_env(self, keys: pathlib.Path, seat: str) -> dict[str, str]:
        return {
            "QD_HOME_URL": self._origin,
            "QD_BOT_TOKEN_FILE": str(keys / f"{seat}.token"),
            "QD_JMAP_SESSION_URL": self._mail_url,
            "QD_JMAP_KEY_FILE": str(keys / f"{seat}.mail"),
            "QD_CAPTAIN": ACCOUNT,
        }

    def _write_bots(self, path: pathlib.Path) -> None:
        document = {"v": 1, "at": int(time.time()), "bots": list(SEATS)}
        fresh = path.with_suffix(".new")
        fresh.write_text(json.dumps(document, separators=(",", ":")) + "\n", encoding="utf-8")
        os.chmod(fresh, 0o640)
        os.replace(fresh, path)

    def _halt(self) -> None:
        run, self._run = self._run, None
        if run is None:
            return
        self._mail.transport = None
        steps = (
            run.seats.close,
            run.links.stop,
            run.bots.stop,
            run.updates.stop,
            run.app.v2.stop,
            run.mailbox.close,
            run.home.stop,
        )
        for step in steps:
            with contextlib.suppress(*QUIET):
                step()
        shutil.rmtree(run.folder, ignore_errors=True)

    def close(self) -> None:
        self._halt()
        if self._root.exists():
            self._httpd.shutdown()
            self._httpd.server_close()
            self._server.join()
            self._mail.shutdown()
            self._mail.server_close()
            self._mail_server.join()
            atexit.unregister(self.close)
            shutil.rmtree(self._root, ignore_errors=True)

    def _live(self) -> Run:
        if self._run is None:
            raise RuntimeError("the hosted stack is not started: call reset first")
        return self._run

    def apply(self, op: Op) -> Reply | None:
        kind = op.get("op")
        runtime = self._live().seats
        runtime.note(op)
        if runtime.owns(op):
            return runtime.apply(op)
        owned: dict[str, Callable[[Run, Op], Reply]] = {
            "uplink_capture": self._capture,
            "sock_call": self._sock_call,
            "spool_drop": self._spool_drop,
            "card_rotate": self._card_rotate,
            "clock_advance": self._clock_advance,
            "watchdog_tick": self._watchdog_tick,
            "machine_link": self._machine_link,
            "seat_reply": self._seat_reply,
        }
        handler = owned.get(kind) if isinstance(kind, str) else None
        if handler is None:
            return None
        try:
            return handler(self._live(), op)
        except RefusedError as refused:
            return refused.reply

    def _fleet(self, run: Run, op: Op) -> str:
        fleet = run.home.fleet_of(need_text(op, "ledger"))
        if fleet is None:
            raise RefusedError(404, "not_found")
        return fleet

    def _capture(self, run: Run, op: Op) -> Reply:
        key = need_text(op, "request_key")
        actor = vc.actor_of(op)
        bearer = self._bearers.get(actor, "")
        if not actor.startswith("machine:") or not bearer:
            return self._stream_refusal(bearer)
        found = run.links.captured(actor.removeprefix("machine:"), key)
        return Reply(404, "no_command") if found is None else Reply(200, "command", found)

    def _stream_refusal(self, bearer: str) -> Reply:
        connection = http.client.HTTPConnection("127.0.0.1", self._port, timeout=HTTP_SECONDS)
        try:
            headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
            connection.request("GET", "/bot/fleet/commands", headers=headers)
            response = connection.getresponse()
            if response.status == 200:
                return Reply(200, "stream_opened")
            return refusal_of(response.status, vc.parse_object(response.read()) or {})
        finally:
            connection.close()

    def _sock_call(self, run: Run, op: Op) -> Reply:
        fleet = self._fleet(run, op)
        verb = need_text(op, "verb")
        actor = vc.actor_of(op)
        request: dict[str, JSON] = {**vc.as_dict(op.get("request")), "op": verb}
        envelope = op.get("envelope")
        if isinstance(envelope, dict):
            request["command"] = envelope
            expires = vc.dig(envelope, "header", "expires_at_unix")
            if isinstance(expires, int) and self._live_at(expires, self._clock()) != self._live_at(
                expires, time.time()
            ):
                return Reply(0, "unsupported", {"reason": CLOCK_REASON})
        declared = vc.as_str(vc.as_dict(op.get("env")).get("SFLEET_ASK")).strip()
        if declared:
            request["caller_ask_id"] = declared
        reply = run.home.call(fleet, request, actor if actor in SOCK_PEERS else "unknown")
        run.links.sync()
        result, word = vc.as_str(reply.get("result")), vc.as_str(reply.get("error"), "rejected")
        if reply.get("ok") is True:
            return Reply(200, result or "ok", reply)
        if word == "unsupported_actor":
            return Reply(0, "unsupported", {"reason": ACTOR_REASON})
        if result in SETTLED_WORDS:
            return Reply(vc.RESULT_STATUS[result], result, reply)
        if word == "writer_unavailable":
            return Reply(409, word, reply)
        return Reply(400 if word.startswith("invalid_") or word in BAD_WORDS else 403, word, reply)

    def _live_at(self, expires: int, now: float) -> bool:
        return now < expires <= now + EXPIRY_AHEAD

    def _spool_drop(self, run: Run, op: Op) -> Reply:
        fleet = self._fleet(run, op)
        name = need_text(op, "name")
        inline, link = op.get("content"), op.get("symlink_to")
        data = json.dumps(inline).encode("utf-8") if isinstance(inline, dict) else vc.content_bytes(op)
        if "symlink_to" in op:
            data = None
        if (data is None) == (not isinstance(link, str)):
            raise RefusedError(400, "bad_request")
        reply = run.home.spool_drop(fleet, name, data, link if isinstance(link, str) else None)
        if reply.get("error") == "unsupported_drop":
            raise RefusedError(400, "bad_request")
        if reply.get("ok") is not True:
            return Reply(409, vc.as_str(reply.get("error"), "rejected"), reply)
        run.links.sync()
        faults = [vc.as_dict(item) for item in vc.as_list(reply.get("errors"))]
        fault = next((item for item in faults if item.get("file") == name), None)
        if fault is not None:
            return Reply(422, SPOOL_WORDS.get(vc.as_str(fault.get("detail")), "rejected_malformed"), reply)
        if vc.as_int(reply.get("drained")) < 1:
            return Reply(422, "rejected_ignored", reply)
        return Reply(200, "drained", reply)

    def _card_rotate(self, run: Run, op: Op) -> Reply:
        fleet = self._fleet(run, op)
        changed = op.get("what_changed")
        if not isinstance(changed, list) or not all(isinstance(line, str) for line in changed):
            raise RefusedError(400, "bad_request")
        try:
            rev = run.home.rotate(fleet, need_text(op, "ask_id"), vc.strings(changed))
        except real_fleet.SfleetRefusedError as refused:
            word = vc.as_str(refused.reply.get("error"), "rejected")
            codes = {vc.as_dict(item).get("code") for item in vc.as_list(refused.reply.get("lint_errors"))}
            if word == "unknown_ask" or "CARD_UNKNOWN_TASK" in codes:
                return Reply(404, "unknown_ask", refused.reply)
            return Reply(422 if word == "card_lint_failed" else 409, word, refused.reply)
        run.links.sync()
        return Reply(200, "rotated", {"rev": rev})

    def _clock_advance(self, run: Run, op: Op) -> Reply:
        seconds = op.get("seconds")
        if not isinstance(seconds, int) or isinstance(seconds, bool) or not 0 <= seconds <= CLOCK_LIMIT:
            raise RefusedError(400, "bad_request")
        if op.get("same_sweep") is not True:
            run.app.v2.bots.sweep()
        self._clock.advance(seconds)
        run.links.sync()
        run.app.v2.bots.sweep()
        self._settle(run)
        with self._refresh:
            run.updates.check_once()
        return Reply(200, "clock", {"now": int(self._clock())})

    def _watchdog_tick(self, run: Run, op: Op) -> Reply:
        fleet = need_text(op, "fleet")
        if fleet not in real_fleet.FLEETS:
            raise RefusedError(404, "not_found")
        seat_dir = run.seats.seat_dir(real_fleet.COMMANDERS[fleet])
        seen = None if seat_dir is None else run.home.watch(fleet, seat_dir)
        if seen is None:
            raise RefusedError(409, "not_watched")
        run.links.sync()
        return Reply(200, "ticked", {"commander_waiter": seen})

    def _machine_link(self, run: Run, op: Op) -> Reply:
        uid, state = op.get("machine_uid"), op.get("state")
        if not isinstance(uid, str) or uid not in FLEET_MACHINES.values() or state not in LINK_STATES:
            raise RefusedError(400, "bad_request")
        if state == "offline":
            self._clock.advance(1)
        run.links.link(uid, vc.as_str(state))
        if state == "offline":
            run.app.v2.hub.close(uid)
            deadline = time.monotonic() + SETTLE_SECONDS
            while self._machine_state(run, uid) == "connected" and time.monotonic() < deadline:
                time.sleep(0.005)
        self._settle(run)
        return Reply(200, "linked", {"state": state})

    def _machine_state(self, run: Run, uid: str) -> JSON:
        rows = [vc.as_dict(row) for row in run.app.v2.store.fleets()["machines"]]
        return next((row.get("machineState") for row in rows if row.get("machineUid") == uid), None)

    def _settle(self, run: Run) -> None:
        deadline = time.monotonic() + SETTLE_SECONDS
        while time.monotonic() < deadline:
            now = int(self._clock())
            late = [
                held
                for held in run.app.v2.store.pending_commands()
                if held.fence is not None
                and held.expires_at_unix <= now
                and run.links.waits_for(held.machine_uid, held.request_key)
            ]
            if not late:
                return
            time.sleep(0.005)

    def _thread(self, seat: str) -> list[dict[str, JSON]]:
        headers = {"Cookie": f"{COOKIE}={self._session}"}
        status, _, raw = http_call(self._port, "GET", f"/captain/api/chat/{seat}", headers)
        listed = (vc.parse_object(raw) or {}).get("messages") if status == 200 else None
        return [vc.as_dict(message) for message in vc.as_list(listed)]

    def _attachment(self, bearer: str, number: int, sha: str) -> JSON:
        headers = {"Authorization": f"Bearer {bearer}"}
        status, heads, _ = http_call(self._port, "HEAD", f"/bot/media/{sha}", headers)
        held = status == 200
        return {
            "sha256": sha,
            "mime": heads.get("content-type", "") if held else vc.OCTETS,
            "size": int(heads.get("content-length", "0")) if held else 0,
            "name": f"attachment-{number}",
        }

    def _seat_reply(self, run: Run, op: Op) -> Reply:
        seat, actor = need_text(op, "seat"), vc.actor_of(op)
        client_id, text = need_text(op, "client_id"), op.get("text")
        box, bearer = run.boxes.get(actor), self._bearers.get(actor, "")
        if not isinstance(text, str) or len(client_id) > 80:
            raise RefusedError(400, "bad_request")
        if box is None:
            return refusal_of(*bearer_call(self._port, bearer, "POST", "/bot/chat/receipt", {}))
        document: dict[str, JSON] = {"qd": "chat/1", "bot": seat, "text": text, "clientId": client_id}
        answers = vc.strings(op.get("answers"))
        if answers:
            document["answers"] = vc.jlist(answers)
        quote = vc.as_dict(op.get("quote"))
        if quote:
            target = vc.as_str(quote.get("msg_id"))
            words = next((message.get("text") for message in self._thread(seat) if message.get("id") == target), "")
            document["quote"] = {"id": target, "text": vc.as_str(quote.get("text"), vc.as_str(words))}
        shas = vc.strings(op.get("attachments"))
        if shas:
            document["attachments"] = [self._attachment(bearer, number, sha) for number, sha in enumerate(shas, 1)]
        read: list[str] = []
        for msg_id in answers:
            states = [self._receipt(bearer, seat, msg_id, state) for state in ("delivered", "read")]
            if states == [200, 200]:
                read.append(msg_id)
        body = json.dumps(document, separators=(",", ":"), ensure_ascii=False)
        try:
            msg_id = str(box.send(ACCOUNT, f"CHAT: {seat}", body, f"chat:{seat}:{client_id}"))
        except self._shop.qd_jmap.Refused:
            return Reply(409, "key_conflict")
        except self._shop.qd_jmap.MailFailed:
            return Reply(502, "mail")
        with self._refresh:
            run.updates.check_once()
        shown = next((message for message in self._thread(seat) if message.get("id") == msg_id), None)
        if shown is None or shown.get("from") != "bot":
            known = [vc.as_str(message.get("id")) for message in self._thread(seat) if message.get("from") == ACCOUNT]
            word = self._shop.cards.bot_chat_refusal(document, known)
            if isinstance(word, str) and word in REFUSAL_STATUS:
                return Reply(REFUSAL_STATUS[word], word, {"msg_id": msg_id, "reason": "the home refuses this mail"})
            return Reply(403, "forbidden", {"msg_id": msg_id, "reason": "the home does not show this mail"})
        held = [vc.as_dict(item).get("sha256") for item in vc.as_list(shown.get("attachments"))]
        return Reply(
            200,
            "sent",
            {
                "msg_id": msg_id,
                "answers": vc.jlist(read),
                "sender": seat,
                "quote": shown.get("quote"),
                "attachments": vc.jlist(held),
            },
        )

    def _receipt(self, bearer: str, seat: str, msg_id: str, state: str) -> int:
        document: JSON = {
            "format": "chat-receipt/1",
            "kind": "receipt",
            "id": f"receipt-{state}-{msg_id}",
            "seat_id": seat,
            "msg_id": msg_id,
            "state": state,
            "gen": 1,
            "at_unix": int(self._clock()),
        }
        return bearer_call(self._port, bearer, "POST", "/bot/chat/receipt", document)[0]

    def seat_mail(self, seat: str) -> list[dict[str, JSON]]:
        return [vc.as_dict(message) for message in self._live().boxes[seat].pending()]

    def observe(self) -> dict[str, JSON]:
        run = self._live()
        with contextlib.suppress(*QUIET):
            run.links.sync()
        self._settle(run)
        store = run.app.v2.store
        pending: dict[str, JSON] = {}
        run.keys.update(held.request_key for held in store.pending_commands())
        run.keys.update(run.links.keys())
        for key in sorted(run.keys):
            receipt = store.receipt(key)
            pending[key] = None if receipt is None else receipt.answer_state
        tokens: dict[str, JSON] = {}
        secret: list[JSON] = []
        decisions: list[JSON] = []
        for fleet in run.home.fleets():
            if fleet in run.home.detached():
                continue
            held = run.home.hold_tokens(fleet)
            tokens[run.home.ledger_id(fleet)] = dict(held)
            secret.extend(held.values())
            decisions.extend(run.home.decisions(fleet))
        seats = run.seats.observe()
        return {
            "clock": int(self._clock()),
            "snapshots": run.links.installed(),
            "local": {
                "seats": seats,
                "pending": pending,
                "hold_tokens": tokens,
                "secrets": secret,
                "sessions": run.links.sessions(),
                "decisions": decisions,
            },
        }


class CaptainClient:
    def __init__(self, stack: HostedStack) -> None:
        config = stack.wire_config()
        self._origin = vc.as_str(config.get("base_url"))
        self._port = int(self._origin.rsplit(":", 1)[1])
        self._cookie = vc.as_str(vc.dig(config.get("credentials"), vc.CAPTAIN, "cookie"))
        self._csrf = ""

    def get(self, path: str) -> tuple[int, dict[str, JSON], dict[str, str]]:
        status, headers, raw = http_call(self._port, "GET", path, {"Cookie": self._cookie})
        body = vc.parse_object(raw) or {}
        self._csrf = vc.as_str(body.get("csrf"), self._csrf)
        return status, body, headers

    def post(self, path: str, document: Mapping[str, JSON]) -> tuple[int, dict[str, JSON]]:
        if not self._csrf:
            self.get("/captain/api/meta")
        headers = {
            "Cookie": self._cookie,
            "Origin": self._origin,
            "Sec-Fetch-Site": "same-origin",
            "Content-Type": "application/json",
        }
        body = json.dumps({**document, "csrf": self._csrf}).encode("utf-8")
        status, _, raw = http_call(self._port, "POST", path, headers, body)
        reply = vc.parse_object(raw) or {}
        self._csrf = vc.as_str(reply.get("csrf"), "")
        return status, reply

    def card(self, fleet: str, ask_id: str) -> dict[str, JSON]:
        cards = [vc.as_dict(card) for card in vc.as_list(self.get("/captain/fleets")[1].get("cards"))]
        wanted = (fleet, ask_id)
        found = [card for card in cards if (vc.dig(card, "origin", "fleet"), vc.dig(card, "origin", "askId")) == wanted]
        return found[0] if found else {}

    def answer(self, card: Mapping[str, JSON], pick: str, key: str) -> tuple[int, dict[str, JSON]]:
        document: dict[str, JSON] = {
            "rev": card.get("rev"),
            "offerHash": card.get("offerHash"),
            "pick": pick,
            "note": "",
            "requestKey": key,
        }
        return self.post(f"/captain/cards/{vc.as_str(card.get('id'))}/answer", document)

    def machines(self) -> dict[str, tuple[JSON, list[JSON]]]:
        rows = [vc.as_dict(row) for row in vc.as_list(self.get("/captain/api/meta")[1].get("machines"))]
        return {
            vc.as_str(row.get("machineUid")): (
                row.get("machineState"),
                [vc.as_dict(ledger).get("ledgerState") for ledger in vc.as_list(row.get("ledgers"))],
            )
            for row in rows
        }


def run_checks(stack: HostedStack, checks: dict[str, JSON]) -> None:
    captain = CaptainClient(stack)
    devbox, laptop = f"machine:{vc.MACHINE_DEVBOX}", f"machine:{vc.MACHINE_LAPTOP}"
    unowned = Reply(0, "unowned")
    checks["meta_connected_current"] = captain.machines() == {
        vc.MACHINE_DEVBOX: ("connected", ["current"]),
        vc.MACHINE_LAPTOP: ("connected", ["current"]),
    }
    checks["one_way_policy_signed"] = captain.get("/captain/api/meta")[1].get("oneWayPolicy") == "signed-hosted"
    port = int(stack.browser_url().rstrip("/").rsplit(":", 1)[1])
    status, heads, page = http_call(port, "GET", "/queue")
    checks["built_app_served"] = (status, page) == (200, (DIST / "index.html").read_bytes()) and "script-src" in (
        heads.get("content-security-policy", "")
    )

    held = captain.card(vc.FLEET_MAIN, "a43")
    status, reply = captain.answer(held, "A", "self-check-a43-1")
    checks["answer_applied"] = (status, reply.get("answerState")) == (200, "applied")
    seen = stack.observe()
    decided = [vc.as_dict(row) for row in vc.as_list(vc.dig(seen, "local", "decisions"))]
    checks["decision_by_uplink"] = [(row.get("askId"), row.get("by"), row.get("requestKey")) for row in decided] == [
        ("a43", "uplink", "self-check-a43-1")
    ]
    queue = [vc.as_dict(row).get("cardId") for row in vc.as_list(captain.get("/captain/fleets")[1].get("queue"))]
    checks["card_left_queue"] = bool(held) and held.get("id") not in queue
    checks["pending_settled"] = vc.dig(seen, "local", "pending", "self-check-a43-1") == "applied"

    ledger = vc.as_str(vc.dig(held, "origin", "ledgerId"))
    capture: Op = {"op": "uplink_capture", "actor": devbox, "request_key": "self-check-a43-1"}
    caught = stack.apply(capture) or unowned
    envelope = vc.as_dict(caught.body.get("envelope"))
    other = stack.apply({**capture, "actor": laptop}) or unowned
    seat = stack.apply({**capture, "actor": vc.SEAT_A}) or unowned
    checks["capture_per_machine"] = (caught.status, other.code, seat.status) == (200, "no_command", 403)
    deliver: Op = {"op": "sock_call", "ledger": ledger, "verb": "card_resolve", "actor": "uplink", "request": {}}
    unsigned = stack.apply({**deliver, "envelope": {**envelope, "signature_hex": None}}) or unowned
    payload = {**vc.as_dict(envelope.get("payload")), "option_key": "B"}
    tampered = stack.apply({**deliver, "envelope": {**envelope, "payload": payload}}) or unowned
    header = {**vc.as_dict(envelope.get("header")), "request_key": "self-check-a43-2"}
    forged = stack.apply({**deliver, "envelope": {**envelope, "header": header}}) or unowned
    replayed = stack.apply({**deliver, "envelope": envelope}) or unowned
    checks["sfleet_refuses_unsigned"] = (unsigned.status, unsigned.code) == (403, "signature_required")
    checks["sfleet_refuses_tampered"] = (tampered.code, forged.code) == ("payload_hash_mismatch", "bad_signature")
    checks["sfleet_replays_receipt"] = (replayed.code, replayed.body.get("replayed")) == ("applied", True)
    checks["refusals_left_no_decision"] = len(vc.as_list(vc.dig(stack.observe(), "local", "decisions"))) == 1

    old = captain.card(vc.FLEET_MAIN, "a42")
    rotate: Op = {"op": "card_rotate", "ledger": ledger, "ask_id": "a42", "what_changed": ["The plan changed"]}
    rotated = stack.apply(rotate) or unowned
    status, reply = captain.answer(old, "A", "self-check-a42-old")
    fresh = captain.card(vc.FLEET_MAIN, "a42")
    checks["old_revision_superseded"] = (
        rotated.code,
        status,
        reply.get("error"),
        reply.get("currentRev"),
        fresh.get("rev"),
    ) == ("rotated", 409, "hold_superseded", rotated.body.get("rev"), rotated.body.get("rev"))

    proof = "".join(vc.as_str(vc.as_dict(row).get("sha256")) for row in vc.as_list(fresh.get("proof"))[:1])
    ask_key = vc.global_ask_key(ledger, vc.as_int(fresh.get("epoch")), "a42")
    fetch: dict[str, JSON] = {"proofSha256": proof, "requestKey": "self-check-proof-1"}
    status, reply = captain.post(f"/captain/asks/{ask_key}/fetch-proof", fetch)
    checks["proof_fetched_by_uplink"] = (status, reply.get("answerState")) == (200, "applied")
    status, _, headers = captain.get(f"/captain/media/{proof}?realm={vc.fleet_realm(ledger)}")
    checks["html_proof_inert"] = (
        status,
        headers.get("content-security-policy"),
        headers.get("x-content-type-options"),
    ) == (200, vc.PROOF_CSP, "nosniff")

    side = captain.card(vc.FLEET_SIDE, "a42")
    stack.apply({"op": "machine_link", "machine_uid": vc.MACHINE_LAPTOP, "state": "silent"})
    quiet = captain.machines().get(vc.MACHINE_LAPTOP)
    stack.apply({"op": "clock_advance", "seconds": 60})
    stale = captain.machines()
    stack.apply({"op": "clock_advance", "seconds": 130})
    gone = captain.machines()
    status, reply = captain.answer(side, "A", "self-check-side-1")
    checks["silent_stale_offline"] = (
        quiet,
        stale.get(vc.MACHINE_LAPTOP),
        gone.get(vc.MACHINE_LAPTOP),
        gone.get(vc.MACHINE_DEVBOX),
    ) == (("connected", ["current"]), ("stale", ["stale"]), ("offline", ["offline"]), ("connected", ["current"]))
    checks["answer_refused_not_current"] = (status, reply.get("error")) == (409, "ledger_not_current")
    stack.apply({"op": "machine_link", "machine_uid": vc.MACHINE_LAPTOP, "state": "connected"})
    back = captain.machines().get(vc.MACHINE_LAPTOP)
    stack.apply({"op": "machine_link", "machine_uid": vc.MACHINE_LAPTOP, "state": "offline"})
    closed = captain.machines().get(vc.MACHINE_LAPTOP)
    checks["reconnect_then_offline"] = back == quiet and closed is not None and closed[0] != "connected"

    words = "Is the release ready to publish?"
    status, sent = captain.post("/captain/api/chat/bot-b/send", {"text": words, "clientId": "self-check-1"})
    sent_id = vc.as_str(sent.get("id"))
    mail = [(row.get("id"), row.get("sender")) for row in stack.seat_mail("bot-b")]
    checks["chat_reaches_seat_mailbox"] = status == 200 and mail == [(sent_id, ACCOUNT)]
    answer: Op = {
        "op": "seat_reply",
        "actor": "bot-b",
        "seat": "bot-b",
        "client_id": "self-check-r1",
        "text": "Yes, every check passed.",
        "answers": [sent_id],
        "quote": {"msg_id": sent_id, "text": "the release"},
    }
    said = stack.apply(answer) or unowned
    spoof = stack.apply({**answer, "actor": "bot-c", "client_id": "self-check-r2"}) or unowned
    thread = [vc.as_dict(row) for row in vc.as_list(captain.get("/captain/api/chat/bot-b")[1].get("messages"))]
    shown = [
        (row.get("from"), vc.dig(row, "quote", "text"), vc.dig(row, "receipt", "state"), row.get("answers"))
        for row in thread
    ]
    checks["seat_reply_quote_receipts"] = (said.status, spoof.status) == (200, 403) and shown == [
        ("captain", None, "read", None),
        ("bot", "the release", None, [sent_id]),
    ]

    armed = stack.apply({"op": "waiter_arm", "seat": "bot-c", "pid": 7001}) or unowned
    status, sent = captain.post("/captain/api/chat/bot-c/send", {"text": "Are you there?", "clientId": "self-check-2"})
    asked = vc.as_str(sent.get("id"))
    wake = stack.apply({"op": "waiter_wake", "seat": "bot-c"}) or unowned
    turn = stack.apply({"op": "runtime_turn", "seat": "bot-c"}) or unowned
    rows = [vc.as_dict(row) for row in vc.as_list(captain.get("/captain/api/chat/bot-c")[1].get("messages"))]
    states = [vc.dig(row, "receipt", "state") for row in rows if row.get("id") == asked]
    checks["seat_runtime_wakes_and_reads"] = (
        status == 200
        and (armed.code, wake.body.get("line"), turn.body.get("read"), states)
        == ("armed", "qd: 1 new (1 urgent)", [asked], ["read"])
        and stack.apply({"op": "meta"}) is None
    )


def self_check() -> dict[str, JSON]:
    checks: dict[str, JSON] = {}
    resets: list[JSON] = []
    started = time.monotonic()
    stack = HostedStack()
    try:
        for _ in range(3):
            began = time.monotonic()
            stack.reset(vc.SEED)
            resets.append(round(time.monotonic() - began, 3))
        run_checks(stack, checks)
    finally:
        stack.close()
    return {
        "ok": all(value is True for value in checks.values()),
        "checks": checks,
        "reset_seconds": resets,
        "total_seconds": round(time.monotonic() - started, 3),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="real_hosted")
    parser.add_argument("--self-check", action="store_true")
    chosen = parser.parse_args(argv)
    if not chosen.self_check:
        parser.print_usage()
        return 2
    summary = self_check()
    sys.stdout.write(json.dumps(summary, sort_keys=True) + "\n")
    return 0 if summary["ok"] is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
