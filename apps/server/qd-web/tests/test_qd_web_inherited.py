import ast
import contextlib
import dataclasses
import gzip
import hashlib
import http.client
import inspect
import io
import json
import runpy
import sys
import tempfile
import threading
import time
import types
import unittest
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar, TypeVar
from unittest import mock

import lane_paths

HERE = Path(__file__).resolve().parent
PKG = lane_paths.PKG
sys.path.insert(0, str(PKG))

import application
import approval_app
import approval_security
import auth_bridge
import cards
import chat_api
import live
import package_plan
import server
import v2_http
import v2_media
import webapp

APPROVAL_GATE_SHA256 = "83277882737d1f8a7133f5af32cde7cd5ec25cf3e67bf70512159a57aaf885cb"
OWNER = b"owner"
CARD_PATH = "/captain/cards/card-1"
Result = TypeVar("Result")


class Gate:
    def __init__(self) -> None:
        self.posts: list[str] = []

    def authenticate(self, _request: approval_app.Request) -> bytes:
        return OWNER

    def authorize_post(self, _request: approval_app.Request, csrf: str) -> bytes:
        self.posts.append(csrf)
        return OWNER

    def admit_post(self, _request: approval_app.Request) -> None:
        return None

    def issue_csrf(self, _owner: object) -> str:
        return "next-token"

    def fresh_until(self, _owner: object) -> float:
        return 7.0


class Service:
    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []

    def card(self, card_id: str) -> dict[str, Any]:
        self.calls.append(("card", card_id))
        return {"card": {"id": card_id, "text": "Caf\u00e9"}}

    def answer(self, card_id: str, rev: int, pick: str, note: str, *, now: datetime) -> dict[str, Any]:
        self.calls.append(("answer", card_id, rev, pick, note, now.isoformat()))
        return {"status": "sent"}

    def comment(self, card_id: str, text: str, request_id: str) -> None:
        self.calls.append(("comment", card_id, text, request_id))

    def seat_cards(self) -> list[dict[str, Any]]:
        return []


class Updates:
    SNAPSHOT: ClassVar[dict[str, Any]] = {"projects": [{"name": "Caf\u00e9"}], "z": 1, "a": 2}

    def __init__(self) -> None:
        self.after: list[int] = []

    def snapshot(self) -> dict[str, Any]:
        return dict(self.SNAPSHOT)

    def events(self, *, after: int) -> Iterator[str]:
        self.after.append(after)
        return iter(())


def build() -> tuple[application.CardApplication, Gate, Service, Updates]:
    gate, service, updates = Gate(), Service(), Updates()
    stand_in: Any = service
    return application.CardApplication(gate, stand_in, updates, clock=lambda: 1000.0), gate, service, updates


def request(method: str, path: str, body: bytes = b"", headers: dict[str, str] | None = None) -> approval_app.Request:
    return approval_app.Request(method, path, dict(headers or {}), bytearray(body), "127.0.0.1")


def post(path: str, payload: dict[str, Any], *, padded_to: int | None = None) -> approval_app.Request:
    body = json.dumps(payload).encode("utf-8")
    if padded_to is not None:
        body += b" " * (padded_to - len(body))
    return request("POST", path, body, {"Content-Type": "application/json"})


def answer_of(response: approval_app.Response) -> tuple[int, Any]:
    return response.status, json.loads(response.body)


class CardApplicationTests(unittest.TestCase):
    def test_an_unknown_get_path_and_a_bad_card_id_are_404(self) -> None:
        app, _gate, service, _updates = build()
        for path in (
            "/captain/other",
            "/captain/cards/bad_id",
            "/captain/cards/",
            "/captain/cards/-a",
            "/captain/cards/a/b",
        ):
            with self.subTest(path=path):
                self.assertEqual(answer_of(app.handle(request("GET", path))), (404, {"error": "not found"}))
        self.assertEqual(service.calls, [])

    def test_a_url_with_a_scheme_a_host_or_a_fragment_is_404_and_a_query_is_400(self) -> None:
        app, _gate, service, _updates = build()
        for path in ("http://host.invalid/captain/cards", "//host.invalid/captain/cards", "/captain/cards#part"):
            with self.subTest(path=path):
                self.assertEqual(answer_of(app.handle(request("GET", path))), (404, {"error": "not found"}))
        self.assertEqual(
            answer_of(app.handle(request("GET", "/captain/cards?a=1"))), (400, {"error": "request refused"})
        )
        self.assertEqual(service.calls, [])

    def test_other_methods_are_405(self) -> None:
        app, _gate, _service, _updates = build()
        for method in ("PUT", "DELETE", "HEAD", "PATCH"):
            with self.subTest(method=method):
                self.assertEqual(
                    answer_of(app.handle(request(method, "/captain/cards"))), (405, {"error": "method not allowed"})
                )

    def test_the_request_body_is_cleared_after_every_outcome(self) -> None:
        app, _gate, _service, _updates = build()
        cases = [
            request("POST", CARD_PATH + "/comments", b"not json", {"Content-Type": "application/json"}),
            request("GET", "/captain/cards", b"secret"),
            request("PUT", "/captain/cards", b"secret"),
            post(CARD_PATH + "/comments", {"text": "Hello", "requestId": "r-1", "csrf": "c"}),
        ]
        for case in cases:
            with self.subTest(method=case.method):
                app.handle(case)
                self.assertEqual(len(case.body), 0)

    def test_a_body_of_exactly_the_limit_is_read_and_one_more_byte_is_refused(self) -> None:
        app, _gate, service, _updates = build()
        payload = {"text": "Hello", "requestId": "r-1", "csrf": "c"}
        limit = application.MAX_BODY_BYTES
        self.assertEqual(limit, 16_384)
        self.assertEqual(
            answer_of(app.handle(post(CARD_PATH + "/comments", payload, padded_to=limit))),
            (200, {"status": "sent", "csrf": "next-token", "freshUntil": 7.0}),
        )
        self.assertEqual(service.calls, [("comment", "card-1", "Hello", "r-1")])
        self.assertEqual(
            answer_of(app.handle(post(CARD_PATH + "/comments", payload, padded_to=limit + 1))),
            (400, {"error": "request refused"}),
        )
        self.assertEqual(len(service.calls), 1)

    def test_bad_bodies_are_400_and_reach_neither_the_gate_nor_the_service(self) -> None:
        app, gate, service, _updates = build()
        good = {"text": "Hello", "requestId": "r-1", "csrf": "c"}
        cases = {
            "plain text type": request(
                "POST", CARD_PATH + "/comments", json.dumps(good).encode(), {"Content-Type": "text/plain"}
            ),
            "no type": request("POST", CARD_PATH + "/comments", json.dumps(good).encode()),
            "type with a charset": request(
                "POST",
                CARD_PATH + "/comments",
                json.dumps(good).encode(),
                {"Content-Type": "application/json; charset=utf-8"},
            ),
            "broken json": request("POST", CARD_PATH + "/comments", b"{", {"Content-Type": "application/json"}),
            "bad utf-8": request("POST", CARD_PATH + "/comments", b"\xff\xfe", {"Content-Type": "application/json"}),
            "a list": request("POST", CARD_PATH + "/comments", b"[]", {"Content-Type": "application/json"}),
            "a missing field": post(CARD_PATH + "/comments", {"text": "Hello", "csrf": "c"}),
            "an extra field": post(CARD_PATH + "/comments", dict(good, more=1)),
            "a number for the token": post(CARD_PATH + "/comments", dict(good, csrf=5)),
            "answer fields on a comment": post(
                CARD_PATH + "/comments", {"rev": 1, "pick": "A", "note": "", "csrf": "c"}
            ),
            "comment fields on an answer": post(CARD_PATH + "/answer", good),
        }
        for name, case in cases.items():
            with self.subTest(name=name):
                self.assertEqual(answer_of(app.handle(case)), (400, {"error": "request refused"}))
        self.assertEqual((gate.posts, service.calls), ([], []))

    def test_an_answer_and_a_comment_reach_the_service_with_the_clock_time(self) -> None:
        app, gate, service, _updates = build()
        self.assertEqual(
            answer_of(app.handle(post(CARD_PATH + "/answer", {"rev": 3, "pick": "B", "note": "n", "csrf": "t"})))[0],
            200,
        )
        self.assertEqual(service.calls, [("answer", "card-1", 3, "B", "n", "1970-01-01T00:16:40+00:00")])
        self.assertEqual(gate.posts, ["t"])

    def test_text_is_written_without_escaping_non_ascii_and_the_tag_covers_the_same_bytes(self) -> None:
        app, _gate, _service, _updates = build()
        card_body = app.handle(request("GET", CARD_PATH)).body
        self.assertIn("Caf\u00e9".encode("utf-8"), card_body)
        self.assertNotIn(b"\\u00e9", card_body)
        listed = app.handle(request("GET", "/captain/cards"))
        self.assertIn("Caf\u00e9".encode("utf-8"), listed.body)
        shown = {**Updates.SNAPSHOT, "cards": []}
        encoded = json.dumps(shown, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        etag = f'"{hashlib.sha256(encoded).hexdigest()}"'
        self.assertEqual(dict(listed.headers)["ETag"], etag)
        again = app.handle(request("GET", "/captain/cards", headers={"If-None-Match": etag}))
        self.assertEqual(
            (again.status, again.body, dict(again.headers)["ETag"], dict(again.headers)["Content-Length"]),
            (304, b"", etag, "0"),
        )

    def test_the_stream_cursor_rules(self) -> None:
        for value, expected in ((None, 0), ("", 0), ("7", 7), ("007", 7), ("0", 0)):
            with self.subTest(value=value):
                app, _gate, _service, updates = build()
                response = app.open_events(request("GET", "/captain/events"), last_event_id=value)
                self.assertEqual((response.status, updates.after), (200, [expected]))
        for value in ("x", "-1", "1.5", " 1", "1 ", "+1", "\u0661\u0662", "1x"):
            with self.subTest(value=value):
                app, _gate, _service, updates = build()
                with self.assertRaises(cards.CardRefusedError):
                    app.open_events(request("GET", "/captain/events"), last_event_id=value)
                self.assertEqual(updates.after, [])

    def test_the_stream_is_only_for_a_get_of_the_events_path(self) -> None:
        app, _gate, _service, _updates = build()
        for method, path in (("POST", "/captain/events"), ("GET", "/captain/event"), ("GET", "/captain/events/")):
            with self.subTest(method=method, path=path), self.assertRaises(cards.CardRefusedError):
                app.open_events(request(method, path), last_event_id=None)

    def test_the_stream_headers(self) -> None:
        app, _gate, _service, _updates = build()
        response = app.open_events(request("GET", "/captain/events"), last_event_id=None)
        headers = dict(response.headers)
        self.assertEqual(headers["Content-Type"], "text/event-stream; charset=utf-8")
        self.assertEqual(
            (headers["Connection"], headers["X-Accel-Buffering"], headers["Cache-Control"]),
            ("keep-alive", "no", "no-store"),
        )
        self.assertEqual(list(response.events), [])
        with self.assertRaises(dataclasses.FrozenInstanceError):
            response.__setattr__("status", 500)

    def test_every_failure_has_its_status_and_text(self) -> None:
        failures = {
            application.AuthenticationRequiredError("x"): (401, {"error": "sign in required"}),
            application.NotFoundError("x"): (404, {"error": "not found"}),
            approval_security.ApprovalRateLimitedError("x"): (429, {"error": "request refused"}),
            approval_security.ApprovalRefusedError("x"): (403, {"error": "request refused"}),
            cards.CardRefusedError("x"): (400, {"error": "request refused"}),
            RuntimeError("x"): (503, {"error": "request unavailable"}),
        }
        for error, expected in failures.items():
            with self.subTest(error=type(error).__name__):
                self.assertEqual(answer_of(application.CardApplication._failure(error)), expected)
        fresh = application.CardApplication._failure(approval_security.FreshSignInRequiredError("x"))
        self.assertEqual(
            (fresh.status, fresh.body, dict(fresh.headers)["Location"]),
            (303, b"", "/captain/step-up?next=%2Fcaptain%2Fchat"),
        )


class SessionGateTests(unittest.TestCase):
    def test_the_in_process_gate_is_the_frozen_text(self) -> None:
        text = inspect.getsource(application.ApprovalGate)
        self.assertEqual(hashlib.sha256(text.encode("utf-8")).hexdigest(), APPROVAL_GATE_SHA256)

    def test_no_shipped_module_builds_the_in_process_gate(self) -> None:
        for name in sorted(package_plan.SHIPPED_FILES):
            if not name.endswith(".py") or name == "application.py":
                continue
            tree = ast.parse((PKG / name).read_text(encoding="utf-8"))
            used = [
                node
                for node in ast.walk(tree)
                if (isinstance(node, ast.Name) and node.id == "ApprovalGate")
                or (isinstance(node, ast.Attribute) and node.attr == "ApprovalGate")
                or (isinstance(node, ast.alias) and node.name == "ApprovalGate")
            ]
            with self.subTest(name=name):
                self.assertEqual(used, [])

    def test_the_server_builds_the_gate_that_asks_the_sign_in_service(self) -> None:
        tree = ast.parse((PKG / "server.py").read_text(encoding="utf-8"))
        built = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "SocketApprovalGate"
        ]
        self.assertEqual(len(built), 1)


class Headers(http.client.HTTPMessage):
    pass


def headers_of(*pairs: tuple[str, str]) -> Headers:
    message = Headers()
    for name, value in pairs:
        message[name] = value
    return message


class Connection:
    def __init__(self) -> None:
        self.timeouts: list[float] = []

    def settimeout(self, value: float) -> None:
        self.timeouts.append(value)


class Trickle:
    def __init__(self, data: bytes, step: int) -> None:
        self.data = data
        self.step = step
        self.position = 0
        self.calls = 0

    def readinto(self, view: memoryview) -> int:
        self.calls += 1
        if self.calls > 200:
            raise AssertionError("read loop did not end")
        chunk = self.data[self.position : self.position + min(self.step, len(view))]
        view[: len(chunk)] = chunk
        self.position += len(chunk)
        return len(chunk)


def framed(
    headers: Headers, data: bytes = b"", step: int = 4096, command: str = "POST", path: str = "/captain/cards"
) -> Any:
    return types.SimpleNamespace(
        headers=headers, connection=Connection(), rfile=Trickle(data, step), command=command, path=path
    )


SIGNED = (
    ("Cookie", "__Host-qd-approval=good-session"),
    ("Origin", "https://quarterdeck.invalid"),
    ("X-Forwarded-For", "192.0.2.10"),
    ("X-Forwarded-Host", "quarterdeck.invalid"),
    ("X-Forwarded-Proto", "https"),
)


class SignIn:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error = error

    def __call__(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(payload)
        if self.error is not None:
            raise self.error
        if payload["session"] != "good-session":
            raise application.SessionRefused("Captain auth session was refused")
        return {"ok": True, "csrf": "spare", "freshUntil": 0.0, "freshRequired": False}


def without(name: str, pairs: tuple[tuple[str, str], ...] = SIGNED) -> tuple[tuple[str, str], ...]:
    return tuple(pair for pair in pairs if pair[0] != name)


def chat_send(
    length: int,
    pairs: tuple[tuple[str, str], ...] = SIGNED,
    *,
    sign_in: SignIn | None = None,
    command: str = "POST",
    path: str = "/captain/api/chat",
    mounted: bool = True,
) -> Any:
    sign_in = SignIn() if sign_in is None else sign_in
    fake = framed(headers_of(("Content-Length", str(length)), *pairs), b"x" * length, command=command, path=path)
    absent: Any = None
    chat = chat_api.ChatApi(auth_bridge.SocketApprovalGate(sign_in), absent, clock=lambda: 1000.0)
    fake.client_address = ("127.0.0.1", 4000)
    fake.application = webapp.QdWeb(absent, absent, chat=chat if mounted else None)
    fake.sign_in = sign_in
    return fake


def read_of(fake: Any) -> tuple[object, int]:
    log = io.StringIO()
    try:
        with contextlib.redirect_stderr(log):
            body = server.Handler._body(fake)
    except ValueError:
        return "too large", fake.rfile.position
    except Exception as error:
        response = getattr(error, "response", None)
        if response is None:
            raise
        return answer_of(response), fake.rfile.position
    return len(body), fake.rfile.position


def asked(fake: Any) -> list[tuple[str, str, str]]:
    return [(call["operation"], call["request"]["method"], call["request"]["path"]) for call in fake.sign_in.calls]


class BodyFramingTests(unittest.TestCase):
    def test_a_plain_length_reads_exactly_that_many_bytes_and_sets_the_read_timeout(self) -> None:
        fake = framed(headers_of(("Content-Length", "5")), b"helloEXTRA")
        body = server.Handler._body(fake)
        self.assertEqual((bytes(body), fake.rfile.position, fake.connection.timeouts), (b"hello", 5, [5]))

    def test_a_body_arriving_in_pieces_is_assembled(self) -> None:
        fake = framed(headers_of(("Content-Length", "11")), b"hello world", step=2)
        self.assertEqual(bytes(server.Handler._body(fake)), b"hello world")
        self.assertEqual(fake.rfile.calls, 6)

    def test_no_length_is_an_empty_body_with_nothing_read(self) -> None:
        fake = framed(headers_of())
        self.assertEqual(bytes(server.Handler._body(fake)), b"")
        self.assertEqual(fake.rfile.calls, 0)

    def test_the_limit_is_inclusive(self) -> None:
        limit = application.MAX_BODY_BYTES
        fake = framed(headers_of(("Content-Length", str(limit))), b"x" * limit)
        self.assertEqual(len(server.Handler._body(fake)), limit)
        fake = framed(headers_of(("Content-Length", str(limit + 1))), b"x" * (limit + 1))
        with self.assertRaises(ValueError):
            server.Handler._body(fake)
        self.assertEqual((fake.rfile.calls, fake.connection.timeouts), (0, []))

    def test_only_a_chat_send_is_read_up_to_128_kib(self) -> None:
        limit = 131072
        self.assertEqual(read_of(chat_send(limit)), (limit, limit))
        fake = framed(headers_of(("Content-Length", str(limit + 1))), b"x" * (limit + 1), path="/captain/api/chat")
        with self.assertRaises(ValueError):
            server.Handler._body(fake)
        self.assertEqual((fake.rfile.calls, fake.connection.timeouts), (0, []))
        others = (
            ("GET", "/captain/api/chat"),
            ("PUT", "/captain/api/chat"),
            ("HEAD", "/captain/api/chat"),
            ("post", "/captain/api/chat"),
            ("POST", "/captain/api/chat/read"),
            ("POST", "/captain/api/chat?bot=bot-b"),
            ("POST", "/captain/api/chat?"),
            ("POST", "/captain/api/chat?a=1?b=2"),
            ("POST", "/captain/api/chat/"),
            ("POST", "/captain/api/%63hat"),
            ("POST", "/captain/api/chats"),
            ("POST", "/captain/cards/card-1/comments"),
        )
        for command, path in others:
            with self.subTest(command=command, path=path):
                fake = framed(headers_of(("Content-Length", "16385")), b"x" * 16385, command=command, path=path)
                with self.assertRaises(ValueError):
                    server.Handler._body(fake)
                self.assertEqual(fake.rfile.calls, 0)
                self.assertEqual(application.body_limit(command, path), 16384)
        self.assertEqual(application.body_limit("POST", "/captain/api/chat"), limit)

    def test_every_other_framing_is_refused_before_any_read(self) -> None:
        cases = {
            "chunked": headers_of(("Transfer-Encoding", "chunked")),
            "identity transfer": headers_of(("Transfer-Encoding", "identity")),
            "chunked with a length": headers_of(("Transfer-Encoding", "chunked"), ("Content-Length", "1")),
            "two lengths": headers_of(("Content-Length", "1"), ("Content-Length", "1")),
            "two different lengths": headers_of(("Content-Length", "1"), ("Content-Length", "2")),
            "a sign": headers_of(("Content-Length", "+5")),
            "a minus": headers_of(("Content-Length", "-1")),
            "an underscore": headers_of(("Content-Length", "1_0")),
            "text after digits": headers_of(("Content-Length", "5x")),
            "empty": headers_of(("Content-Length", "")),
            "wide digits": headers_of(("Content-Length", "\uff15")),
            "a superscript": headers_of(("Content-Length", "\u00b2")),
            "arabic digits": headers_of(("Content-Length", "\u0665")),
        }
        for name, headers in cases.items():
            with self.subTest(name=name):
                fake = framed(headers, b"xxxxxxxxxx")
                with self.assertRaises(ValueError):
                    server.Handler._body(fake)
                self.assertEqual(fake.rfile.calls, 0)

    def test_a_body_that_ends_early_is_refused(self) -> None:
        fake = framed(headers_of(("Content-Length", "10")), b"abc")
        with self.assertRaises((ValueError, BufferError)):
            server.Handler._body(fake)


class LongSendAdmissionTests(unittest.TestCase):
    LONG = (16385, 131072)
    SESSION = (401, {"error": "session"})
    REFUSED = (403, {"error": "request refused"})

    def test_a_signed_long_send_is_read_after_one_session_check_shaped_as_a_read(self) -> None:
        for size in (16384, 16385, 131072):
            with self.subTest(size=size):
                fake = chat_send(size)
                self.assertEqual(read_of(fake), (size, size))
                self.assertEqual(asked(fake), [] if size == 16384 else [("authenticate", "GET", "/captain/api/chat")])
                self.assertEqual(
                    {key for call in fake.sign_in.calls for key in call},
                    set() if size == 16384 else {"operation", "session", "request"},
                )
        fake = chat_send(131073)
        self.assertEqual((read_of(fake), fake.sign_in.calls), (("too large", 0), []))

    def test_no_cookie_at_all_is_refused_before_one_body_byte_is_read(self) -> None:
        for size in self.LONG:
            with self.subTest(size=size):
                fake = chat_send(size, without("Cookie"))
                self.assertEqual(read_of(fake), (self.SESSION, 0))
                self.assertEqual((fake.rfile.calls, fake.connection.timeouts, fake.sign_in.calls), (0, [], []))
        self.assertEqual(read_of(chat_send(16384, without("Cookie"))), (16384, 16384))

    def test_a_session_the_sign_in_service_refuses_is_refused_before_the_body(self) -> None:
        stale = (("Cookie", "__Host-qd-approval=stale-session"), *without("Cookie"))
        for size in self.LONG:
            with self.subTest(size=size):
                fake = chat_send(size, stale)
                self.assertEqual(read_of(fake), (self.SESSION, 0))
                self.assertEqual((fake.rfile.calls, asked(fake)), (0, [("authenticate", "GET", "/captain/api/chat")]))
        fake = chat_send(16384, stale)
        self.assertEqual((read_of(fake), fake.sign_in.calls), ((16384, 16384), []))

    def test_a_wrong_origin_is_refused_before_the_body_and_before_the_session_check(self) -> None:
        origins = {
            "missing": None,
            "another host": "https://other.invalid",
            "plain http": "http://quarterdeck.invalid",
            "a port": "https://quarterdeck.invalid:443",
            "a trailing slash": "https://quarterdeck.invalid/",
            "another case": "https://Quarterdeck.invalid",
            "the word null": "null",
            "empty": "",
        }
        for name, origin in origins.items():
            pairs = without("Origin") + (() if origin is None else (("Origin", origin),))
            for size in self.LONG:
                with self.subTest(name=name, size=size):
                    fake = chat_send(size, pairs)
                    self.assertEqual(read_of(fake), (self.REFUSED, 0))
                    self.assertEqual((fake.rfile.calls, fake.sign_in.calls), (0, []))
            with self.subTest(name=name, size=16384):
                fake = chat_send(16384, pairs)
                self.assertEqual((read_of(fake), fake.sign_in.calls), ((16384, 16384), []))

    def test_no_forwarded_host_cannot_be_matched_by_a_bare_origin(self) -> None:
        pairs = (*without("Origin", without("X-Forwarded-Host")), ("Origin", "https://"))
        for size in self.LONG:
            with self.subTest(size=size):
                fake = chat_send(size, pairs)
                self.assertEqual((read_of(fake), fake.sign_in.calls), ((self.REFUSED, 0), []))

    def test_an_origin_and_a_forwarded_host_that_both_name_another_host_are_refused_by_the_sign_in_service_host_check(
        self,
    ) -> None:
        service: Any = types.SimpleNamespace(
            trusted_proxy="127.0.0.1",
            forwarded_host="quarterdeck.invalid",
            _headers=approval_app.ApprovalApplication._headers,
        )

        class HostCheck(SignIn):
            def __call__(self, payload: dict[str, Any]) -> dict[str, Any]:
                self.calls.append(payload)
                facts = payload["request"]
                asked_as = approval_app.Request(
                    facts["method"], facts["path"], dict(facts["headers"]), bytearray(), facts["peer"]
                )
                try:
                    approval_app.ApprovalApplication._caller(service, asked_as)
                except approval_security.ApprovalRefusedError:
                    raise application.SessionRefused("Captain auth session was refused") from None
                return {"ok": True, "csrf": "spare", "freshUntil": 0.0, "freshRequired": False}

        other = (
            ("Origin", "https://other.invalid"),
            ("X-Forwarded-Host", "other.invalid"),
            *without("Origin", without("X-Forwarded-Host")),
        )
        for size in self.LONG:
            with self.subTest(size=size):
                fake = chat_send(size, other, sign_in=HostCheck())
                self.assertEqual(read_of(fake), (self.SESSION, 0))
                self.assertEqual((fake.rfile.calls, asked(fake)), (0, [("authenticate", "GET", "/captain/api/chat")]))
        fake = chat_send(16385, sign_in=HostCheck())
        self.assertEqual((read_of(fake), asked(fake)), ((16385, 16385), [("authenticate", "GET", "/captain/api/chat")]))

    def test_a_gate_that_says_too_many_or_fails_is_answered_before_the_body(self) -> None:
        cases = (
            (approval_security.ApprovalRateLimitedError("too many"), (429, {"error": "rate"})),
            (approval_security.ApprovalRefusedError("Captain auth service is unavailable"), self.REFUSED),
            (RuntimeError("stand-in failure"), (503, {"error": "request unavailable"})),
        )
        for error, expected in cases:
            with self.subTest(error=type(error).__name__):
                fake = chat_send(16385, sign_in=SignIn(error))
                self.assertEqual(read_of(fake), (expected, 0))
                self.assertEqual(fake.rfile.calls, 0)

    def test_a_chat_that_is_not_mounted_reads_no_long_body(self) -> None:
        for size in self.LONG:
            with self.subTest(size=size):
                fake = chat_send(size, mounted=False)
                self.assertEqual((read_of(fake), fake.sign_in.calls), (((404, {"error": "not found"}), 0), []))

    def test_a_refusal_before_the_body_is_one_log_line_for_the_send_route(self) -> None:
        fake = chat_send(16385, without("Cookie"))
        log = io.StringIO()
        with contextlib.redirect_stderr(log), self.assertRaises(Exception) as caught:
            server.Handler._body(fake)
        refusal = caught.exception
        assert isinstance(refusal, server.AnsweredError)
        self.assertEqual(answer_of(refusal.response), self.SESSION)
        self.assertRegex(
            log.getvalue(), r"\AQD_CHAT_REPLY route=send status=401 error=session cause=SessionRefused ms=[0-9]+\n\Z"
        )

    def test_the_handler_sends_the_refusal_itself_and_never_calls_the_route(self) -> None:
        fake = chat_send(16385, without("Cookie"))
        sent: list[approval_app.Response] = []
        fake._body = lambda: server.Handler._body(fake)
        fake._request = lambda body: server.Handler._request(fake, body)
        fake._send = sent.append
        fake.application.handle = lambda _request: self.fail("the route was called")
        with contextlib.redirect_stderr(io.StringIO()):
            server.Handler._handle(fake)
        self.assertEqual([answer_of(response) for response in sent], [self.SESSION])
        self.assertEqual(fake.rfile.position, 0)


class Wire:
    def __init__(self, accept: str | None = "gzip") -> None:
        self.headers = {} if accept is None else {"Accept-Encoding": accept}
        self.status: int | None = None
        self.sent: list[tuple[str, str]] = []
        self.ended = 0
        self.wfile = io.BytesIO()

    def _accepts_gzip(self) -> bool:
        handler: Any = self
        return server.Handler._accepts_gzip(handler)

    def send_response_only(self, status: int) -> None:
        self.status = status

    def send_header(self, name: str, value: str) -> None:
        self.sent.append((name, value))

    def end_headers(self) -> None:
        self.ended += 1


BODY = json.dumps({"projects": [{"name": "Repo"}] * 20}).encode("utf-8")


def reply(headers: Iterable[tuple[str, str]], body: bytes = BODY, status: int = 200) -> approval_app.Response:
    return approval_app.Response(status, tuple(headers), body)


class AcceptEncodingTests(unittest.TestCase):
    def accepts(self, value: str | None) -> bool:
        headers = {} if value is None else {"Accept-Encoding": value}
        handler: Any = types.SimpleNamespace(headers=headers)
        return server.Handler._accepts_gzip(handler)

    def test_the_quality_rules(self) -> None:
        yes = [
            "gzip",
            "GZIP",
            " gzip ",
            "gzip;q=1",
            "gzip;q=0.5",
            "gzip; q=0.001",
            "gzip;Q=1",
            "*",
            "* ;q=0.1",
            "deflate, gzip;q=0.8",
            "gzip;foo=bar",
            "gzip;q=0;q=1",
            "*;q=0, gzip",
            ",,gzip",
            "br, *;q=0.5",
            "gzip;q=1.0",
        ]
        no = [
            None,
            "",
            "identity",
            "deflate",
            "gzip;q=0",
            "gzip;q=0.0",
            "gzip;q=1.5",
            "gzip;q=-1",
            "gzip;q=abc",
            "gzip;q=",
            "gzip;x=1;q=0",
            "*;q=0",
            "gzip;q=0, *",
            "gzip;q=0, *;q=1",
            "identity, *;q=0",
            "gzipx",
            "x-gzip",
        ]
        value: str | None
        for value in yes:
            with self.subTest(value=value):
                self.assertTrue(self.accepts(value))
        for value in no:
            with self.subTest(value=value):
                self.assertFalse(self.accepts(value))


class SendTests(unittest.TestCase):
    def send(self, response: approval_app.Response, accept: str | None = "gzip") -> Wire:
        wire = Wire(accept)
        handler: Any = wire
        server.Handler._send(handler, response)
        return wire

    def test_json_is_compressed_for_a_client_that_accepts_gzip(self) -> None:
        wire = self.send(
            reply(
                [
                    ("Content-Type", "application/json; charset=utf-8"),
                    ("Content-Length", str(len(BODY))),
                    ("Cache-Control", "no-store"),
                ]
            )
        )
        data = wire.wfile.getvalue()
        self.assertEqual(data, gzip.compress(BODY, compresslevel=6, mtime=0))
        self.assertEqual(data[4:8], b"\x00\x00\x00\x00")
        self.assertEqual(wire.status, 200)
        self.assertEqual(wire.ended, 1)
        self.assertEqual(
            wire.sent,
            [
                ("Content-Type", "application/json; charset=utf-8"),
                ("Cache-Control", "no-store"),
                ("Content-Encoding", "gzip"),
                ("Vary", "Accept-Encoding"),
                ("Content-Length", str(len(data))),
            ],
        )

    def test_the_vary_list_keeps_what_was_there_and_names_accept_encoding_once(self) -> None:
        cases = {
            "Cookie": "Cookie, Accept-Encoding",
            "Origin,Cookie": "Origin, Cookie, Accept-Encoding",
            "Origin, accept-encoding": "Origin, accept-encoding",
            "ACCEPT-ENCODING": "ACCEPT-ENCODING",
            " , Cookie , ": "Cookie, Accept-Encoding",
        }
        for before, after in cases.items():
            with self.subTest(before=before):
                wire = self.send(
                    reply([("Content-Type", "application/json"), ("vary", before), ("content-encoding", "identity")])
                )
                self.assertEqual([value for name, value in wire.sent if name == "Vary"], [after])
                self.assertEqual([value for name, value in wire.sent if name.lower() == "content-encoding"], ["gzip"])
                self.assertEqual([name for name, value in wire.sent if name.lower() == "vary"], ["Vary"])

    def test_nothing_changes_when_gzip_is_not_asked_for_or_not_useful(self) -> None:
        cases = {
            "client does not accept": (
                reply([("Content-Type", "application/json"), ("Content-Length", str(len(BODY)))]),
                "identity",
            ),
            "client sends nothing": (
                reply([("Content-Type", "application/json"), ("Content-Length", str(len(BODY)))]),
                None,
            ),
            "not json": (
                reply([("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(BODY)))]),
                "gzip",
            ),
            "no type": (reply([("Content-Length", str(len(BODY)))]), "gzip"),
            "empty body": (reply([("Content-Type", "application/json"), ("Content-Length", "0")], b"", 304), "gzip"),
        }
        for name, (response, accept) in cases.items():
            with self.subTest(name=name):
                wire = self.send(response, accept)
                self.assertEqual(wire.sent, list(response.headers))
                self.assertEqual(wire.wfile.getvalue(), response.body)
                self.assertEqual((wire.status, wire.ended), (response.status, 1))

    def test_the_type_is_matched_without_regard_to_case(self) -> None:
        wire = self.send(reply([("content-type", "Application/JSON; charset=utf-8")]))
        self.assertIn(("Content-Encoding", "gzip"), wire.sent)


class HandleTests(unittest.TestCase):
    class Fake:
        def __init__(self, body: bytearray | None, application_object: object) -> None:
            self.body = body
            self.application = application_object
            self.sent: list[approval_app.Response] = []
            self.streamed: list[approval_app.Request] = []
            self.command = "POST"
            self.path = "/captain/cards"
            self.headers: dict[str, str] | Headers = {}
            self.client_address = ("127.0.0.1", 40000)

        def _body(self) -> bytearray | None:
            return self.body

        def _request(self, body: bytearray) -> approval_app.Request:
            handler: Any = self
            return server.Handler._request(handler, body)

        def _send(self, response: approval_app.Response) -> None:
            self.sent.append(response)

        def _handle_events(self, request: approval_app.Request) -> None:
            self.streamed.append(request)

    class Raising:
        def is_events(self, _request: approval_app.Request) -> bool:
            return False

        def handle(self, request: approval_app.Request) -> approval_app.Response:
            self.seen = request
            raise RuntimeError("broken")

    class Quiet(Raising):
        def handle(self, _request: approval_app.Request) -> approval_app.Response:
            return approval_app.Response(200, (), b"{}")

    class Streaming(Raising):
        def is_events(self, _request: approval_app.Request) -> bool:
            return True

    def test_a_failure_answers_400_and_clears_the_body(self) -> None:
        body = bytearray(b"secret")
        fake: Any = self.Fake(body, self.Raising())
        server.Handler._handle(fake)
        self.assertEqual(answer_of(fake.sent[0]), (400, {"error": "request refused"}))
        self.assertEqual(len(body), 0)
        self.assertIs(fake.application.seen.body, body)

    def test_a_body_that_cannot_be_read_answers_400(self) -> None:
        fake: Any = self.Fake(None, self.Quiet())
        fake._body = lambda: (_ for _ in ()).throw(ValueError("framing"))
        server.Handler._handle(fake)
        self.assertEqual(answer_of(fake.sent[0]), (400, {"error": "request refused"}))

    def test_a_good_request_is_answered_by_the_application_and_a_stream_is_handed_over(self) -> None:
        fake: Any = self.Fake(bytearray(b"{}"), self.Quiet())
        server.Handler._handle(fake)
        self.assertEqual([item.status for item in fake.sent], [200])
        self.assertEqual(fake.streamed, [])
        fake = self.Fake(bytearray(), self.Streaming())
        server.Handler._handle(fake)
        self.assertEqual((fake.sent, len(fake.streamed)), ([], 1))

    def test_the_request_carries_the_method_the_path_the_headers_the_body_and_the_peer(self) -> None:
        body = bytearray(b"b")
        fake: Any = self.Fake(body, self.Quiet())
        fake.headers = headers_of(("X-One", "1"))
        made = server.Handler._request(fake, body)
        self.assertEqual(
            (made.method, made.path, made.headers, made.peer), ("POST", "/captain/cards", {"X-One": "1"}, "127.0.0.1")
        )
        self.assertIs(made.body, body)


class ServeTests(unittest.TestCase):
    def parts(
        self, events: list[object], *, start_fails: bool = False, serve_fails: bool = False
    ) -> tuple[Any, Any, Any]:
        class Httpd:
            def __init__(self, address: tuple[str, int], handler: type[server.Handler]) -> None:
                events.append(("bind", address, handler.application))

            def serve_forever(self, poll_interval: float) -> None:
                events.append(("serve", poll_interval))
                if serve_fails:
                    raise RuntimeError("serve failed")

            def server_close(self) -> None:
                events.append("server_close")

        class Updates:
            def start(self) -> None:
                events.append("updates.start")
                if start_fails:
                    raise RuntimeError("start failed")

            def stop(self) -> None:
                events.append("updates.stop")

        class Mailbox:
            def close(self) -> None:
                events.append("mailbox.close")

        return Httpd, Updates(), Mailbox()

    def run_serve(self, events: list[object], **faults: bool) -> object:
        httpd, updates, mailbox = self.parts(events, **faults)
        marker: Any = object()
        with mock.patch.object(server, "PrivateServer", httpd):
            server.serve(marker, updates, mailbox, 8080)
        return marker

    def test_the_order_of_a_normal_run(self) -> None:
        events: list[object] = []
        marker = self.run_serve(events)
        self.assertEqual(
            events,
            [
                ("bind", ("", 8080), marker),
                "updates.start",
                ("serve", 0.5),
                "server_close",
                "updates.stop",
                "mailbox.close",
            ],
        )

    def test_everything_is_closed_when_serving_fails(self) -> None:
        events: list[object] = []
        with self.assertRaises(RuntimeError):
            self.run_serve(events, serve_fails=True)
        self.assertEqual(events[-3:], ["server_close", "updates.stop", "mailbox.close"])

    def test_nothing_serves_and_everything_is_closed_when_the_updates_do_not_start(self) -> None:
        events: list[object] = []
        with self.assertRaises(RuntimeError):
            self.run_serve(events, start_fails=True)
        self.assertNotIn(("serve", 0.5), events)
        self.assertEqual(events[-3:], ["server_close", "updates.stop", "mailbox.close"])

    def test_the_server_class_settings(self) -> None:
        self.assertIs(server.PrivateServer.daemon_threads, True)
        self.assertIs(server.PrivateServer.allow_reuse_address, False)

    def test_the_bound_handler_class(self) -> None:
        marker: Any = object()
        bound = server.handler_for(marker)
        self.assertTrue(issubclass(bound, server.Handler))
        self.assertIs(bound.application, marker)
        self.assertEqual(bound.__name__, "BoundCaptainHandler")


class TickService:
    def __init__(self, failures: int = 0) -> None:
        self.refreshes = 0
        self.value = 0
        self.failures = failures
        self.delay = 0.0
        self.inside = threading.Event()
        self.lock = threading.Lock()

    def refresh(self) -> dict[str, Any]:
        with self.lock:
            self.refreshes += 1
            if self.refreshes <= self.failures:
                raise RuntimeError("mail server refused")
            payload = {"n": self.value}
        if self.delay:
            self.inside.set()
            time.sleep(self.delay)
        return payload

    def chat_list(self) -> list[dict[str, Any]]:
        return []


def wait_until(_test: unittest.TestCase, check: Callable[[], bool], seconds: float = 10.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.01)
    return check()


def bounded(test: unittest.TestCase, function: Callable[[], Result], seconds: float = 5.0) -> Result:
    box: list[Result] = []
    worker = threading.Thread(target=lambda: box.append(function()), daemon=True)
    worker.start()
    worker.join(seconds)
    test.assertFalse(worker.is_alive(), "the call did not return")
    return box[0]


class TickThreadTests(unittest.TestCase):
    def make(self, interval: float = 0.4, failures: int = 0) -> tuple[TickService, live.LiveUpdates]:
        service = TickService(failures)
        updates = live.LiveUpdates(service)
        updates.interval_seconds = interval
        self.addCleanup(self.finish, updates)
        return service, updates

    def finish(self, updates: live.LiveUpdates) -> None:
        closer = threading.Thread(target=updates.stop, daemon=True)
        closer.start()
        closer.join(5)
        self.assertFalse(closer.is_alive(), "stop did not return")

    def test_the_tick_is_every_five_seconds(self) -> None:
        self.assertEqual(live.LiveUpdates.interval_seconds, 5)
        self.assertEqual(live.LiveUpdates(TickService()).interval_seconds, 5)

    def test_start_checks_once_at_once_and_the_loop_waits_a_full_interval_before_it_checks(self) -> None:
        service, updates = self.make(interval=0.5)
        updates.start()
        self.assertEqual(service.refreshes, 1)
        self.assertEqual(updates.version, 1)
        time.sleep(0.15)
        self.assertEqual(service.refreshes, 1)
        self.assertTrue(wait_until(self, lambda: service.refreshes >= 2))
        self.assertLessEqual(service.refreshes, 3)

    def test_the_loop_waits_between_checks(self) -> None:
        service, updates = self.make(interval=0.3)
        updates.start()
        self.assertTrue(wait_until(self, lambda: service.refreshes >= 3))
        start = time.monotonic()
        before = service.refreshes
        time.sleep(0.6)
        self.assertLessEqual(service.refreshes - before, 4)
        self.assertGreaterEqual(time.monotonic() - start, 0.6)

    def test_a_failing_check_is_swallowed_and_the_loop_keeps_its_pace(self) -> None:
        service, updates = self.make(interval=0.3, failures=3)
        updates.start()
        self.assertTrue(wait_until(self, lambda: service.refreshes >= 4))
        self.assertTrue(wait_until(self, lambda: updates.version == 1))
        started = time.monotonic()
        before = service.refreshes
        time.sleep(0.6)
        self.assertLessEqual(service.refreshes - before, 4)
        self.assertGreaterEqual(time.monotonic() - started, 0.6)

    def test_a_second_start_changes_nothing_and_a_start_after_stop_ticks_again(self) -> None:
        service, updates = self.make(interval=0.2)
        updates.start()
        first = updates._thread
        assert first is not None
        count = service.refreshes
        updates.start()
        self.assertIs(updates._thread, first)
        self.assertEqual(service.refreshes, count)
        self.finish(updates)
        self.assertFalse(first.is_alive())
        self.assertIsNone(updates._thread)
        before = service.refreshes
        updates.start()
        assert updates._thread is not None
        self.assertTrue(updates._thread.is_alive())
        self.assertEqual(updates._thread.name, "quarterdeck-card-checker")
        self.assertTrue(updates._thread.daemon)
        self.assertTrue(wait_until(self, lambda: service.refreshes >= before + 3))

    def test_stop_ends_the_thread_and_a_stream_that_is_waiting(self) -> None:
        _service, updates = self.make()
        updates.start()
        received: list[str] = []

        def consume() -> None:
            for item in updates.events(after=updates.version):
                received.append(item)
                if len(received) >= 3:
                    return

        reader = threading.Thread(target=consume, daemon=True)
        reader.start()
        time.sleep(0.1)
        self.assertTrue(reader.is_alive())
        thread = updates._thread
        assert thread is not None
        self.finish(updates)
        reader.join(5)
        self.assertFalse(reader.is_alive())
        self.assertFalse(thread.is_alive())
        self.assertEqual(received, [])

    def test_stop_waits_for_a_check_that_is_running(self) -> None:
        service, updates = self.make(interval=0.05)
        updates.start()
        self.assertTrue(wait_until(self, lambda: service.refreshes >= 2))
        service.delay = 0.5
        self.assertTrue(service.inside.wait(5))
        thread = updates._thread
        assert thread is not None
        self.finish(updates)
        self.assertFalse(thread.is_alive())

    def test_a_change_wakes_a_waiting_stream_with_the_fixed_text(self) -> None:
        service, updates = self.make()
        updates.check_once()
        received: list[str] = []
        seen = threading.Event()

        def consume() -> None:
            for item in updates.events(after=updates.version):
                received.append(item)
                seen.set()
                return

        reader = threading.Thread(target=consume, daemon=True)
        reader.start()
        time.sleep(0.1)
        self.assertEqual(received, [])
        service.value = 1
        self.assertIs(bounded(self, updates.check_once), True)
        self.assertTrue(seen.wait(5))
        self.assertEqual(received, ['id: 2\nevent: refresh\ndata: {"cards":true,"chats":false,"mail":true}\n\n'])

    def test_a_check_that_finds_nothing_new_keeps_the_version(self) -> None:
        service, updates = self.make()
        self.assertIs(updates.check_once(), True)
        self.assertIs(updates.check_once(), False)
        self.assertEqual(updates.version, 1)
        service.value = 5
        self.assertIs(updates.check_once(), True)
        self.assertEqual((updates.version, updates.snapshot()), (2, {"n": 5}))

    def test_the_cursor_must_be_a_non_negative_integer(self) -> None:
        _service, updates = self.make()
        updates.check_once()
        wrong: tuple[Any, ...] = (-1, True, False, "1", 1.5, None)
        for bad in wrong:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                next(updates.events(after=bad))
        first = bounded(self, lambda: next(updates.events(after=0)))
        self.assertTrue(first.startswith("id: 1\n"))


class ObjectLoaderTests(unittest.TestCase):
    def test_only_a_json_object_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "input.json"
            path.write_text('{"a": 1}', encoding="utf-8")
            self.assertEqual(server._load_object(str(path)), {"a": 1})
            for text in ("[]", '"text"', "5", "null", "{", ""):
                path.write_text(text, encoding="utf-8")
                with self.subTest(text=text), self.assertRaises(RuntimeError):
                    server._load_object(str(path))
            path.write_bytes(b"\xff\xfe")
            with self.assertRaises(RuntimeError):
                server._load_object(str(path))
            with self.assertRaises(RuntimeError):
                server._load_object(str(Path(folder) / "absent.json"))


class CommandLineTests(unittest.TestCase):
    def test_a_start_without_the_config_option_is_refused_naming_the_program(self) -> None:
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors), self.assertRaises(SystemExit) as stopped:
            server.main([])
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn("usage: qd-web [-h] --config CONFIG", errors.getvalue())

    def test_running_the_file_as_a_program_exits_with_the_status_of_main(self) -> None:
        errors = io.StringIO()
        saved = sys.argv
        sys.argv = ["server.py"]
        try:
            with contextlib.redirect_stderr(errors), self.assertRaises(SystemExit) as stopped:
                runpy.run_path(str(PKG / "server.py"), run_name="__main__")
        finally:
            sys.argv = saved
        self.assertEqual(stopped.exception.code, 2)

    def test_the_configuration_is_frozen(self) -> None:
        config = server.RuntimeConfig(8080, "https://jmap.invalid/session", "/k", "/r", "/g", "/a")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            config.__setattr__("port", 1)
        self.assertFalse(hasattr(config, "__dict__"))


class PackagePlanTests(unittest.TestCase):
    def fragment(self) -> dict[str, Any]:
        document: dict[str, Any] = json.loads((PKG / "compose-fragment.json").read_text(encoding="utf-8"))
        return document

    def test_the_shipped_fragment_passes_the_plan(self) -> None:
        package_plan.validate_fragment(self.fragment())

    def test_the_fragment_holds_the_limits_the_signing_key_and_one_writable_mount(self) -> None:
        definition = self.fragment()["service"]["definition"]
        self.assertEqual(
            (definition["mem_limit"], definition["memswap_limit"], definition["cpus"]), ("1g", "1g", "1.5")
        )
        self.assertEqual(
            [entry for entry in definition["volumes"] if entry.endswith(":rw")],
            ["${QD_ROOT}/volumes/qd-web-state:/var/lib/quarterdeck-qd-web:rw"],
        )
        self.assertEqual(
            definition["volumes"][-1], "${QD_ROOT}/secrets/qd-web-signing:/run/quarterdeck-qd-web-signing:ro"
        )
        self.assertEqual(
            definition["environment"]["QD_SIGNING_KEY_FILE"], "/run/quarterdeck-qd-web-signing/command.key"
        )
        self.assertEqual(definition["environment"]["QD_SIGNING_KEY_ID"], "qd-web-1")

    def test_the_state_folder_that_holds_every_upload_is_inside_the_one_writable_mount(self) -> None:
        (writable,) = (entry for entry in self.fragment()["service"]["definition"]["volumes"] if entry.endswith(":rw"))
        template = json.loads((PKG / "runtime-config.template.json").read_text(encoding="utf-8"))
        self.assertIn(Path(writable.split(":")[1]), Path(template["stateDir"]).parents)

    def test_the_store_keys_are_mounted_read_only_as_files_and_never_passed_in_the_environment(self) -> None:
        definition = self.fragment()["service"]["definition"]
        environment = definition["environment"]
        self.assertIn("${QD_ROOT}/secrets/qd-web-r2:/run/quarterdeck-qd-web-r2:ro", definition["volumes"])
        self.assertEqual(
            (environment[v2_media.ACCESS_KEY_ID_FILE], environment[v2_media.SECRET_ACCESS_KEY_FILE]),
            ("/run/quarterdeck-qd-web-r2/access-key-id", "/run/quarterdeck-qd-web-r2/secret-access-key"),
        )
        self.assertNotIn(v2_media.ACCESS_KEY_ID, environment)
        self.assertNotIn(v2_media.SECRET_ACCESS_KEY, environment)

    def test_the_fragment_passes_every_media_setting_the_server_reads_as_a_deploy_time_reference(self) -> None:
        environment = self.fragment()["service"]["definition"]["environment"]
        names = (
            v2_media.BACKEND,
            v2_media.ENDPOINT,
            v2_media.PUBLIC_ENDPOINT,
            v2_media.BUCKET,
            v2_media.REGION,
            v2_media.VERIFY_HEAD,
        )
        files = (v2_media.ACCESS_KEY_ID_FILE, v2_media.SECRET_ACCESS_KEY_FILE)
        self.assertEqual(
            {
                name: value
                for name, value in environment.items()
                if name.startswith(("QD_MEDIA_", "QD_R2_")) and name not in files
            },
            {name: "${" + name + "}" for name in names},
        )
        self.assertEqual(
            {name for name in environment if name.startswith("QD_SIGNING_")},
            {v2_http.SIGNING_KEY_FILE, v2_http.SIGNING_KEY_ID},
        )
        unset = dict.fromkeys(names, "")
        self.assertIsNone(v2_media.presigner_from(unset))
        self.assertIsNone(v2_media.remote_origin(unset))
        filled = {
            **unset,
            v2_media.BACKEND: "s3",
            v2_media.ENDPOINT: "https://store.example.test",
            v2_media.PUBLIC_ENDPOINT: "https://media.example.test",
            v2_media.BUCKET: "bucket-a",
            v2_media.ACCESS_KEY_ID: "key-id-a",
            v2_media.SECRET_ACCESS_KEY: "key-a",
        }
        self.assertEqual(v2_media.remote_origin(filled), "https://media.example.test")
        for name in (v2_media.BUCKET, v2_media.ACCESS_KEY_ID, v2_media.SECRET_ACCESS_KEY):
            with self.subTest(blank=name), self.assertRaises(v2_media.MediaConfigError):
                v2_media.presigner_from({**filled, name: ""})

    def test_a_changed_limit_mount_or_signing_setting_is_refused(self) -> None:
        changes: dict[str, Callable[[dict[str, Any]], object]] = {
            "old memory": lambda definition: definition.update(mem_limit="384m", memswap_limit="384m"),
            "swap above memory": lambda definition: definition.update(memswap_limit="2g"),
            "old cpus": lambda definition: definition.update(cpus="0.75"),
            "no signing mount": lambda definition: definition["volumes"].pop(),
            "writable signing mount": lambda definition: definition["volumes"].__setitem__(
                -1, "${QD_ROOT}/secrets/qd-web-signing:/run/quarterdeck-qd-web-signing:rw"
            ),
            "no key file": lambda definition: definition["environment"].pop("QD_SIGNING_KEY_FILE"),
            "other key id": lambda definition: definition["environment"].update(QD_SIGNING_KEY_ID="qd-web-2"),
            "a backend fixed in the file": lambda definition: definition["environment"].update(QD_MEDIA_BACKEND="s3"),
            "a store address in the file": lambda definition: definition["environment"].update(
                QD_R2_ENDPOINT="https://store.example.test"
            ),
            "a store key in the file": lambda definition: definition["environment"].update(
                QD_R2_SECRET_ACCESS_KEY="key-a"
            ),
            "a store key passed by reference": lambda definition: definition["environment"].update(
                QD_R2_SECRET_ACCESS_KEY="${QD_R2_SECRET_ACCESS_KEY}"
            ),
            "a store key file by reference": lambda definition: definition["environment"].update(
                QD_R2_SECRET_ACCESS_KEY_FILE="${QD_R2_SECRET_ACCESS_KEY_FILE}"
            ),
            "a writable key mount": lambda definition: definition["volumes"].__setitem__(
                definition["volumes"].index("${QD_ROOT}/secrets/qd-web-r2:/run/quarterdeck-qd-web-r2:ro"),
                "${QD_ROOT}/secrets/qd-web-r2:/run/quarterdeck-qd-web-r2:rw",
            ),
            "no key mount": lambda definition: definition["volumes"].remove(
                "${QD_ROOT}/secrets/qd-web-r2:/run/quarterdeck-qd-web-r2:ro"
            ),
            "no stored check setting": lambda definition: definition["environment"].pop("QD_R2_VERIFY_HEAD"),
            "a defaulted reference": lambda definition: definition["environment"].update(
                QD_MEDIA_BACKEND="${QD_MEDIA_BACKEND:-s3}"
            ),
            "no bucket setting": lambda definition: definition["environment"].pop("QD_R2_BUCKET"),
        }
        for name, change in changes.items():
            with self.subTest(name=name):
                document = self.fragment()
                change(document["service"]["definition"])
                with self.assertRaises(package_plan.PackageRefusedError):
                    package_plan.validate_fragment(document)

    def test_the_shipped_runtime_template_is_a_config_the_server_accepts(self) -> None:
        config = server.load_runtime_config(PKG / "runtime-config.template.json")
        self.assertEqual((config.port, config.bundle_dir), (8080, "/opt/quarterdeck/qd-web/static"))


if __name__ == "__main__":
    unittest.main()
