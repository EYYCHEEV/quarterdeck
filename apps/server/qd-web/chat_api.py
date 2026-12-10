from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sys
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from datetime import datetime
from types import TracebackType
from typing import Any
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

import application
import approval_app
import approval_security
import cards
import qd_jmap

ET = ZoneInfo("America/New_York")
COOKIE = "__Host-qd-approval"
CHATS_PATH = "/captain/api/chats"
CHAT_PATH = application.CHAT_SEND_PATH
READ_PATH = "/captain/api/chat/read"
SEND_FIELDS = {"bot", "text", "clientId", "csrf"}
SEND_OPTIONAL = frozenset({"quote"})
SEAT_SEND_OPTIONAL = frozenset({"quote", "attachments", "forwardedFrom"})
FORWARD_FIELDS = {"fromSeatId", "messageId", "clientId", "csrf"}
SEAT_THREAD = re.compile(r"/captain/api/chat/([a-z][a-z0-9-]{0,31})")
SEAT_POST = re.compile(r"/captain/api/chat/([a-z][a-z0-9-]{0,31})/(send|forward)")
READ_FIELDS = {"bot", "upTo", "csrf"}
THREAD_FIELDS = {"bot", "before", "after"}
BEFORE = re.compile(r"[\x21-\x7e]{1,256}")
SEND_LIMIT = 10
SEND_WINDOW = 60.0
READ_LIMIT = 30
READ_WINDOW = 60.0
READ_BODY = 4096
REMEMBERED = 256
ROUTES = {
    ("GET", CHATS_PATH): "list",
    ("GET", CHAT_PATH): "thread",
    ("POST", CHAT_PATH): "send",
    ("POST", READ_PATH): "read",
}
ERROR_CODE = re.compile(r"[A-Za-z0-9 _-]{1,40}")
CHAIN_LIMIT = 8


def route_name(method: str, path: str) -> str | None:
    route = ROUTES.get((method, path))
    if route is not None:
        return route
    if method == "GET" and SEAT_THREAD.fullmatch(path) is not None:
        return "thread"
    form = SEAT_POST.fullmatch(path)
    return form[2] if method == "POST" and form is not None else None


def origin_of(seat: str, source: dict[str, Any]) -> dict[str, Any]:
    return {
        "seatId": seat,
        "messageId": source["id"],
        "from": source["from"],
        "at": source["at"],
        "textSha256": hashlib.sha256(source["text"].encode("utf-8")).hexdigest(),
    }


class ChatRateLimitedError(RuntimeError):
    pass


class ChatMailFailedError(RuntimeError):
    pass


class MailBoundary:
    def __init__(self, message: str) -> None:
        self._message = message

    def __enter__(self) -> MailBoundary:
        return self

    def __exit__(
        self,
        _kind: type[BaseException] | None,
        error: BaseException | None,
        _trace: TracebackType | None,
    ) -> None:
        if isinstance(error, Exception) and not isinstance(
            error, (cards.CardRefusedError, approval_security.ApprovalRefusedError, qd_jmap.KeyConflict)
        ):
            raise ChatMailFailedError(self._message) from None


class ChatApi:
    def __init__(
        self,
        sessions: application.SessionGate,
        service: cards.CardService,
        *,
        clock: Callable[[], float],
    ) -> None:
        self.sessions = sessions
        self.service = service
        self.clock = clock
        self._lock = threading.Lock()
        self._sends: dict[bytes, deque[float]] = {}
        self._reads: dict[bytes, deque[float]] = {}
        self._sent: OrderedDict[tuple[str, str], tuple[str, str, str]] = OrderedDict()

    @staticmethod
    def _response(status: int, payload: Any) -> approval_app.Response:
        return application.CardApplication._response(status, payload)

    @staticmethod
    def _failure(error: Exception) -> approval_app.Response:
        if isinstance(error, (application.AuthenticationRequiredError, application.SessionRefused)):
            return ChatApi._response(401, {"error": "session"})
        if isinstance(error, (approval_security.ApprovalRateLimitedError, ChatRateLimitedError)):
            return ChatApi._response(429, {"error": "rate"})
        if isinstance(error, cards.ChatBotRefusedError):
            return ChatApi._response(422, {"error": "bot"})
        if isinstance(error, cards.ChatTextRefusedError):
            return ChatApi._response(400, {"error": "text"})
        if isinstance(error, cards.ChatQuoteRefusedError):
            return ChatApi._response(422, {"error": "quote"})
        if isinstance(error, cards.ChatReadRefusedError):
            return ChatApi._response(422, {"error": "read"})
        if isinstance(error, cards.ChatCursorRefusedError):
            return ChatApi._response(409, {"error": "cursor"})
        if isinstance(error, cards.ChatForwardRefusedError):
            return ChatApi._response(422, {"error": "forward"})
        if isinstance(error, cards.ChatAttachmentRefusedError):
            return ChatApi._response(422, {"error": "attachment"})
        if isinstance(error, qd_jmap.KeyConflict):
            return ChatApi._response(409, {"error": "key_conflict"})
        if isinstance(error, ChatMailFailedError):
            return ChatApi._response(502, {"error": "mail"})
        return application.CardApplication._failure(error)

    @staticmethod
    def _root(error: BaseException) -> str:
        for _ in range(CHAIN_LIMIT):
            inner = error.__cause__ or error.__context__
            if inner is None:
                break
            error = inner
        return type(error).__name__

    @staticmethod
    def _code(response: approval_app.Response) -> str:
        if response.status < 400:
            return "-"
        code: object = None
        with contextlib.suppress(Exception):
            code = json.loads(response.body).get("error")
        if isinstance(code, str) and ERROR_CODE.fullmatch(code) is not None:
            return code.replace(" ", "_")
        return "-"

    @staticmethod
    def _log(
        route: str,
        response: approval_app.Response,
        cause: str,
        started: float,
    ) -> None:
        milliseconds = int((time.monotonic() - started) * 1000)
        line = (
            f"QD_CHAT_REPLY route={route} status={response.status} "
            f"error={ChatApi._code(response)} cause={cause} ms={milliseconds}\n"
        )
        with contextlib.suppress(Exception):
            sys.stderr.write(line)
            sys.stderr.flush()

    def _dispatch(self, request: approval_app.Request, path: str) -> approval_app.Response:
        if request.method == "GET" and path == CHATS_PATH:
            return self._chats(request)
        if request.method == "GET" and path == CHAT_PATH:
            return self._thread(request)
        if request.method == "POST" and path == CHAT_PATH:
            return self._send(request)
        if request.method == "POST" and path == READ_PATH:
            return self._read(request)
        seat = SEAT_THREAD.fullmatch(path)
        if request.method == "GET" and seat is not None:
            return self._thread(request, seat[1])
        form = SEAT_POST.fullmatch(path)
        if request.method == "POST" and form is not None:
            if form[2] == "send":
                return self._send(request, form[1])
            return self._forward(request, form[1])
        raise application.NotFoundError("chat route is unknown")

    def handle(self, request: approval_app.Request, path: str) -> approval_app.Response:
        route = route_name(request.method, path)
        started = time.monotonic()
        cause = "-"
        try:
            with cards.Caught() as caught:
                response = self._dispatch(request, path)
            if caught.error is not None:
                cause = self._root(caught.error)
                response = self._failure(caught.error)
        finally:
            approval_security.clear(request.body)
        if route is not None:
            self._log(route, response, cause, started)
        return response

    def large_body_refusal(self, request: approval_app.Request) -> approval_app.Response | None:
        started = time.monotonic()
        with cards.Caught() as caught:
            self.sessions.admit_post(request)
        if caught.error is None:
            return None
        response = self._failure(caught.error)
        self._log("send", response, self._root(caught.error), started)
        return response

    def _chats(self, request: approval_app.Request) -> approval_app.Response:
        self.sessions.authenticate(request)
        if urlsplit(request.path).query:
            raise cards.CardRefusedError("chat query is invalid")
        return self._response(200, self.service.chat_rows())

    def _thread(
        self,
        request: approval_app.Request,
        seat: str | None = None,
    ) -> approval_app.Response:
        self.sessions.authenticate(request)
        allowed = THREAD_FIELDS if seat is None else THREAD_FIELDS - {"bot"}
        try:
            pairs = parse_qsl(
                urlsplit(request.path).query,
                keep_blank_values=True,
                strict_parsing=True,
                max_num_fields=len(THREAD_FIELDS),
            )
        except ValueError:
            raise cards.CardRefusedError("chat query is invalid") from None
        names = [name for name, value in pairs]
        if (
            len(set(names)) != len(names)
            or not set(names) <= allowed
            or (seat is None and "bot" not in names)
            or ("before" in names and "after" in names)
        ):
            raise cards.CardRefusedError("chat query is invalid")
        fields = dict(pairs)
        for name in ("before", "after"):
            value = fields.get(name)
            if value is not None and BEFORE.fullmatch(value) is None:
                raise cards.CardRefusedError("chat cursor is invalid")
        return self._response(
            200,
            self.service.chat_thread(
                fields["bot"] if seat is None else seat,
                fields.get("before"),
                fields.get("after"),
            ),
        )

    def _take(
        self,
        request: approval_app.Request,
        windows: dict[bytes, deque[float]],
        limit: int,
        span: float,
    ) -> None:
        token = approval_app.ApprovalApplication._cookie(request, COOKIE) or ""
        key = hashlib.sha256(token.encode("utf-8", "replace")).digest()
        now = self.clock()
        with self._lock:
            for stale in [other for other, window in windows.items() if not window or window[-1] <= now - span]:
                del windows[stale]
            window = windows.setdefault(key, deque())
            while window and window[0] <= now - span:
                window.popleft()
            if len(window) >= limit:
                raise ChatRateLimitedError("chat rate limit reached")
            window.append(now)

    def _stamp(self) -> str:
        return datetime.fromtimestamp(self.clock(), ET).isoformat(timespec="seconds")

    def _settled(
        self,
        bot: str,
        client_id: str,
        identifier: str,
        text: str,
        fresh: bool,
        quote: Any = None,
        extra: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        with self._lock:
            kept = self._sent.get((bot, client_id))
            if kept is not None and kept[0] == identifier:
                self._sent.move_to_end((bot, client_id))
                return kept[1], kept[2]
        known = self.service.chat_sent(bot, identifier)
        if known is not None:
            at, text = known["at"], known["text"]
        else:
            at = self._stamp()
            self.service.keep_sent(identifier, bot, text, client_id, fresh, at, quote, extra)
        with self._lock:
            self._sent[(bot, client_id)] = (identifier, at, text)
            self._sent.move_to_end((bot, client_id))
            while len(self._sent) > REMEMBERED:
                self._sent.popitem(last=False)
        return at, text

    def _origin(self, claimed: Any, text: str) -> dict[str, Any]:
        origin = cards.chat_origin(claimed)
        if origin is None:
            raise cards.ChatForwardRefusedError("chat forward source is invalid")
        source = self.service.chat_source(origin["seatId"], origin["messageId"])
        if source is None or origin_of(origin["seatId"], source) != origin or source["text"] != text:
            raise cards.ChatForwardRefusedError("chat forward source is invalid")
        return origin

    def _deliver(
        self,
        request: approval_app.Request,
        owner: object,
        bot: str,
        client_id: str,
        text: str,
        quote: Any,
        extra: dict[str, Any] | None,
        shape: dict[str, Any],
    ) -> approval_app.Response:
        self._take(request, self._sends, SEND_LIMIT, SEND_WINDOW)
        with MailBoundary("chat mail was not sent"):
            if extra is not None and "attachments" in extra:
                origin = extra.get("forwardedFrom")
                self.service.grant_chat_attachments(
                    bot, extra["attachments"], None if origin is None else origin["seatId"]
                )
            identifier, fresh = self.service.send_chat(bot, text, client_id, quote=quote, extra=extra)
        at, text = self._settled(bot, client_id, identifier, text, fresh, quote, extra)
        return self._response(
            200,
            {
                "id": identifier,
                "from": "captain",
                "text": text,
                "at": at,
                "refs": [],
                **shape,
                "clientId": client_id,
                "uploadVerdicts": [],
                **({} if extra is None else extra),
                "csrf": self.sessions.issue_csrf(owner),
                "freshUntil": self.sessions.fresh_until(owner),
            },
        )

    def _send(
        self,
        request: approval_app.Request,
        seat: str | None = None,
    ) -> approval_app.Response:
        if urlsplit(request.path).query:
            raise cards.CardRefusedError("chat query is invalid")
        payload = application.CardApplication._json(
            request,
            SEND_FIELDS if seat is None else SEND_FIELDS - {"bot"},
            SEND_OPTIONAL if seat is None else SEAT_SEND_OPTIONAL,
            application.CHAT_SEND_BODY_BYTES,
        )
        csrf = payload["csrf"]
        if not isinstance(csrf, str):
            raise cards.CardRefusedError("chat csrf is invalid")
        owner = self.sessions.authorize_post(request, csrf)
        extra: dict[str, Any] = {}
        if "attachments" in payload:
            claimed = cards.chat_origin(payload.get("forwardedFrom"))
            extra["attachments"] = self.service.check_chat_attachments(
                payload["attachments"], None if claimed is None else claimed["seatId"]
            )
        bot, client_id = self.service.check_chat_send(
            payload["bot"] if seat is None else seat,
            payload["text"],
            payload["clientId"],
            extra.get("attachments", ()),
        )
        quote = payload.get("quote")
        shown = self.service.check_chat_quote(bot, quote) if "quote" in payload else None
        if "forwardedFrom" in payload:
            extra["forwardedFrom"] = self._origin(payload["forwardedFrom"], payload["text"])
        shape = {} if seat is None else {"quote": shown, "files": []}
        return self._deliver(request, owner, bot, client_id, payload["text"], quote, extra or None, shape)

    def _forward(self, request: approval_app.Request, seat: str) -> approval_app.Response:
        if urlsplit(request.path).query:
            raise cards.CardRefusedError("chat query is invalid")
        payload = application.CardApplication._json(request, FORWARD_FIELDS)
        csrf = payload["csrf"]
        if not isinstance(csrf, str):
            raise cards.CardRefusedError("chat csrf is invalid")
        owner = self.sessions.authorize_post(request, csrf)
        origin_seat = payload["fromSeatId"]
        source = (
            self.service.chat_source(origin_seat, payload["messageId"])
            if isinstance(origin_seat, str) and SEAT_THREAD.fullmatch(f"{CHAT_PATH}/{origin_seat}") is not None
            else None
        )
        if source is None:
            raise cards.ChatForwardRefusedError("chat forward source is invalid")
        bot, client_id = self.service.check_chat_send(
            seat,
            source["text"],
            payload["clientId"],
            source.get("attachments", ()),
        )
        extra: dict[str, Any] = {"forwardedFrom": origin_of(origin_seat, source)}
        if "attachments" in source:
            extra["attachments"] = source["attachments"]
        return self._deliver(request, owner, bot, client_id, source["text"], None, extra, {"quote": None, "files": []})

    def _read(self, request: approval_app.Request) -> approval_app.Response:
        if urlsplit(request.path).query or len(request.body) > READ_BODY:
            raise cards.CardRefusedError("chat request is invalid")
        payload = application.CardApplication._json(request, READ_FIELDS)
        csrf = payload["csrf"]
        if not isinstance(csrf, str):
            raise cards.CardRefusedError("chat csrf is invalid")
        owner = self.sessions.authorize_post(request, csrf)
        bot, up_to = self.service.check_chat_read(payload["bot"], payload["upTo"])
        self._take(request, self._reads, READ_LIMIT, READ_WINDOW)
        with MailBoundary("chat mark was not made"):
            self.service.mark_chat_read(bot, up_to)
        return self._response(
            200,
            {
                "csrf": self.sessions.issue_csrf(owner),
                "freshUntil": self.sessions.fresh_until(owner),
            },
        )
