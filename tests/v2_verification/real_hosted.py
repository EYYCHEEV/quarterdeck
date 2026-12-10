import argparse
import atexit
import contextlib
import functools
import hashlib
import hmac
import http.client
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
from verification_contract import JSON, Op, Reply

HERE = pathlib.Path(__file__).resolve().parent
REPOSITORY = HERE.parents[1]
DIST = REPOSITORY / "apps" / "quarterdeck" / "dist"
MODULES = (
    "application",
    "approval_security",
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
RUNTIME_OPS = frozenset({"waiter_arm", "waiter_kill", "waiter_wake", "runtime_turn", "seat_spool_drop", "fs_symlink"})
RUNTIME_REASON = (
    "a hosted seat has no seat runtime in Stage 4A: the qd waiter and hooks speak only the local seat directory, "
    "and the hosted transport for them is qd uplink (Component 2, Stage 4B) with a Herdr pane"
)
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
HEARTBEAT_SECONDS = 15.0
POLL_SECONDS = 0.1
BOTS_SECONDS = 20.0
SETTLE_SECONDS = 3.0
HTTP_SECONDS = 20.0
QUIET = (OSError, RuntimeError, ValueError, http.client.HTTPException)


@dataclass(frozen=True)
class Product:
    application: Any
    approval_security: Any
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


@dataclass
class Link:
    uid: str
    fleet: str
    bearer: str
    state: str = "offline"
    nonce: str = ""
    opened: int = 0
    pushed: str = ""
    pushed_at: float = 0.0
    installed: dict[str, JSON] | None = None
    uploaded: set[str] = field(default_factory=set)
    stream: http.client.HTTPConnection | None = None
    lock: threading.RLock = field(default_factory=threading.RLock)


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


def receipt_of(envelope: Mapping[str, JSON], about: Mapping[str, JSON], reply: Mapping[str, JSON], at: int) -> JSON:
    header, payload = vc.as_dict(envelope.get("header")), vc.as_dict(envelope.get("payload"))
    kind = vc.as_str(header.get("command_kind"))
    result = reply.get("result")
    detail: dict[str, JSON] = {}
    if result == "hold_superseded":
        state = "superseded"
        detail = {"current_rev": reply.get("current_rev")}
    elif result == "already_resolved":
        state = "already_resolved"
        detail = {name: reply.get(name) for name in ("by", "option", "at")}
    elif isinstance(result, str) and result in ("applied", "expired", "voided"):
        state = result
    elif isinstance(result, str) and result in ("rejected", "key_conflict"):
        state = "rejected"
        detail = {"reason": vc.as_str(reply.get("error"), result)}
    else:
        return None
    return {
        "request_key": payload.get("target_request_key") if kind.endswith("_fence") else header.get("request_key"),
        "command_kind": kind.removesuffix("_fence"),
        "ledger_id": header.get("ledger_id"),
        "epoch": header.get("epoch"),
        "ask_id": about.get("ask_id"),
        "raw_card_id": about.get("raw_card_id"),
        "answer_state": state,
        "detail": detail,
        "recorded_at_unix": at,
    }


class UplinkStandIn:
    def __init__(
        self,
        port: int,
        home: real_fleet.SfleetHome,
        bearers: Mapping[str, str],
        seed: int,
        clock: Clock,
    ) -> None:
        self._port = port
        self._home = home
        self._seed = seed
        self._clock = clock
        self._links = {uid: Link(uid, fleet, bearers[uid]) for fleet, uid in FLEET_MACHINES.items()}
        self._lock = threading.Lock()
        self._seen: dict[tuple[str, str], dict[str, JSON]] = {}
        self._fences: dict[tuple[str, str], dict[str, JSON]] = {}
        self._poller: Ticker | None = None

    def start(self) -> None:
        for uid in self._links:
            self.link(uid, "connected")
        self._poller = Ticker(POLL_SECONDS, self.sync)

    def stop(self) -> None:
        if self._poller is not None:
            self._poller.stop()
        for uid in self._links:
            self.link(uid, "offline")

    def states(self) -> dict[str, str]:
        return {uid: link.state for uid, link in self._links.items()}

    def sessions(self) -> dict[str, JSON]:
        return {uid: link.nonce for uid, link in self._links.items()}

    def installed(self) -> dict[str, JSON]:
        held = [link.installed for link in self._links.values() if link.installed is not None]
        return {vc.as_str(document.get("ledger_id")): document for document in held}

    def captured(self, uid: str, request_key: str) -> dict[str, JSON] | None:
        with self._lock:
            envelope = self._seen.get((uid, request_key))
            fence = self._fences.get((uid, request_key))
        return None if envelope is None else {"envelope": vc.clone(envelope), "fence": vc.clone(fence)}

    def keys(self) -> set[str]:
        with self._lock:
            return {key for _, key in (*self._seen, *self._fences)}

    def waits_for(self, uid: str, request_key: str) -> bool:
        link = self._links.get(uid)
        if link is None or link.stream is None:
            return False
        with self._lock:
            return link.state == "connected" or (uid, request_key) not in self._fences

    def link(self, uid: str, state: str) -> None:
        link = self._links[uid]
        closing: http.client.HTTPConnection | None = None
        with link.lock:
            before, link.state = link.state, state
            if state == "offline":
                closing, link.stream = link.stream, None
            elif link.stream is None:
                self._open(link)
            if state == "connected" and before != "connected":
                link.opened += 1
                text = f"{self._seed}:{uid}:{link.opened}"
                link.nonce = hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]
                self._push(link, self._home.snapshot(link.fleet))
        if closing is not None and closing.sock is not None:
            with contextlib.suppress(OSError):
                closing.sock.shutdown(socket.SHUT_RDWR)
            closing.close()

    def sync(self, force: bool = False) -> None:
        for link in self._links.values():
            with link.lock, contextlib.suppress(real_fleet.SfleetRefusedError, TimeoutError):
                if link.state == "connected":
                    self._catch_up(link, force)

    def _catch_up(self, link: Link, force: bool = False) -> None:
        document = self._home.snapshot(link.fleet)
        due = force or time.monotonic() - link.pushed_at >= HEARTBEAT_SECONDS
        if due or document.get("digest") != link.pushed:
            self._push(link, document)

    def _open(self, link: Link) -> None:
        connection = http.client.HTTPConnection("127.0.0.1", self._port, timeout=HTTP_SECONDS)
        connection.request("GET", "/bot/fleet/commands", headers={"Authorization": f"Bearer {link.bearer}"})
        response = connection.getresponse()
        if response.status != 200 or response.fp.readline() != b": keepalive\n" or response.fp.readline() != b"\n":
            connection.close()
            return
        if connection.sock is not None:
            connection.sock.settimeout(None)
        link.stream = connection
        threading.Thread(target=self._listen, args=(link, response), name="v3-uplink", daemon=True).start()

    def _listen(self, link: Link, response: http.client.HTTPResponse) -> None:
        with contextlib.suppress(*QUIET):
            for kind, data in frames(response):
                record = vc.as_dict(data)
                envelope = vc.as_dict(record.get("command")) if kind == "command" else record
                with link.lock:
                    self._note(link, envelope)
                    if link.state == "connected":
                        self._deliver(link, envelope, vc.as_str(record.get("note")))

    def _note(self, link: Link, envelope: dict[str, JSON]) -> None:
        kind = vc.as_str(vc.dig(envelope, "header", "command_kind"))
        with self._lock:
            if kind.endswith("_fence"):
                self._fences[link.uid, vc.as_str(vc.dig(envelope, "payload", "target_request_key"))] = envelope
            else:
                self._seen[link.uid, vc.as_str(vc.dig(envelope, "header", "request_key"))] = envelope

    def _token(self, link: Link, payload: Mapping[str, JSON]) -> str | None:
        shown = (payload.get("raw_card_id"), payload.get("rev"), payload.get("offer_hash"))
        for ask in vc.as_list(self._home.snapshot(link.fleet).get("asks")):
            card = vc.as_dict(vc.as_dict(ask).get("card"))
            live = (card.get("raw_card_id"), card.get("rev"), card.get("offer_hash"))
            if vc.as_dict(ask).get("id") == payload.get("ask_id") and live == shown:
                return self._home.hold_tokens(link.fleet).get(vc.as_str(payload.get("ask_id")))
        return None

    def _deliver(self, link: Link, envelope: dict[str, JSON], note: str) -> None:
        header, payload = vc.as_dict(envelope.get("header")), vc.as_dict(envelope.get("payload"))
        kind = vc.as_str(header.get("command_kind"))
        if self._home.fleet_of(vc.as_str(header.get("ledger_id"))) != link.fleet:
            return
        request: dict[str, JSON] = {"op": kind, "command": envelope}
        if kind == "card_resolve":
            request.update(local_hold_token=self._token(link, payload), note=note)
        reply = self._home.call(link.fleet, request, "uplink")
        self._catch_up(link)
        key = vc.as_str(payload.get("target_request_key") if kind.endswith("_fence") else header.get("request_key"))
        if kind == "fetch_proof" and reply.get("result") == "applied":
            self._upload(link, f"request_key={key}", pathlib.Path(vc.as_str(reply.get("proof_path"))))
            return
        with self._lock:
            about = vc.as_dict(self._seen.get((link.uid, key), envelope).get("payload"))
        receipt = receipt_of(envelope, about, reply, int(self._clock()))
        if receipt is not None:
            bearer_call(self._port, link.bearer, "POST", "/bot/fleet/answer-receipt", receipt)

    def _upload(self, link: Link, query: str, path: pathlib.Path) -> bool:
        status, _ = bearer_call(self._port, link.bearer, "POST", f"/bot/media?{query}", data=path.read_bytes())
        return status == 200

    def _push(self, link: Link, document: dict[str, JSON]) -> None:
        body: JSON = {"session_nonce": link.nonce, "snapshot": document}
        status, ack = bearer_call(self._port, link.bearer, "POST", "/bot/fleet/snapshot", body)
        link.pushed, link.pushed_at = vc.as_str(document.get("digest")), time.monotonic()
        if status == 200 and ack.get("outcome") in ("bind", "advance", "refresh"):
            link.installed = document
            ledger_id = vc.as_str(document.get("ledger_id"))
            for ask in vc.as_list(document.get("asks")):
                ask_id = vc.as_str(vc.as_dict(ask).get("id"))
                for proof in vc.as_list(vc.dig(ask, "card", "proof")):
                    sha = vc.as_str(vc.as_dict(proof).get("sha256"))
                    path = None if sha in link.uploaded else self._home.proof_path(link.fleet, ask_id, sha)
                    if path is not None and self._upload(link, f"ledger_id={ledger_id}", path):
                        link.uploaded.add(sha)
        for fence in vc.as_list(ack.get("fences")):
            self._note(link, vc.as_dict(fence))
            self._deliver(link, vc.as_dict(fence), "")


@dataclass
class Run:
    folder: pathlib.Path
    app: Any
    updates: Any
    mailbox: Any
    boxes: dict[str, Any]
    home: real_fleet.SfleetHome
    uplink: UplinkStandIn
    bots: Ticker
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
        seed = secrets.token_bytes(32)
        self._signing.write_bytes(seed.hex().encode("ascii") + b"\n")
        os.chmod(self._signing, 0o400)
        self._key = (KEY_ID, str(self._shop.signer.public_key(seed).hex()))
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
        home = real_fleet.SfleetHome(folder / "f")
        machines = {name: bearer for name, bearer in self._bearers.items() if name.startswith("machine:")}
        uplink = UplinkStandIn(
            self._port,
            home,
            {name.removeprefix("machine:"): bearer for name, bearer in machines.items()},
            seed,
            self._clock,
        )
        self._run = Run(
            folder,
            app,
            updates,
            mailbox,
            {seat: box(seat)[0] for seat in SEATS},
            home,
            uplink,
            Ticker(BOTS_SECONDS, functools.partial(self._write_bots, bots)),
        )
        home.start(bridge_pid=None, command_key=self._key, machines=FLEET_MACHINES, commander_home="hosted")
        uplink.start()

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
        steps = (
            run.uplink.stop,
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
            atexit.unregister(self.close)
            shutil.rmtree(self._root, ignore_errors=True)

    def _live(self) -> Run:
        if self._run is None:
            raise RuntimeError("the hosted stack is not started: call reset first")
        return self._run

    def apply(self, op: Op) -> Reply | None:
        kind = op.get("op")
        if isinstance(kind, str) and kind in RUNTIME_OPS:
            return Reply(0, "unsupported", {"reason": RUNTIME_REASON})
        owned: dict[str, Callable[[Run, Op], Reply]] = {
            "uplink_capture": self._capture,
            "sock_call": self._sock_call,
            "spool_drop": self._spool_drop,
            "card_rotate": self._card_rotate,
            "clock_advance": self._clock_advance,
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
        found = run.uplink.captured(actor.removeprefix("machine:"), key)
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
        run.uplink.sync()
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
        run.uplink.sync()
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
        run.uplink.sync()
        return Reply(200, "rotated", {"rev": rev})

    def _clock_advance(self, run: Run, op: Op) -> Reply:
        seconds = op.get("seconds")
        if not isinstance(seconds, int) or isinstance(seconds, bool) or not 0 <= seconds <= CLOCK_LIMIT:
            raise RefusedError(400, "bad_request")
        if op.get("same_sweep") is not True:
            run.app.v2.bots.sweep()
        self._clock.advance(seconds)
        run.uplink.sync(force=True)
        run.app.v2.bots.sweep()
        self._settle(run)
        with self._refresh:
            run.updates.check_once()
        return Reply(200, "clock", {"now": int(self._clock())})

    def _machine_link(self, run: Run, op: Op) -> Reply:
        uid, state = op.get("machine_uid"), op.get("state")
        if not isinstance(uid, str) or uid not in FLEET_MACHINES.values() or state not in LINK_STATES:
            raise RefusedError(400, "bad_request")
        if state == "offline":
            self._clock.advance(1)
        run.uplink.link(uid, vc.as_str(state))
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
                and run.uplink.waits_for(held.machine_uid, held.request_key)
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
            run.uplink.sync()
        self._settle(run)
        store = run.app.v2.store
        pending: dict[str, JSON] = {}
        run.keys.update(held.request_key for held in store.pending_commands())
        run.keys.update(run.uplink.keys())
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
        seats: dict[str, JSON] = {seat: {"holders": [], "spool": [], "pty_writes": 0, "health": []} for seat in SEATS}
        return {
            "clock": int(self._clock()),
            "snapshots": run.uplink.installed(),
            "local": {
                "seats": seats,
                "pending": pending,
                "hold_tokens": tokens,
                "secrets": secret,
                "sessions": run.uplink.sessions(),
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
    status, _, headers = captain.get(f"/captain/media/{proof}")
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

    runtime = stack.apply({"op": "waiter_arm", "seat": "bot-a", "pid": 1}) or unowned
    checks["runtime_ops_unsupported"] = runtime.code == "unsupported" and stack.apply({"op": "meta"}) is None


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
