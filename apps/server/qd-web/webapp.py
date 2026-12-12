from __future__ import annotations

import re
from http.server import BaseHTTPRequestHandler
from typing import Protocol
from urllib.parse import urlsplit

import application
import approval_app
import approval_security
import bundle
import cards

PRINTABLE = re.compile(r"[\x21-\x7e]+")
CARD_PATH = re.compile(r"/captain/cards/[^/]+")
CARD_POST_PATH = re.compile(r"/captain/cards/[^/]+/(?:answer|comments)")
EVENTS_PATH = "/captain/events"
CHATS_PATH = "/captain/api/chats"
CHAT_PATH = "/captain/api/chat"
CHAT_READ_PATH = "/captain/api/chat/read"
CHAT_SEAT_PATH = re.compile(r"/captain/api/chat/[a-z][a-z0-9-]{0,31}")
CHAT_SEAT_POST = re.compile(r"/captain/api/chat/[a-z][a-z0-9-]{0,31}/(?:send|forward)")
SESSION_COOKIE = "__Host-qd-approval"


class ChatRoutes(Protocol):
    def handle(self, request: approval_app.Request, path: str) -> approval_app.Response: ...

    def large_body_refusal(self, request: approval_app.Request) -> approval_app.Response | None: ...


class HostedRoutes(Protocol):
    def allowed(self, path: str) -> str | None: ...

    def handle(self, request: approval_app.Request, path: str) -> approval_app.Response: ...

    def intercept(self, handler: BaseHTTPRequestHandler) -> bool: ...

    def start(self) -> None: ...

    def stop(self) -> None: ...


class QdWeb:
    def __init__(
        self,
        cards_app: application.CardApplication,
        site: bundle.Bundle,
        *,
        chat: ChatRoutes | None = None,
        v2: HostedRoutes | None = None,
    ) -> None:
        self._cards = cards_app
        self._site = site
        self._chat = chat
        self.v2 = v2

    def _route(self, path: str) -> tuple[str, str] | None:
        if path == "/captain/cards":
            return "cards", "GET"
        if path == EVENTS_PATH:
            return "events", "GET"
        if path == application.CHAT_PAGE_PATH:
            return "chat", "GET"
        if self._chat is not None and path == CHATS_PATH:
            return "chat-api", "GET"
        if self._chat is not None and path == CHAT_PATH:
            return "chat-api", "GET, POST"
        if self._chat is not None and path == CHAT_READ_PATH:
            return "chat-api", "POST"
        if self._chat is not None and CHAT_SEAT_PATH.fullmatch(path) is not None:
            return "chat-api", "GET"
        if self._chat is not None and CHAT_SEAT_POST.fullmatch(path) is not None:
            return "chat-api", "POST"
        hosted = None if self.v2 is None else self.v2.allowed(path)
        if hosted is not None:
            return "v2", hosted
        if CARD_POST_PATH.fullmatch(path) is not None:
            return "card-post", "POST"
        if CARD_PATH.fullmatch(path) is not None:
            return "card", "GET"
        if self._site.has(path):
            return "static", "GET, HEAD"
        return None

    def is_events(self, request: approval_app.Request) -> bool:
        return request.method == "GET" and urlsplit(request.path).path == EVENTS_PATH

    def open_events(
        self,
        request: approval_app.Request,
        *,
        last_event_id: str | None,
    ) -> application.StreamResponse:
        return self._cards.open_events(request, last_event_id=last_event_id)

    def large_body_refusal(self, request: approval_app.Request) -> approval_app.Response | None:
        if self._chat is None:
            return application.CardApplication._failure(application.NotFoundError("request path is unknown"))
        return self._chat.large_body_refusal(request)

    def _signed_in(self, request: approval_app.Request) -> bool:
        if approval_app.ApprovalApplication._cookie(request, SESSION_COOKIE) is None:
            return False
        try:
            self._cards.sessions.authenticate(request)
        except (application.AuthenticationRequiredError, approval_security.ApprovalRefusedError):
            return False
        return True

    def _answer(self, request: approval_app.Request) -> approval_app.Response:
        if PRINTABLE.fullmatch(request.path) is None:
            raise cards.CardRefusedError("request path is invalid")
        parsed = urlsplit(request.path)
        if parsed.scheme or parsed.netloc or parsed.fragment:
            raise application.NotFoundError("request path is unknown")
        route = self._route(parsed.path)
        if route is None:
            raise application.NotFoundError("request path is unknown")
        kind, allowed = route
        if request.method not in allowed.split(", "):
            return application.CardApplication._response(
                405,
                {"error": "method not allowed"},
                (("Allow", allowed),),
            )
        if kind == "chat":
            return application.CardApplication._sign_in_redirect("/")
        if kind == "static":
            include_media = (
                self._site.has_media_origin and self._site.is_page(parsed.path) and self._signed_in(request)
            )
            served = self._site.serve(request, include_media=include_media)
            if served is None:
                raise application.NotFoundError("request path is unknown")
            return served
        if kind == "chat-api":
            if self._chat is None:
                raise application.NotFoundError("request path is unknown")
            return self._chat.handle(request, parsed.path)
        if parsed.query:
            raise cards.CardRefusedError("card query is invalid")
        if kind == "v2":
            if self.v2 is None:
                raise application.NotFoundError("request path is unknown")
            return self.v2.handle(request, parsed.path)
        if kind == "events":
            raise application.NotFoundError("events are served by the stream")
        return self._cards.handle(request)

    def handle(self, request: approval_app.Request) -> approval_app.Response:
        try:
            with cards.Caught() as caught:
                response = self._answer(request)
            if caught.error is not None:
                response = application.CardApplication._failure(caught.error)
            return response
        finally:
            approval_security.clear(request.body)
