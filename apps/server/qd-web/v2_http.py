import contextlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import application
import approval_app
import approval_security
import bot_routes
import captain_v2
import cards
import media_rules
import signer
import v2_live
import v2_media
import v2_store
from media_store import backends

STATE_FILE = "state.db"
PROJECTION_FILE = "projection.db"
BLOB_FOLDER = "blobs"
SIGNING_KEY_FILE = "QD_SIGNING_KEY_FILE"
SIGNING_KEY_ID = "QD_SIGNING_KEY_ID"
DEFAULT_KEY_ID = "qd-web-1"
SWEEP_SECONDS = 1.0
BODY_TIMEOUT = 5.0
DRAIN_SECONDS = 5.0
MEDIA_ITEM = re.compile(r"/captain/media/([0-9a-f]{64})")
MEDIA_PREFIX = "/captain/media/"
UPLOAD_PATH = "/captain/media"
CSRF_HEADER = "X-Csrf-Token"
CAPTAIN_REALM = backends.CAPTAIN_REALM
CLOSE_FLAG = "close_connection"
JSON_TYPE = "application/json; charset=utf-8"
EVENT_HEADERS = (
    ("Content-Type", "text/event-stream; charset=utf-8"),
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Accel-Buffering", "no"),
)
HANDLED = (
    v2_live.RouteRefusedError,
    application.AuthenticationRequiredError,
    approval_security.ApprovalRefusedError,
    v2_store.StoreRefusedError,
    v2_media.MediaRefusedError,
    signer.SignerRefusedError,
    cards.CardRefusedError,
    sqlite3.Error,
    OSError,
)


def response(reply: v2_live.Reply) -> approval_app.Response:
    body = b""
    if reply.payload is not None:
        body = json.dumps(reply.payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    headers = approval_app.ApprovalApplication._security_headers(JSON_TYPE)
    given = {name.lower() for name, _ in reply.headers}
    headers = [pair for pair in headers if pair[0].lower() not in given]
    headers.extend(reply.headers)
    if "content-length" not in given:
        headers.append(("Content-Length", str(len(body))))
    return approval_app.Response(reply.status, tuple(headers), body)


def refusal(status: int, code: str) -> approval_app.Response:
    return response(v2_live.Reply(status, {"error": code}))


def failure(error: BaseException) -> approval_app.Response:
    if isinstance(error, v2_live.RouteRefusedError):
        return response(error.reply())
    if isinstance(error, (application.AuthenticationRequiredError, application.SessionRefused)):
        return refusal(401, "session")
    if isinstance(error, approval_security.ApprovalRateLimitedError):
        return refusal(429, "rate")
    if isinstance(error, approval_security.FreshSignInRequiredError):
        return application.CardApplication._failure(error)
    if isinstance(error, approval_security.ApprovalRefusedError):
        return refusal(403, "forbidden")
    if isinstance(
        error,
        (
            v2_store.StoreRefusedError,
            v2_media.MediaRefusedError,
            signer.SignerRefusedError,
            cards.CardRefusedError,
        ),
    ):
        return refusal(400, "bad_request")
    return refusal(503, "unavailable")


def load_signer(environment: Mapping[str, str]) -> signer.CommandSigner | None:
    path = environment.get(SIGNING_KEY_FILE)
    if not path or not os.path.lexists(path):
        return None
    return signer.CommandSigner.load(path, environment.get(SIGNING_KEY_ID) or DEFAULT_KEY_ID)


def open_seat_cards(snapshot: Mapping[str, Any]) -> list[tuple[str, int]]:
    found: list[tuple[str, int]] = []
    for project in snapshot.get("projects", ()):
        for lane in project.get("lanes", ()):
            for card in lane.get("cards", ()):
                if card.get("state") != "open":
                    continue
                try:
                    sent = datetime.fromisoformat(card["changed-at"]).timestamp()
                except (KeyError, TypeError, ValueError):
                    continue
                found.append((str(card["id"]), int(sent)))
    return found


def as_post(request: object) -> object:
    if not isinstance(request, approval_app.Request):
        raise approval_security.ApprovalRefusedError("request is invalid")
    return approval_app.Request("POST", request.path, request.headers, request.body, request.peer)


def stale() -> Exception:
    return approval_security.FreshSignInRequiredError("Fresh sign-in is required")


def write_response(
    handler: BaseHTTPRequestHandler,
    answer: approval_app.Response,
    *,
    head: bool = False,
) -> None:
    handler.send_response_only(answer.status)
    for name, value in answer.headers:
        handler.send_header(name, value)
    handler.end_headers()
    if answer.body and not head:
        handler.wfile.write(answer.body)


def write_stream(
    handler: BaseHTTPRequestHandler,
    status: int,
    headers: Sequence[tuple[str, str]],
    chunks: Iterator[bytes],
) -> None:
    handler.send_response_only(status)
    for name, value in headers:
        handler.send_header(name, value)
    handler.end_headers()
    try:
        for chunk in chunks:
            handler.wfile.write(chunk)
            handler.wfile.flush()
    except OSError:
        return
    finally:
        closer = getattr(chunks, "close", None)
        if closer is not None:
            closer()


def content_length(handler: BaseHTTPRequestHandler) -> int:
    lengths = handler.headers.get_all("Content-Length", [])
    if handler.headers.get("Transfer-Encoding") is not None or len(lengths) > 1:
        raise v2_live.RouteRefusedError(400, "bad_request")
    raw = lengths[0] if lengths else "0"
    if not raw.isascii() or not raw.isdigit() or len(raw) > 12:
        raise v2_live.RouteRefusedError(400, "bad_request")
    return int(raw)


def read_body(handler: BaseHTTPRequestHandler, length: int) -> bytes:
    handler.connection.settimeout(BODY_TIMEOUT)
    body = handler.rfile.read(length) if length else b""
    if len(body) != length:
        raise v2_live.RouteRefusedError(400, "bad_request")
    return body


class Hosted:
    def __init__(
        self,
        state_dir: str | os.PathLike[str],
        gate: Any,
        updates: Any,
        *,
        addressed: Callable[[str, str], bool],
        command_signer: signer.CommandSigner | None,
        clock: Callable[[], float] = time.time,
        wait_seconds: float = captain_v2.WAIT_SECONDS,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        root = Path(state_dir)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.gate = gate
        self.store = v2_store.V2Store(root / STATE_FILE, root / PROJECTION_FILE, clock=clock)
        self.store.reset_streams()
        self.media = v2_media.MediaFiles(root / BLOB_FOLDER)
        self.backend = v2_media.backend_from({} if environment is None else environment, self.store.catalog, root)
        self.hub = v2_live.CommandHub()
        self.events = v2_live.CaptainEvents(updates)
        self.bots = bot_routes.BotRoutes(
            self.store,
            self.media,
            self.hub,
            backend=self.backend,
            addressed=addressed,
            clock=clock,
        )
        self.captain = captain_v2.CaptainRoutes(
            self.store,
            gate,
            command_signer,
            dispatch=self._dispatch,
            disconnect=self.hub.close,
            as_post=as_post,
            stale=stale,
            seat_cards=lambda: open_seat_cards(updates.snapshot()),
            clock=clock,
            wait_seconds=wait_seconds,
        )
        self.store.set_notify(self._notify)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _dispatch(self, machine_uid: str, data: Mapping[str, object]) -> int:
        return self.hub.publish(machine_uid, "command", dict(data))

    def _notify(self, kind: str, data: dict[str, object]) -> None:
        if kind == "answer":
            self.captain.notice()
        self.events.emit(kind, data)

    def allowed(self, path: str) -> str | None:
        return self.captain.allowed(path)

    def handle(self, request: approval_app.Request, path: str) -> approval_app.Response:
        try:
            if request.method != "GET":
                kind = bot_routes.header(request.headers, "content-type")
                if kind != "application/json":
                    self.gate.admit_post(request)
                    raise v2_live.RouteRefusedError(400, "bad_request")
            reply = self.captain.handle(request.method, path, bytes(request.body), request)
        except HANDLED as error:
            return failure(error)
        return response(reply)

    def intercept(self, handler: BaseHTTPRequestHandler) -> bool:
        parsed = urlsplit(handler.path)
        bot = self.bots.owns(parsed.path)
        owned = parsed.path == UPLOAD_PATH or parsed.path.startswith(MEDIA_PREFIX)
        if not bot and not owned:
            return False
        try:
            if bot:
                self._bot(handler, parsed.path, parsed.query)
            elif parsed.path == UPLOAD_PATH:
                self._upload(handler, parsed.query)
            else:
                self._media(handler, parsed.path, parsed.query)
        except (OSError, sqlite3.Error):
            setattr(handler, CLOSE_FLAG, True)
        return True

    def _bot(self, handler: BaseHTTPRequestHandler, path: str, query: str) -> None:
        headers = dict(handler.headers.items())
        method = handler.command
        head = method == "HEAD"
        setattr(handler, CLOSE_FLAG, True)
        try:
            length = content_length(handler)
            if path == bot_routes.COMMANDS_PATH and method == "GET":
                frames = self.bots.commands(headers)
                write_stream(
                    handler,
                    200,
                    EVENT_HEADERS,
                    (text.encode("utf-8") for text in frames),
                )
                return
            if path == bot_routes.MEDIA_PATH and method == "POST":
                if length > media_rules.MAX_MEDIA_BYTES:
                    raise v2_live.RouteRefusedError(413, "too_large")
                handler.connection.settimeout(BODY_TIMEOUT)
                reply = self.bots.upload(headers, query, handler.rfile, length)
            elif path in (bot_routes.COMMANDS_PATH, bot_routes.MEDIA_PATH):
                allowed = bot_routes.ROUTES[path]
                reply = v2_live.Reply(405, {"error": "method not allowed"}, (("Allow", allowed),))
            else:
                if length > bot_routes.JSON_LIMIT:
                    raise v2_live.RouteRefusedError(413, "too_large")
                if query:
                    raise v2_live.RouteRefusedError(400, "bad_request")
                body = read_body(handler, length)
                reply = self.bots.handle(method, path, headers, body)
        except HANDLED as error:
            write_response(handler, failure(error), head=head)
            return
        write_response(handler, response(reply), head=head)

    def _upload(self, handler: BaseHTTPRequestHandler, query: str) -> None:
        setattr(handler, CLOSE_FLAG, True)
        if handler.command != "POST":
            refused = v2_live.Reply(405, {"error": "method not allowed"}, (("Allow", "POST"),))
            write_response(handler, response(refused), head=handler.command == "HEAD")
            return
        try:
            request = approval_app.Request(
                "POST",
                handler.path,
                dict(handler.headers.items()),
                bytearray(),
                handler.client_address[0],
            )
            csrf = handler.headers.get(CSRF_HEADER)
            if csrf is None or query:
                self.gate.admit_post(request)
                raise v2_live.RouteRefusedError(400, "bad_request")
            owner = self.gate.authorize_post(request, csrf)
            length = content_length(handler)
            if length == 0:
                raise v2_live.RouteRefusedError(400, "bad_request")
            if length > media_rules.MAX_MEDIA_BYTES:
                raise v2_live.RouteRefusedError(413, "too_large")
            handler.connection.settimeout(BODY_TIMEOUT)
            kept = self.bots.keep(handler.rfile, length, v2_media.Target(CAPTAIN_REALM, True, None, None))
            stored = {name: value for name, value in dict(kept.payload).items() if name != "realm"}
            reply = v2_live.Reply(200, {**stored, "csrf": self.gate.issue_csrf(owner)})
        except HANDLED as error:
            write_response(handler, failure(error))
            return
        write_response(handler, response(reply))

    def _media(self, handler: BaseHTTPRequestHandler, path: str, query: str) -> None:
        head = handler.command == "HEAD"
        try:
            item = MEDIA_ITEM.fullmatch(path)
            if item is None:
                raise v2_live.RouteRefusedError(404, "not_found")
            if handler.command not in ("GET", "HEAD"):
                write_response(
                    handler,
                    response(
                        v2_live.Reply(
                            405,
                            {"error": "method not allowed"},
                            (("Allow", "GET, HEAD"),),
                        )
                    ),
                )
                return
            if content_length(handler):
                raise v2_live.RouteRefusedError(400, "bad_request")
            request = approval_app.Request(
                "GET",
                handler.path,
                dict(handler.headers.items()),
                bytearray(),
                handler.client_address[0],
            )
            self.gate.authenticate(request)
            sha256 = item.group(1)
            flags = parse_qsl(query, keep_blank_values=True)
            named = dict(flags)
            blob = self.store.blob(sha256, named.get("realm", CAPTAIN_REALM))
            if blob is None or (blob.path is not None and not self.media.path(sha256).is_file()):
                raise v2_live.RouteRefusedError(404, "not_found")
            if not set(named) <= {"download", "realm"} or len(named) != len(flags):
                raise v2_live.RouteRefusedError(400, "bad_request")
            download = named.get("download") == "1"
            if blob.path is None and not head:
                try:
                    moved = self.backend.serve(blob.realm, sha256, download=download)
                except backends.MediaError:
                    raise v2_live.RouteRefusedError(404, "not_found") from None
                write_stream(handler, moved.status, moved.headers, moved.body)
                return
            try:
                span = None
                if blob.path is not None:
                    span = media_rules.parse_range(handler.headers.get("Range"), blob.size_bytes)
            except media_rules.RangeRefusedError:
                write_response(
                    handler,
                    response(
                        v2_live.Reply(
                            416,
                            {"error": "range"},
                            (("Content-Range", f"bytes */{blob.size_bytes}"),),
                        )
                    ),
                    head=head,
                )
                return
            headers = media_rules.response_headers(
                blob.mime,
                blob.size_bytes,
                span,
                download=download,
                sha256=sha256,
            )
            chunks: Iterator[bytes] = iter(())
            if not head:
                chunks = self.media.chunks(sha256, span, inert=media_rules.shown_inert(blob.mime, download))
        except HANDLED as error:
            write_response(handler, failure(error), head=head)
            return
        write_stream(handler, 200 if span is None else 206, headers, chunks)

    def _run(self) -> None:
        while not self._stop.wait(SWEEP_SECONDS):
            try:
                self.bots.sweep()
            except (sqlite3.Error, OSError) as error:
                with contextlib.suppress(OSError, ValueError):
                    sys.stderr.write(f"QD_V2_SWEEP_FAILED cause={type(error).__name__}\n")

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="quarterdeck-v2-sweeper", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.hub.drain(DRAIN_SECONDS)
        thread = self._thread
        if thread is not None:
            thread.join()
        self._thread = None
        self.store.close()
