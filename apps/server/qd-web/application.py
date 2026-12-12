from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.parse import urlencode, urlsplit

import approval_app
import approval_security
import cards

MAX_BODY_BYTES = 16_384
CHAT_SEND_BODY_BYTES = 131_072
CARD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")
HOME_ANSWER_FIELDS = frozenset({"offerHash", "requestKey"})
REQUEST_KEY = re.compile(r"[A-Za-z0-9_-]{8,80}")
CHAT_PAGE_PATH = "/captain/chat"
CHAT_SEND_PATH = "/captain/api/chat"
CHAT_SEAT_SEND = re.compile(r"/captain/api/chat/[a-z][a-z0-9-]{0,31}/send")


def body_limit(method: str, path: str) -> int:
    if method == "POST" and (path == CHAT_SEND_PATH or CHAT_SEAT_SEND.fullmatch(path) is not None):
        return CHAT_SEND_BODY_BYTES
    return MAX_BODY_BYTES


class AuthenticationRequiredError(RuntimeError):
    pass


class SessionRefused(approval_security.ApprovalRefusedError):
    pass


class NotFoundError(RuntimeError):
    pass


class SessionGate(Protocol):
    def authenticate(self, request: approval_app.Request) -> object: ...

    def authorize_post(
        self,
        request: approval_app.Request,
        csrf: str,
    ) -> object: ...

    def admit_post(self, request: approval_app.Request) -> None: ...

    def issue_csrf(self, owner: object) -> str: ...

    def fresh_until(self, owner: object) -> float: ...


class EventSource(Protocol):
    def events(self, *, after: int) -> Iterator[str]: ...

    def snapshot(self) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class StreamResponse:
    status: int
    headers: tuple[tuple[str, str], ...]
    events: Iterator[str]


def etag_matches(request: approval_app.Request, etag: str) -> bool:
    headers = {name.lower(): value for name, value in request.headers.items()}
    return headers.get("if-none-match") == etag


class ApprovalGate:
    def __init__(self, approval: approval_app.ApprovalApplication) -> None:
        self.approval = approval

    def authenticate(self, request: approval_app.Request) -> bytes:
        self.approval._caller(request)
        token = approval_app.ApprovalApplication._cookie(
            request,
            "__Host-qd-approval",
        )
        if token is None:
            raise AuthenticationRequiredError("approval session required")
        read_only = approval_security.is_read_only(request.method, request.path)
        owner = self.approval.state.authorize_session(token, read_only=read_only)
        if owner is None:
            raise AuthenticationRequiredError("approval session required")
        if (
            request.method == "GET"
            and approval_security.activity_allowed(request.method, request.path, request.headers)
            and not self.approval.state.touch_session(owner)
        ):
            raise AuthenticationRequiredError("approval session required")
        return owner

    def authorize_post(
        self,
        request: approval_app.Request,
        csrf: str,
    ) -> bytes:
        self.approval._origin(request)
        owner = self.authenticate(request)
        if not self.approval.state.consume_csrf(owner, csrf):
            raise approval_security.ApprovalRefusedError("card csrf is invalid")
        if (
            approval_security.requires_fresh(request.method, request.path)
            and self.fresh_until(owner) <= self.approval.state.clock()
        ):
            raise approval_security.FreshSignInRequiredError("Fresh sign-in is required")
        if approval_security.activity_allowed(
            request.method, request.path, request.headers
        ) and not self.approval.state.touch_session(owner):
            raise AuthenticationRequiredError("approval session required")
        return owner

    def issue_csrf(self, owner: bytes) -> str:
        return self.approval.state.issue_csrf(owner)

    def fresh_until(self, owner: bytes) -> float:
        return self.approval.state.fresh_until(owner)


class CardApplication:
    def __init__(
        self,
        sessions: SessionGate,
        service: cards.CardService,
        updates: EventSource,
        *,
        clock: Callable[[], float],
    ) -> None:
        self.sessions = sessions
        self.service = service
        self.updates = updates
        self.clock = clock

    @staticmethod
    def _response(
        status: int,
        payload: dict[str, Any],
        extra_headers: tuple[tuple[str, str], ...] = (),
    ) -> approval_app.Response:
        body = json.dumps(
            payload,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        headers = approval_app.ApprovalApplication._security_headers("application/json; charset=utf-8")
        headers.extend(extra_headers)
        headers.append(("Content-Length", str(len(body))))
        return approval_app.Response(status, tuple(headers), body)

    @staticmethod
    def _json(
        request: approval_app.Request,
        fields: set[str],
        optional: frozenset[str] = frozenset(),
        limit: int = MAX_BODY_BYTES,
    ) -> dict[str, Any]:
        headers = {name.lower(): value for name, value in request.headers.items()}
        if headers.get("content-type") != "application/json" or len(request.body) > limit:
            raise cards.CardRefusedError("card request body is invalid")
        try:
            payload = json.loads(bytes(request.body))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise cards.CardRefusedError("card request body is invalid") from None
        if not isinstance(payload, dict) or not fields <= set(payload) <= fields | optional:
            raise cards.CardRefusedError("card request fields are invalid")
        return payload

    @staticmethod
    def _sign_in_redirect(location: str) -> approval_app.Response:
        headers = approval_app.ApprovalApplication._security_headers("text/plain; charset=utf-8")
        headers.append(("Location", location))
        headers.append(("Content-Length", "0"))
        return approval_app.Response(303, tuple(headers), b"")

    def _get(
        self,
        request: approval_app.Request,
        path: str,
    ) -> approval_app.Response:
        owner = self.sessions.authenticate(request)
        etag = None
        if path == "/captain/cards":
            payload = {**self.updates.snapshot(), "cards": self.service.seat_cards()}
            encoded = json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
            etag = f'"{hashlib.sha256(encoded).hexdigest()}"'
            if etag_matches(request, etag):
                response_headers = (
                    *approval_app.ApprovalApplication._security_headers("application/json; charset=utf-8"),
                    ("ETag", etag),
                    ("Content-Length", "0"),
                )
                return approval_app.Response(
                    304,
                    response_headers,
                    b"",
                )
        elif path.startswith("/captain/cards/"):
            card_id = path.removeprefix("/captain/cards/")
            if CARD_ID.fullmatch(card_id) is None:
                return self._response(404, {"error": "not found"})
            payload = self.service.card(card_id)
        else:
            return self._response(404, {"error": "not found"})
        payload = dict(payload)
        payload["csrf"] = self.sessions.issue_csrf(owner)
        payload["freshUntil"] = self.sessions.fresh_until(owner)
        extra_headers = (("ETag", etag),) if etag is not None else ()
        return self._response(200, payload, extra_headers)

    def _post(
        self,
        request: approval_app.Request,
        path: str,
    ) -> approval_app.Response:
        answer = re.fullmatch(
            r"/captain/cards/([A-Za-z0-9][A-Za-z0-9-]{0,63})/answer",
            path,
        )
        comment = re.fullmatch(
            r"/captain/cards/([A-Za-z0-9][A-Za-z0-9-]{0,63})/comments",
            path,
        )
        if answer is not None:
            payload = self._json(
                request,
                {"rev", "pick", "note", "csrf"},
                HOME_ANSWER_FIELDS,
            )
        else:
            payload = self._json(
                request,
                {"text", "requestId", "csrf"},
            )
        csrf = payload["csrf"]
        if not isinstance(csrf, str):
            raise cards.CardRefusedError("card csrf is invalid")
        owner = self.sessions.authorize_post(request, csrf)
        status = 200
        if answer is not None:
            keyed = "requestKey" in payload
            if keyed and (
                not isinstance(payload["requestKey"], str) or REQUEST_KEY.fullmatch(payload["requestKey"]) is None
            ):
                raise cards.CardRefusedError("answer request key is invalid")
            held = self.service.card(answer.group(1)) if keyed else None
            if held is not None and payload["rev"] != held["rev"]:
                status, result = 409, {"error": "hold_superseded", "currentRev": held["rev"]}
            elif held is not None and held["state"] != "open":
                result = {"requestKey": payload["requestKey"], "answerState": "already_resolved", "detail": {}}
            else:
                result = self.service.answer(
                    answer.group(1),
                    payload["rev"],
                    payload["pick"],
                    payload["note"],
                    now=datetime.fromtimestamp(self.clock(), UTC),
                )
                if held is not None:
                    result = {"requestKey": payload["requestKey"], "answerState": "applied", "detail": {}}
        elif comment is not None:
            self.service.comment(
                comment.group(1),
                payload["text"],
                payload["requestId"],
            )
            result = {"status": "sent"}
        else:
            raise cards.CardRefusedError("card route is invalid")
        result = dict(result)
        result["csrf"] = self.sessions.issue_csrf(owner)
        result["freshUntil"] = self.sessions.fresh_until(owner)
        return self._response(status, result)

    def open_events(
        self,
        request: approval_app.Request,
        *,
        last_event_id: str | None,
    ) -> StreamResponse:
        if request.method != "GET" or request.path != "/captain/events":
            raise cards.CardRefusedError("event request is invalid")
        self.sessions.authenticate(request)
        if last_event_id in {None, ""}:
            after = 0
        elif not isinstance(last_event_id, str) or not last_event_id.isascii() or not last_event_id.isdigit():
            raise cards.CardRefusedError("event cursor is invalid")
        else:
            after = int(last_event_id)
        headers = approval_app.ApprovalApplication._security_headers("text/event-stream; charset=utf-8")
        headers.extend(
            [
                ("Connection", "keep-alive"),
                ("X-Accel-Buffering", "no"),
            ]
        )
        return StreamResponse(
            200,
            tuple(headers),
            self.updates.events(after=after),
        )

    @staticmethod
    def _failure(error: Exception) -> approval_app.Response:
        if isinstance(error, AuthenticationRequiredError):
            return CardApplication._response(401, {"error": "sign in required"})
        if isinstance(error, NotFoundError):
            return CardApplication._response(404, {"error": "not found"})
        if isinstance(error, approval_security.ApprovalRateLimitedError):
            return CardApplication._response(429, {"error": "request refused"})
        if isinstance(error, approval_security.FreshSignInRequiredError):
            return CardApplication._sign_in_redirect(
                approval_security.STEP_UP_PATH + "?" + urlencode({"next": CHAT_PAGE_PATH})
            )
        if isinstance(error, approval_security.ApprovalRefusedError):
            return CardApplication._response(403, {"error": "request refused"})
        if isinstance(error, cards.CardRefusedError):
            return CardApplication._response(400, {"error": "request refused"})
        return CardApplication._response(503, {"error": "request unavailable"})

    def _route(self, request: approval_app.Request) -> approval_app.Response:
        parsed = urlsplit(request.path)
        if parsed.scheme or parsed.netloc or parsed.fragment:
            return self._response(404, {"error": "not found"})
        if parsed.query:
            raise cards.CardRefusedError("card query is invalid")
        if request.method == "GET":
            return self._get(request, parsed.path)
        if request.method == "POST":
            return self._post(request, parsed.path)
        return self._response(405, {"error": "method not allowed"})

    def handle(self, request: approval_app.Request) -> approval_app.Response:
        try:
            with cards.Caught() as caught:
                response = self._route(request)
            if caught.error is not None:
                response = self._failure(caught.error)
            return response
        finally:
            approval_security.clear(request.body)
