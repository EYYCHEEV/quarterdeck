import json
import re
import threading
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, unquote

import localguard
import media_rules
from fleetdesk import ASK, FLEET_CARD, SEAT_CARD, FleetDesk
from localbundle import Bundle
from localchat import ChatDesk
from localevents import EventFeed
from localmedia import BlobStore, MediaRefusedError
from localstore import LocalStore
from localwire import FEATURES, SEAT_ID, THEMES, Json, RefusedError

BODY_BYTES = 1024 * 1024
TARGET = re.compile(r"/[\x21-\x7e]*")
LENGTH = re.compile(r"[0-9]{1,10}")
METHODS = ("GET", "HEAD", "POST", "PUT")
SESSION = ("POST", "/captain/api/session")
META = ("GET", "/captain/api/meta")
PREFERENCES = ("GET", "/captain/api/preferences")
SET_PREFERENCES = ("PUT", "/captain/api/preferences")
FLEETS = ("GET", "/captain/fleets")
CARDS = ("GET", "/captain/cards")
ANSWER = ("POST", "/captain/cards/{id}/answer")
RANK = ("POST", "/captain/asks/{id}/rank")
FETCH_PROOF = ("POST", "/captain/asks/{id}/fetch-proof")
CHATS = ("GET", "/captain/api/chats")
THREAD = ("GET", "/captain/api/chat/{seat_id}")
SEND = ("POST", "/captain/api/chat/{seat_id}/send")
FORWARD = ("POST", "/captain/api/chat/{seat_id}/forward")
MEDIA = ("GET", "/captain/media/{sha256}")
UPLOAD = ("POST", "/captain/media")
CSRF_HEADER = "x-csrf-token"
CAPTAIN_REALM = "captain"
EVENTS = ("GET", "/captain/events")
ROUTES = (
    META,
    PREFERENCES,
    SET_PREFERENCES,
    FLEETS,
    CARDS,
    ANSWER,
    RANK,
    FETCH_PROOF,
    CHATS,
    THREAD,
    SEND,
    FORWARD,
    MEDIA,
    UPLOAD,
    EVENTS,
)
NONE: frozenset[str] = frozenset()
BODIES = {
    SESSION: (frozenset({"bootstrap"}), NONE),
    SET_PREFERENCES: (frozenset({"theme", "csrf"}), NONE),
    ANSWER: (
        frozenset({"rev", "offerHash", "pick", "note", "requestKey", "csrf"}),
        NONE,
    ),
    RANK: (frozenset({"captainRank", "requestKey", "csrf"}), NONE),
    FETCH_PROOF: (frozenset({"proofSha256", "requestKey", "csrf"}), NONE),
    SEND: (
        frozenset({"text", "clientId", "csrf"}),
        frozenset({"quote", "attachments", "forwardedFrom"}),
    ),
    FORWARD: (frozenset({"fromSeatId", "messageId", "clientId", "csrf"}), NONE),
}
QUERIES = {
    THREAD: frozenset({"before", "after"}),
    MEDIA: frozenset({"download", "realm"}),
}
PARAMETERS = {
    "seat_id": (SEAT_ID,),
    "sha256": (media_rules.SHA256,),
    "card": (FLEET_CARD, SEAT_CARD),
    "ask": (ASK,),
}
BASE_HEADERS = (
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
)

Stream = Callable[[threading.Event], Iterator[bytes]]


@dataclass(frozen=True)
class Request:
    method: str
    target: str
    headers: Sequence[tuple[str, str]]
    read: Callable[[int], bytes]


@dataclass
class Response:
    status: int
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""
    stream: Stream | None = None


@dataclass(frozen=True)
class Call:
    request: Request
    session: localguard.Session
    value: str
    query: dict[str, str]
    body: Json


def _json(status: int, payload: object) -> Response:
    packed = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    headers = [("Content-Type", "application/json")]
    return Response(status, headers, packed.encode("utf-8"))


def _refusal(refusal: RefusedError) -> Response:
    response = _json(refusal.status, {"error": refusal.code, **refusal.extra})
    response.headers.extend(refusal.headers)
    return response


def _captured(template: str, parts: list[str]) -> str | None:
    wanted = template.split("/")[1:]
    if len(wanted) != len(parts):
        return None
    value = ""
    for want, part in zip(wanted, parts, strict=True):
        if not want.startswith("{"):
            if want != part:
                return None
            continue
        name = want[1:-1]
        if name == "id":
            name = "card" if wanted[1] == "cards" else "ask"
        if all(pattern.fullmatch(part) is None for pattern in PARAMETERS[name]):
            return None
        value = part
    return value


def _query(query: str, allowed: frozenset[str]) -> dict[str, str]:
    if not query:
        return {}
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True, errors="strict")
    except ValueError:
        raise RefusedError(400, "bad_request") from None
    asked = dict(pairs)
    if len(asked) != len(pairs) or not set(asked) <= allowed:
        raise RefusedError(400, "bad_request")
    return asked


def read_body(request: Request) -> Json:
    headers = request.headers
    if localguard.header_values(headers, "transfer-encoding"):
        raise RefusedError(400, "bad_request")
    lengths = localguard.header_values(headers, "content-length")
    if len(lengths) != 1 or LENGTH.fullmatch(lengths[0]) is None:
        raise RefusedError(400, "bad_request")
    length = int(lengths[0])
    if length > BODY_BYTES:
        raise RefusedError(413, "too_large")
    kinds = localguard.header_values(headers, "content-type")
    if len(kinds) != 1:
        raise RefusedError(400, "bad_request")
    if kinds[0].partition(";")[0].strip().lower() != "application/json":
        raise RefusedError(400, "bad_request")
    raw = request.read(length)
    if len(raw) != length:
        raise RefusedError(400, "bad_request")
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        raise RefusedError(400, "bad_request") from None
    if not isinstance(body, dict):
        raise RefusedError(400, "bad_request")
    return body


class LocalApp:
    def __init__(
        self,
        *,
        store: LocalStore,
        sessions: localguard.Sessions,
        chat: ChatDesk,
        fleet: FleetDesk,
        blobs: BlobStore,
        feed: EventFeed,
        bundle: Bundle | None = None,
    ) -> None:
        self.port = 0
        self._store = store
        self._sessions = sessions
        self._chat = chat
        self._fleet = fleet
        self._blobs = blobs
        self._feed = feed
        self._bundle = bundle
        self._handlers: dict[tuple[str, str], Callable[[Call], Response]] = {
            META: self._meta,
            PREFERENCES: self._preferences,
            SET_PREFERENCES: self._set_preferences,
            FLEETS: self._fleets,
            CARDS: self._cards,
            ANSWER: self._answer,
            RANK: self._rank,
            FETCH_PROOF: self._fetch_proof,
            CHATS: self._chats,
            THREAD: self._thread,
            SEND: self._send,
            FORWARD: self._forward,
            MEDIA: self._media,
            EVENTS: self._events,
        }

    def wake(self) -> None:
        self._store.wake()

    def handle(self, request: Request) -> Response:
        try:
            host = localguard.check_host(request.headers, self.port)
            if request.method not in METHODS:
                raise RefusedError(405, "method_not_allowed")
            localguard.check_fetch(request.method, request.headers, host)
            response = self._routed(request)
        except RefusedError as refusal:
            response = _refusal(refusal)
        return self._finished(request, response)

    def _finished(self, request: Request, response: Response) -> Response:
        named = {name.lower() for name, _ in response.headers}
        response.headers.extend(pair for pair in BASE_HEADERS if pair[0].lower() not in named)
        if response.stream is None:
            response.headers.append(("Content-Length", str(len(response.body))))
        if request.method == "HEAD":
            response.body, response.stream = b"", None
        return response

    def _routed(self, request: Request) -> Response:
        if TARGET.fullmatch(request.target) is None or "#" in request.target:
            raise RefusedError(400, "bad_request")
        path, _, query = request.target.partition("?")
        try:
            parts = [unquote(part, errors="strict") for part in path.split("/")[1:]]
        except ValueError:
            raise RefusedError(404, "not_found") from None
        method = "GET" if request.method == "HEAD" else request.method
        if (method, path) == SESSION:
            return self._session(request)
        allowed = path == SESSION[1]
        for route in ROUTES:
            value = _captured(route[1], parts)
            if value is None:
                continue
            if route[0] == method:
                return self._called(request, route, value, query)
            allowed = True
        if allowed:
            raise RefusedError(405, "method_not_allowed")
        if method == "GET" and self._bundle is not None and not query:
            return self._static(request, self._bundle, path)
        raise RefusedError(404, "not_found")

    def _called(self, request: Request, route: tuple[str, str], value: str, query: str) -> Response:
        session = self._sessions.find(request.headers)
        if session is None:
            raise RefusedError(401, "session")
        if request.method == "HEAD" and route == EVENTS:
            raise RefusedError(405, "method_not_allowed")
        if route == UPLOAD:
            return self._upload(request, session, query)
        asked = _query(query, QUERIES.get(route, NONE))
        body: Json = {}
        if route in BODIES:
            body = read_body(request)
            if not localguard.Sessions.csrf_ok(session, body.get("csrf")):
                raise RefusedError(403, "forbidden")
            required, optional = BODIES[route]
            if not required <= set(body) <= required | optional:
                raise RefusedError(400, "bad_request")
        return self._handlers[route](Call(request, session, value, asked, body))

    def _session(self, request: Request) -> Response:
        body = read_body(request)
        if set(body) != BODIES[SESSION][0]:
            raise RefusedError(400, "bad_request")
        session = self._sessions.exchange(body["bootstrap"])
        if session is None:
            raise RefusedError(403, "forbidden")
        response = _json(200, {"csrf": session.csrf})
        response.headers.append(("Set-Cookie", localguard.session_cookie(session)))
        return response

    def _upload(self, request: Request, session: localguard.Session, query: str) -> Response:
        headers = request.headers
        offered = localguard.header_values(headers, CSRF_HEADER)
        if len(offered) != 1 or not localguard.Sessions.csrf_ok(session, offered[0]):
            raise RefusedError(403, "forbidden")
        lengths = localguard.header_values(headers, "content-length")
        if query or localguard.header_values(headers, "transfer-encoding"):
            raise RefusedError(400, "bad_request")
        if len(lengths) != 1 or LENGTH.fullmatch(lengths[0]) is None:
            raise RefusedError(400, "bad_request")
        try:
            blob = self._blobs.ingest(request.read, int(lengths[0]), CAPTAIN_REALM, clean=True)
        except MediaRefusedError as refused:
            if refused.code == "too_large":
                raise RefusedError(413, "too_large") from None
            raise RefusedError(400, "bad_request") from None
        reply = {"sha256": blob.sha256, "mime": blob.mime, "size": blob.size_bytes, "csrf": session.csrf}
        return _json(200, reply)

    def _static(self, request: Request, bundle: Bundle, path: str) -> Response:
        entry = bundle.find(path)
        if entry is None:
            raise RefusedError(404, "not_found")
        headers = [
            ("Content-Type", entry.content_type),
            ("Cache-Control", entry.cache),
            ("Content-Security-Policy", bundle.csp),
            ("X-Frame-Options", "DENY"),
        ]
        if entry.etag is None:
            return Response(200, headers, entry.body)
        headers.append(("ETag", entry.etag))
        offered = {
            item.strip().removeprefix("W/")
            for value in localguard.header_values(request.headers, "if-none-match")
            for item in value.split(",")
        }
        if entry.etag in offered:
            return Response(304, headers)
        return Response(200, headers, entry.body)

    def _theme(self) -> tuple[str, int | None]:
        held = self._store.preference("theme")
        if held is None or held[0] not in THEMES:
            return "system", None
        return str(held[0]), held[1]

    def _meta(self, call: Call) -> Response:
        return _json(
            200,
            {
                "mode": "local",
                "auth": "loopback-cookie",
                "oneWayPolicy": self._fleet.policy,
                "machines": self._fleet.machines(),
                "features": list(FEATURES),
                "preferences": {"theme": self._theme()[0]},
                "csrf": call.session.csrf,
            },
        )

    def _preferences(self, call: Call) -> Response:
        theme, updated_at = self._theme()
        return _json(
            200,
            {
                "preferences": {"theme": theme},
                "updatedAt": updated_at,
                "csrf": call.session.csrf,
            },
        )

    def _set_preferences(self, call: Call) -> Response:
        theme = call.body["theme"]
        if not isinstance(theme, str) or theme not in THEMES:
            raise RefusedError(400, "bad_request")
        self._store.set_preference("theme", theme)
        return self._preferences(call)

    def _fleets(self, call: Call) -> Response:
        return _json(200, {**self._fleet.fleets(), "csrf": call.session.csrf})

    def _cards(self, call: Call) -> Response:
        cards = self._fleet.seat_cards()
        return _json(200, {"cards": cards, "csrf": call.session.csrf})

    def _answer(self, call: Call) -> Response:
        reply = self._fleet.answer(call.value, call.body)
        return _json(200, {**reply, "csrf": call.session.csrf})

    def _rank(self, call: Call) -> Response:
        reply = self._fleet.rank(call.value, call.body)
        return _json(200, {**reply, "csrf": call.session.csrf})

    def _fetch_proof(self, call: Call) -> Response:
        reply = self._fleet.fetch_proof(call.value, call.body)
        return _json(200, {**reply, "csrf": call.session.csrf})

    def _chats(self, _call: Call) -> Response:
        return _json(200, self._chat.rows())

    def _thread(self, call: Call) -> Response:
        before, after = call.query.get("before"), call.query.get("after")
        return _json(200, self._chat.thread(call.value, before, after))

    def _send(self, call: Call) -> Response:
        message = self._chat.send(call.value, call.body)
        return _json(200, {**message, "csrf": call.session.csrf})

    def _forward(self, call: Call) -> Response:
        message = self._chat.forward(call.value, call.body)
        return _json(200, {**message, "csrf": call.session.csrf})

    def _media(self, call: Call) -> Response:
        download = call.query.get("download")
        if download not in (None, "1"):
            raise RefusedError(400, "bad_request")
        ranges = localguard.header_values(call.request.headers, "range")
        realm = call.query.get("realm", CAPTAIN_REALM)
        served = self._blobs.serve(call.value, realm, ranges, download=download == "1")
        return Response(served.status, served.headers, stream=lambda _stop: served.chunks)

    def _events(self, call: Call) -> Response:
        offered = localguard.header_values(call.request.headers, "last-event-id")
        last = None if not offered else offered[0] if len(offered) == 1 else ""
        headers = [("Content-Type", "text/event-stream"), ("X-Accel-Buffering", "no")]
        return Response(200, headers, stream=lambda stop: self._feed.frames(last, stop))
