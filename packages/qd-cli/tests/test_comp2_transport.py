import base64
import concurrent.futures
import contextlib
import copy
import io
import json
import os
import pathlib
import pickle
import socket
import stat
import subprocess
import sys
import threading
import time
import unittest
from collections.abc import Callable, Iterator, Mapping
from unittest import mock

TESTS = pathlib.Path(__file__).resolve().parent
PACKAGE_ROOT = TESTS.parent
QD = PACKAGE_ROOT / "bin" / "qd"
sys.path[:0] = [str(TESTS), str(PACKAGE_ROOT)]

from comp2_wire_support import (
    BOT_TOKEN,
    CAPTAIN_ADDRESS,
    CLIENT_ID_RULE,
    DOMAIN,
    EPOCH,
    MAIL_KEY,
    OLDEST_FIRST,
    ORIGIN,
    PEER_PATIENCE_S,
    PNG,
    RECEIPT_KEYS,
    RECEIVED_UNIX,
    REPLY_KEYS,
    SEAT,
    SOCK_TOKEN,
    FakeDesk,
    FakeHosted,
    FakeJmap,
    Handle,
    Json,
    LineSocketServer,
    LoopbackHttp,
    SocketPeer,
    WireCase,
    captain_mail,
    cleaned,
    read_request_line,
    sha256_hex,
)

from qd_cli import cli, sockline
from qd_cli.card_cmd import CardRequest, create_card
from qd_cli.contracts import canonical_json
from qd_cli.envelope import chat_envelope, envelope_from, receipt_envelope, reply_envelope
from qd_cli.home import HomeDeferredError, HomeRefusedError, HomeStoreError, RichHome, StoredMedia
from qd_cli.hosted_home import BotRoutes, HostedHome, JmapMail, RefusedCopies, judge, rich_home_from
from qd_cli.httpwire import Secret, check_origin, read_secret
from qd_cli.journal import ANSWER, REPLY
from qd_cli.procinfo import process_start_time, system_table
from qd_cli.reply import owed
from qd_cli.reply_cmd import ReplyRequest
from qd_cli.reply_cmd import reply as rich_reply
from qd_cli.seat_socket import SeatSocketHome
from qd_cli.sendq import FLUSH_LOCK, flush
from qd_cli.waiter import SystemClock, Waiter, WaiterConfig
from qd_cli.wire import WireConfigError

SESSION_URL = "https://mail.example.test/jmap/session"
API_URL = "https://mail.example.test/jmap/"
DEADLINE_S = 0.3
SLACK_S = 2.0
TURN_WAIT_S = 0.3
SLOW_ANSWER = b'{"ok":true,"padding":"' + b"x" * 60 + b'"}\n'
STORED_PNG = sha256_hex(cleaned(PNG))
WEBM = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\x82\x84webm" + bytes(range(256)) * 300
STORE_PATH = f"/store/qd-media/r/{'0' * 32}"
TRANSPORT_HEADERS = frozenset({"accept-encoding", "host"})
REFUSED_CODES = ("bad_request", "quote", "attachment", "picture_refused", "key_conflict")
DEFERRED_CODES = ("not_addressed", "short_body", "too_large")
DOWN_CODES = ("unknown_seat", "unknown_op", "forbidden", "internal", "")
REFUSED_STATUSES = (400, 422)
DEFERRED_STATUSES = (404, 409, 413)
DOWN_STATUSES = (401, 403, 429, 500, 502, 503, 504, 302, 418)
HIDDEN_MARKS = ("\u200e", "\u200f", "\u061c", "\u2028", "\u2029", "\u200b", "\ufeff", "\u202e", "\u0085")
CARD_MARKS = ("\r", "\u2028", "\x1b", "\u202e")
UNSAFE_CLIENT_IDS = ("c.1", "turn:1@bot-a", "c" * 81)
MALFORMED_CAPTAINS = ("captain name", "captain@", "@example.test", "a@b@c", "captain\n", "cap tain@example.test")
NETWORK_MODULES = (
    "socket",
    "ssl",
    "http.client",
    "urllib.request",
    "asyncio",
    "qd_cli.sockline",
    "qd_cli.seat_socket",
    "qd_cli.httpwire",
    "qd_cli.hosted_home",
    "qd_cli.uplink",
)
HOOK_EVENTS = ("SessionStart", "PreInvocation", "PostInvocation", "Stop")
CARD_TITLE = "Ship the door fix today?"
CARD_ABOUT = "The prep script on the main machine"
CARD_CONTEXT = "The fix is ready."
CARD_WHY = "The checks pass."
CARD_OPTIONS = ("Ship it now", "Wait for the review")
QUOTED_DIAGRAM = "> ```mermaid\n> graph TD\n> A-->B\n> ```"
QUOTED_CLICK = "> ```mermaid\n> graph TD\n> A-->B\n> click A callback\n> ```"
LOUD_CLICK = "```mermaid\ngraph TD\nA-->B\nCLICK A callback\n```"
HOSTILE_ANSWERS = (
    ("unterminated", b'{"ok":true}'),
    ("empty", b""),
    ("list", b"[1]\n"),
    ("number", b"7\n"),
    ("text", b'"ok"\n'),
    ("null", b"null\n"),
    ("true", b"true\n"),
    ("nan", b'{"n":NaN,"ok":true}\n'),
    ("infinity", b'{"n":Infinity,"ok":true}\n'),
    ("nested minus infinity", b'{"messages":[{"sent_at_unix":-Infinity}],"ok":true}\n'),
    ("broken", b'{"ok":\n'),
    ("not utf-8", b'{"ok":"\xff"}\n'),
    ("deep", b'{"ok":' + b"[" * 200_000 + b"]" * 200_000 + b"}\n"),
    ("long", b'{"ok":"' + b"x" * sockline.MAX_LINE_BYTES + b'"}\n'),
)


def saying(line: bytes) -> Handle:
    def handle(connection: socket.socket, _stopped: threading.Event) -> None:
        read_request_line(connection)
        connection.sendall(line)

    return handle


def trickling(connection: socket.socket, stopped: threading.Event) -> None:
    read_request_line(connection)
    for byte in SLOW_ANSWER:
        if stopped.wait(0.05):
            return
        connection.sendall(bytes([byte]))


def silent(connection: socket.socket, stopped: threading.Event) -> None:
    read_request_line(connection)
    stopped.wait(PEER_PATIENCE_S)


def deaf(_connection: socket.socket, stopped: threading.Event) -> None:
    stopped.wait(PEER_PATIENCE_S)


def endless(connection: socket.socket, stopped: threading.Event) -> None:
    read_request_line(connection)
    while not stopped.is_set():
        connection.sendall(b"x" * 65536)


def card_argv(title: str = CARD_TITLE, options: tuple[str, ...] = CARD_OPTIONS, number: str = "7") -> list[str]:
    argv = ["card", "--title", title, "--project", "Workstation", "--about", CARD_ABOUT, "--context", CARD_CONTEXT]
    argv += ["--pick", "A", "--pick-why", CARD_WHY, "--category", "try-it"]
    argv += ["--number", number] if number else []
    for option in options:
        argv += ["--option", option]
    return argv


def stored_reply(client_id: str = "c1", body: str = "Done. It matches.") -> Json:
    return {
        **reply_envelope(body, client_id, ["m1"], SEAT, 0, EPOCH),
        "attachments": [{"mime": "image/png", "name": "shot.png", "sha256": STORED_PNG, "size": 64}],
        "quote": {"id": "m1", "text": "door file"},
    }


def card_item(card_id: str = "bot-a-7") -> Json:
    card = {
        "about": CARD_ABOUT,
        "category": ["try-it"],
        "context": CARD_CONTEXT,
        "door": "two-way",
        "id": card_id,
        "lane": SEAT,
        "options": [{"label": "A. Ship it now", "pick": True}, {"label": "B. Wait for the review", "pick": False}],
        "pick_why": CARD_WHY,
        "project": "Workstation",
        "title": CARD_TITLE,
    }
    return {
        "at_unix": EPOCH,
        "card": card,
        "format": "card/1",
        "gen": 0,
        "id": f"card-{card_id}",
        "kind": "card",
        "seat_id": SEAT,
    }


def no_bot_route(*_request: object) -> tuple[int, bytes]:
    raise AssertionError("a pull never calls the bot routes")


def sock_home(path: pathlib.Path, seat_id: str = SEAT, token: str = SOCK_TOKEN) -> SeatSocketHome:
    return SeatSocketHome(path, seat_id, Secret(token))


class ParkedHome:
    def __init__(self, home: RichHome, park_sends: bool = False) -> None:
        self.home = home
        self.park_sends = park_sends
        self.parked = threading.Event()
        self.release = threading.Event()
        self.uploads = 0

    def park(self) -> None:
        if self.parked.is_set():
            return
        self.parked.set()
        if not self.release.wait(PEER_PATIENCE_S):
            raise AssertionError("the parked delivery was never released")

    def fetch(self) -> list[dict[str, object]]:
        return self.home.fetch()

    def send(self, item: Mapping[str, object]) -> None:
        if self.park_sends:
            self.park()
        self.home.send(item)

    def put_media(self, name: str, path: pathlib.Path) -> StoredMedia:
        self.uploads += 1
        if not self.park_sends:
            self.park()
        return self.home.put_media(name, path)


class SocklineTest(WireCase):
    def setUp(self) -> None:
        super().setUp()
        self.path = self.tmp / "s.sock"

    @contextlib.contextmanager
    def serving(self, handle: Handle) -> Iterator[SocketPeer]:
        peer = SocketPeer(self.path, handle)
        try:
            yield peer
        finally:
            peer.close()

    def test_one_canonical_line_goes_out_then_the_body_and_the_first_line_back_is_the_answer(self) -> None:
        received = bytearray()
        body = [b"\x00\x01", b"\n\xff" * 3, b"tail"]
        request = {"size": 12, "op": "media", "name": "caf\u00e9.bin"}
        line = b'{"name":"caf\xc3\xa9.bin","op":"media","size":12}\n'

        def handle(connection: socket.socket, _stopped: threading.Event) -> None:
            while len(received) < len(line) + 12:
                received.extend(connection.recv(65536))
            connection.sendall(b'{"ok":true,"sha256":"ab"}\nnoise after the line')

        with self.serving(handle):
            self.assertEqual(sockline.call(self.path, request, body), {"ok": True, "sha256": "ab"})
        self.assertEqual(bytes(received), line + b"".join(body))

    def test_a_trickling_silent_or_deaf_peer_cannot_outlast_the_overall_deadline(self) -> None:
        flood = (b"x" * 65536 for _ in range(256))
        for name, handle, body in (("trickling", trickling, ()), ("silent", silent, ()), ("deaf", deaf, flood)):
            with self.subTest(peer=name), self.serving(handle) as peer:
                started = time.monotonic()
                with self.assertRaises(TimeoutError):
                    sockline.call(self.path, {"op": "inbox"}, body, DEADLINE_S)
                self.assertLess(time.monotonic() - started, DEADLINE_S + SLACK_S)
                self.assertEqual(peer.connections, 1)

    def test_an_answer_that_is_not_one_json_object_line_is_never_returned(self) -> None:
        for name, line in HOSTILE_ANSWERS:
            with self.subTest(answer=name), self.serving(saying(line)) as peer:
                with self.assertRaises(sockline.FAILURES):
                    sockline.call(self.path, {"op": "inbox"})
                self.assertEqual(peer.connections, 1)

    def test_an_endless_answer_is_cut_off_and_a_large_legal_one_is_read_whole(self) -> None:
        with self.serving(endless):
            started = time.monotonic()
            with self.assertRaises(ValueError):
                sockline.call(self.path, {"op": "inbox"}, (), 4.0)
            self.assertLess(time.monotonic() - started, 2.0)
        large = {"messages": [{"text": "x" * 500_000}], "ok": True}
        with self.serving(saying((canonical_json(large) + "\n").encode("utf-8"))):
            self.assertEqual(sockline.call(self.path, {"op": "inbox"}), large)

    def test_only_this_users_own_socket_is_ever_dialled(self) -> None:
        plain = self.file("plain", b"not a socket")
        link = self.tmp / "link.sock"
        link.symlink_to(self.path)
        with self.serving(saying(b'{"ok":true}\n')) as peer:
            for name, path, error in (
                ("file", plain, PermissionError),
                ("directory", self.tmp, PermissionError),
                ("symlink", link, PermissionError),
                ("absent", self.tmp / "absent.sock", FileNotFoundError),
            ):
                with self.subTest(path=name), self.assertRaises(error):
                    sockline.call(path, {"op": "inbox"})
            with mock.patch.object(os, "geteuid", return_value=os.geteuid() + 1), self.assertRaises(PermissionError):
                sockline.call(self.path, {"op": "inbox"})
            self.assertEqual(peer.connections, 0)
            self.assertEqual(sockline.call(self.path, {"op": "inbox"}), {"ok": True})

    def test_a_peer_that_answers_early_and_hangs_up_mid_body_still_has_its_answer_read(self) -> None:
        hung_up = threading.Event()

        def handle(connection: socket.socket, _stopped: threading.Event) -> None:
            read_request_line(connection)
            connection.sendall(b'{"error":"too_large","ok":false}\n')
            connection.close()
            hung_up.set()

        def body() -> Iterator[bytes]:
            hung_up.wait(PEER_PATIENCE_S)
            for _ in range(64):
                yield b"x" * 65536

        with self.serving(handle):
            started = time.monotonic()
            answer = sockline.call(self.path, {"op": "media"}, body(), 4.0)
            self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(answer, {"error": "too_large", "ok": False})


class SeatSocketHomeTest(WireCase):
    def setUp(self) -> None:
        super().setUp()
        self.desk = FakeDesk()
        self.server = LineSocketServer(self.tmp / "local" / "seat.sock", self.desk)
        self.addCleanup(self.server.close)
        self.home = sock_home(self.server.path)
        self.absent = sock_home(self.tmp / "absent.sock")

    def queue_reply(self, msg_id: str, client_id: str) -> None:
        self.chat(msg_id)
        request = ReplyRequest(body="On it.", to=(msg_id,), client_id=client_id)
        self.assertFalse(rich_reply(self.seat, self.journal, self.absent, request, EPOCH).flushed)

    def test_the_inbox_is_asked_for_by_seat_and_a_forward_keeps_where_it_came_from(self) -> None:
        self.desk.captain_says("m1", "Check the door file.", forwarded=True)
        extras = {
            "attachments": [{"mime": "image/png", "name": "door.png", "sha256": STORED_PNG, "size": 64}],
            "quote": {"id": "m0", "text": "the door"},
        }
        self.desk.messages.append({**chat_envelope("m2", "captain", "And the window.", EPOCH), **extras})
        fetched = self.home.fetch()
        self.assertEqual(self.desk.requests, [{"op": "inbox", "seat_id": SEAT}])
        self.assertEqual(
            fetched,
            [
                {**chat_envelope("m1", "captain", "Check the door file.", EPOCH), "forwardedFrom": ORIGIN},
                {**chat_envelope("m2", "captain", "And the window.", EPOCH), **extras},
            ],
        )
        parsed = [envelope_from(chat) for chat in fetched]
        self.assertEqual([getattr(envelope, "id", None) for envelope in parsed], ["m1", "m2"])
        self.assertEqual([getattr(envelope, "forwarded_from", "") for envelope in parsed], [ORIGIN, None])

    def test_a_chat_whose_origin_is_not_whole_and_well_formed_is_no_seat_chat(self) -> None:
        chat = chat_envelope("m1", "captain", "Check the door file.", EPOCH)
        self.assertIsNotNone(envelope_from({**chat, "forwardedFrom": ORIGIN}))
        for sender in ("captain", "bot"):
            self.assertIsNotNone(envelope_from({**chat, "forwardedFrom": {**ORIGIN, "from": sender}}))
        malformed: dict[str, object] = {
            "not an object": "bot-b",
            "nothing": None,
            "a missing key": {key: value for key, value in ORIGIN.items() if key != "at"},
            "a stray key": {**ORIGIN, "note": "x"},
            "a seat with a path in it": {**ORIGIN, "seatId": "../bot-b"},
            "an empty seat": {**ORIGIN, "seatId": ""},
            "an empty message id": {**ORIGIN, "messageId": ""},
            "a message id that is too long": {**ORIGIN, "messageId": "m" * 201},
            "a sender that is neither side": {**ORIGIN, "from": "seat"},
            "a time that is not text": {**ORIGIN, "at": 1_796_847_000},
            "a time that is too long": {**ORIGIN, "at": "2" * 41},
            "a short digest": {**ORIGIN, "textSha256": "0" * 63},
            "a digest in capitals": {**ORIGIN, "textSha256": "A" * 64},
            "half a surrogate pair": {**ORIGIN, "messageId": "cut \ud83d here"},
        }
        for label, origin in malformed.items():
            with self.subTest(origin=label):
                self.assertIsNone(envelope_from({**chat, "forwardedFrom": origin}))

    def test_a_receipt_goes_as_the_stage_1b_receipt_with_its_op(self) -> None:
        self.desk.captain_says("m1", "Check the door file.")
        self.home.send(receipt_envelope("read", "m1", SEAT, 3, EPOCH))
        self.assertEqual(
            self.desk.requests,
            [
                {
                    "at_unix": EPOCH,
                    "format": "chat-receipt/1",
                    "gen": 3,
                    "id": "receipt-read-m1",
                    "kind": "receipt",
                    "msg_id": "m1",
                    "op": "receipt",
                    "seat_id": SEAT,
                    "state": "read",
                }
            ],
        )
        self.assertEqual(self.desk.marks, [("m1", "read")])

    def test_a_rich_reply_uploads_first_and_names_the_stored_sha_and_a_plain_quote(self) -> None:
        self.desk.captain_says("m1", "Check the door file.")
        self.chat("m1", "Check the door file.")
        request = ReplyRequest(
            body="Done. It matches.",
            to=("m1",),
            client_id="c1",
            quote_id="m1",
            quote_text="door file",
            attachments=(self.file("shot.png", PNG),),
        )
        self.assertTrue(rich_reply(self.seat, self.journal, self.home, request, EPOCH).flushed)
        self.assertEqual([entry["op"] for entry in self.desk.requests], ["media", "reply"])
        self.assertEqual(self.desk.requests[0], {"name": "shot.png", "op": "media", "seat_id": SEAT, "size": len(PNG)})
        self.assertEqual(self.desk.uploads, [PNG])
        self.assertNotEqual(STORED_PNG, sha256_hex(PNG))
        self.assertEqual(
            self.desk.requests[1],
            {
                "answers": ["m1"],
                "at_unix": EPOCH,
                "attachments": [{"name": "shot.png", "sha256": STORED_PNG}],
                "body": "Done. It matches.",
                "client_id": "c1",
                "format": "chat-reply/1",
                "gen": self.seat.read_gen(),
                "id": "reply-c1",
                "kind": "reply",
                "op": "reply",
                "quote": {"id": "m1", "text": "door file"},
                "seat_id": SEAT,
            },
        )
        self.assertEqual((self.journaled(ANSWER), self.queued_ids(), self.refused_ids()), ([["m1", "c1"]], [], []))

    def test_a_plain_reply_carries_no_attachment_or_quote_key(self) -> None:
        self.chat("m1")
        rich_reply(self.seat, self.journal, self.home, ReplyRequest(body="On it.", to=("m1",), client_id="c1"), EPOCH)
        self.assertEqual([set(entry) for entry in self.desk.requests], [set(REPLY_KEYS)])
        self.assertEqual(self.desk.chats["c1"]["body"], "On it.")

    def test_every_request_carries_the_seats_token(self) -> None:
        self.desk.captain_says("m1", "Check the door file.")
        self.home.fetch()
        self.home.send(receipt_envelope("read", "m1", SEAT, 3, EPOCH))
        self.home.send(reply_envelope("On it.", "c1", [], SEAT, 0, EPOCH))
        self.home.put_media("shot.png", self.file("shot.png", PNG))
        self.home.send(card_item())
        self.assertEqual(
            ([entry["op"] for entry in self.desk.requests], self.desk.tokens),
            (["inbox", "receipt", "reply", "media", "card"], [SOCK_TOKEN] * 5),
        )

    def test_a_token_the_store_does_not_take_is_a_setup_fault_that_keeps_the_reply_queued(self) -> None:
        self.queue_reply("m1", "c1")
        wrong = sock_home(self.server.path, token="0" * 64)
        with self.assertRaises(HomeStoreError) as failure:
            wrong.fetch()
        self.assertIs(type(failure.exception), HomeStoreError)
        self.assertIn("QD_BOT_TOKEN_FILE", str(failure.exception))
        self.assertNotIn("0" * 64, str(failure.exception))
        stopped = flush(self.seat, self.journal, wrong)
        self.assertEqual((stopped.sent, stopped.refused, stopped.pending, stopped.reachable), ((), (), 1, False))
        self.assertEqual((self.queued_ids(), self.refused_ids(), self.desk.chats), (["reply-c1"], [], {}))
        self.assertEqual(flush(self.seat, self.journal, self.home).sent, ("reply-c1",))

    def test_the_stored_media_answer_describes_the_cleaned_bytes(self) -> None:
        stored = self.home.put_media("shot.png", self.file("shot.png", PNG))
        self.assertEqual(stored, StoredMedia(sha256=STORED_PNG, mime="image/png", size_bytes=len(cleaned(PNG))))
        self.assertEqual(self.desk.uploads, [PNG])

    def test_a_card_goes_as_the_local_card_with_lettered_keys(self) -> None:
        request = CardRequest(
            title=CARD_TITLE,
            options=CARD_OPTIONS,
            pick="A",
            pick_why=CARD_WHY,
            project="Workstation",
            about=CARD_ABOUT,
            context=CARD_CONTEXT,
            categories=("try-it",),
            note="The longer story.",
            number=7,
        )
        made = create_card(self.seat, self.journal, self.home, request, EPOCH)
        self.assertEqual((made.card_id, made.flushed), ("bot-a-7", True))
        [sent] = self.desk.requests
        body = sent.pop("body")
        self.assertEqual(
            sent,
            {
                "card_id": "bot-a-7",
                "op": "card",
                "options": [{"key": "A", "label": "Ship it now"}, {"key": "B", "label": "Wait for the review"}],
                "seat_id": SEAT,
                "sent_at_unix": EPOCH,
                "title": CARD_TITLE,
            },
        )
        for words in (CARD_ABOUT, CARD_CONTEXT, CARD_WHY, "The longer story."):
            self.assertIn(words, body)
        self.assertEqual(list(self.desk.cards), ["bot-a-7"])

    def test_error_codes_sort_into_refused_deferred_and_down(self) -> None:
        item = reply_envelope("On it.", "c1", [], SEAT, 0, EPOCH)
        picture = self.file("shot.png", PNG)
        table = (
            *((code, HomeRefusedError) for code in REFUSED_CODES),
            *((code, HomeDeferredError) for code in DEFERRED_CODES),
            *((code, HomeStoreError) for code in DOWN_CODES),
        )
        for code, expected in table:
            with self.subTest(code=code):
                self.desk.errors = {"media": code, "reply": code}
                with self.assertRaises(HomeStoreError) as sent:
                    self.home.send(item)
                with self.assertRaises(HomeStoreError) as stored:
                    self.home.put_media("shot.png", picture)
                self.assertEqual((type(sent.exception), type(stored.exception)), (expected, expected))
        self.desk.errors = {}
        with self.assertRaises(HomeStoreError) as unknown:
            sock_home(self.server.path, "bot-b").send({**item, "seat_id": "bot-b"})
        self.assertIs(type(unknown.exception), HomeStoreError)
        self.assertEqual(self.desk.chats, {})

    def test_a_refusal_sets_a_queued_reply_aside_a_deferral_keeps_it_and_a_down_store_stops_the_flush(self) -> None:
        for number in (1, 2, 3):
            self.queue_reply(f"m{number}", f"c{number}")
        self.assertEqual((self.journaled(ANSWER), owed(self.seat, self.journal)), ([], ["m1", "m2", "m3"]))
        self.desk.client_errors = {"c1": "bad_request", "c2": "too_large"}
        sorted_out = flush(self.seat, self.journal, self.home)
        self.assertEqual(
            (sorted_out.sent, sorted_out.refused, sorted_out.pending, sorted_out.reachable),
            (("reply-c3",), ("reply-c1",), 1, True),
        )
        self.assertEqual((self.queued_ids(), self.refused_ids()), (["reply-c2"], ["reply-c1"]))
        self.assertEqual((self.journaled(ANSWER), owed(self.seat, self.journal)), ([["m3", "c3"]], ["m1", "m2"]))
        self.queue_reply("m4", "c4")
        self.desk.client_errors = {"c2": "unknown_op"}
        stopped = flush(self.seat, self.journal, self.home)
        self.assertEqual((stopped.sent, stopped.refused, stopped.pending, stopped.reachable), ((), (), 2, False))
        self.assertNotIn("c4", [entry.get("client_id") for entry in self.desk.of("reply")])
        self.desk.client_errors = {}
        self.assertEqual(flush(self.seat, self.journal, self.home).sent, ("reply-c2", "reply-c4"))
        self.assertEqual((owed(self.seat, self.journal), self.refused_ids()), (["m1"], ["reply-c1"]))

    def down(self, home: SeatSocketHome) -> None:
        item = reply_envelope("On it.", "c1", [], SEAT, 0, EPOCH)
        picture = self.tmp / "shot.png"
        picture.write_bytes(PNG)
        caught = []
        for action in (home.fetch, lambda: home.send(item), lambda: home.put_media("shot.png", picture)):
            with self.assertRaises(HomeStoreError) as failure:
                action()
            caught.append(type(failure.exception))
        self.assertEqual(caught, [HomeStoreError] * 3)

    def test_a_missing_foreign_or_garbled_socket_is_the_store_being_down_never_a_refusal(self) -> None:
        self.down(self.absent)
        self.down(sock_home(self.file("plain", b"not a socket")))
        path = self.tmp / "hostile.sock"
        for name, line in (*HOSTILE_ANSWERS[:12], ("no verdict", b"{}\n"), ("truthy", b'{"ok":"yes"}\n')):
            with self.subTest(answer=name):
                peer = SocketPeer(path, saying(line))
                try:
                    self.down(sock_home(path))
                finally:
                    peer.close()

    def test_a_malformed_media_answer_is_the_store_being_down(self) -> None:
        path = self.tmp / "hostile.sock"
        picture = self.file("shot.png", PNG)
        for line in (b'{"ok":true}\n', b'{"mime":"image/png","ok":true,"sha256":7,"size":72}\n'):
            with self.subTest(line=line):
                peer = SocketPeer(path, saying(line))
                try:
                    with self.assertRaises(HomeStoreError) as failure:
                        sock_home(path).put_media("shot.png", picture)
                finally:
                    peer.close()
                self.assertIs(type(failure.exception), HomeStoreError)


class HttpWireTest(WireCase):
    def test_a_key_file_must_be_private_and_hold_exactly_one_key(self) -> None:
        good = self.file("key", b"value-for-tests\n")
        self.assertEqual(read_secret(good).bearer(), "Bearer value-for-tests")
        self.assertEqual(
            read_secret(self.file("read-only", b"value-for-tests\n", 0o400)).bearer(), "Bearer value-for-tests"
        )
        (self.tmp / "link").symlink_to(good)
        (self.tmp / "folder").mkdir()
        refused = [self.tmp / "link", self.tmp / "folder", self.tmp / "absent"]
        refused += [self.file(f"loose-{mode:o}", b"value-for-tests\n", mode) for mode in (0o644, 0o640, 0o604, 0o660)]
        contents = (
            b"",
            b" \n\n",
            b"two keys\n",
            b"line-one\nline-two\n",
            b"tab\tkey\n",
            b"nul\x00key\n",
            b"caf\xc3\xa9\n",
        )
        refused += [self.file(f"content-{number}", content) for number, content in enumerate(contents)]
        refused.append(self.file("long", b"k" * 4097))
        for path in refused:
            with self.subTest(path=path.name), self.assertRaises(WireConfigError) as failure:
                read_secret(path)
            self.assertNotIn("line-one", str(failure.exception))
            self.assertNotIn("value-for-tests", str(failure.exception))

    def test_a_secret_cannot_be_printed_or_copied_out(self) -> None:
        secret = read_secret(self.file("key", b"value-for-tests\n"))
        shown = (
            repr(secret),
            str(secret),
            f"{secret}",
            f"{secret!r:>40}",
            ascii(secret),
            repr([secret]),
            repr({1: secret}),
        )
        self.assertEqual([text for text in shown if "value-for-tests" in text], [])
        for copier in (copy.copy, copy.deepcopy, pickle.dumps, json.dumps):
            with self.subTest(copier=copier.__name__), self.assertRaises(TypeError):
                copier(secret)
        self.assertFalse(hasattr(secret, "__dict__"))

    def test_keys_only_travel_over_https_or_to_this_machine(self) -> None:
        secret = Secret("value-for-tests")
        allowed = (
            ("https://example.test", "example.test"),
            ("https://example.test:8443/base", "example.test"),
            ("http://127.0.0.1:8787", "127.0.0.1"),
            ("http://localhost:8787", "localhost"),
            ("http://[::1]:8787", "::1"),
        )
        for url, host in allowed:
            with self.subTest(url=url):
                self.assertEqual(check_origin(url).hostname, host)
                self.assertEqual(BotRoutes(url + "/", secret).base_url, url)
                self.assertEqual(JmapMail(url, secret, "captain", RefusedCopies(self.seat.unsent)).session_url, url)
        refused = (
            "http://example.test",
            "http://127.0.0.1.example.test",
            "http://localhost.example.test",
            "http://0.0.0.0:8787",
            "ftp://127.0.0.1",
            "file:///tmp/key",
            "https://user@example.test",
            "https://user:word@example.test",
            "https://",
            "example.test",
            "",
        )
        for url in refused:
            with self.subTest(url=url):
                with self.assertRaises(WireConfigError):
                    check_origin(url)
                with self.assertRaises(WireConfigError):
                    BotRoutes(url, secret)
                with self.assertRaises(WireConfigError):
                    JmapMail(url, secret, "captain", RefusedCopies(self.seat.unsent))


class BotRoutesTest(WireCase):
    def setUp(self) -> None:
        super().setUp()
        self.http = LoopbackHttp()
        self.addCleanup(self.http.close)
        self.bot = BotRoutes(self.http.url + "/", Secret(BOT_TOKEN))
        self.receipt = receipt_envelope("read", "m1", SEAT, 2, EPOCH)
        self.picture = self.file("shot.png", PNG)

    def test_a_receipt_is_posted_as_exact_json_to_the_receipt_route(self) -> None:
        self.bot.receipt(self.receipt)
        [(method, target, headers, body)] = self.http.requests
        self.assertEqual((method, target), ("POST", "/bot/chat/receipt"))
        self.assertEqual(
            (headers["content-type"], headers["authorization"]), ("application/json", f"Bearer {BOT_TOKEN}")
        )
        self.assertEqual(json.loads(body), self.receipt)
        self.assertEqual(set(json.loads(body)), RECEIPT_KEYS)

    def test_media_is_planned_then_posted_raw_with_no_query_and_the_stored_answer_is_returned(self) -> None:
        answer = {"mime": "image/png", "realm": "seat:bot-a", "sha256": STORED_PNG, "size": len(cleaned(PNG))}
        self.http.replies[("POST", "/bot/media")] = (200, json.dumps(answer).encode("utf-8"))
        stored = self.bot.put_media(self.picture)
        [(_, planned, plan_headers, plan), (method, target, headers, body)] = self.http.requests
        self.assertEqual(planned, "/bot/media/plan")
        self.assertEqual(json.loads(plan), {"mime": "image/png", "sha256": sha256_hex(PNG), "size": len(PNG)})
        self.assertEqual(
            (plan_headers["content-type"], plan_headers["authorization"]), ("application/json", f"Bearer {BOT_TOKEN}")
        )
        self.assertEqual((method, target, body), ("POST", "/bot/media", PNG))
        self.assertEqual(headers["content-length"], str(len(PNG)))
        self.assertNotIn("transfer-encoding", headers)
        self.assertEqual(headers["authorization"], f"Bearer {BOT_TOKEN}")
        self.assertEqual(stored, StoredMedia(sha256=STORED_PNG, mime="image/png", size_bytes=len(cleaned(PNG))))
        self.assertEqual(self.http.targets("PUT"), [])

    def plan(self, data: bytes, mime: str, store: str | None = None) -> Json:
        sha256 = sha256_hex(data)
        stored = {"mime": mime, "realm": "seat:bot-a", "sha256": sha256, "size": len(data)}
        self.http.replies[("POST", f"/bot/media/{sha256}/complete")] = (200, json.dumps(stored).encode("utf-8"))
        headers = {
            "content-length": str(len(data)),
            "content-type": mime,
            "x-amz-checksum-sha256": base64.b64encode(bytes.fromhex(sha256)).decode("ascii"),
        }
        url = f"{store or self.http.url}{STORE_PATH}/{sha256}?X-Amz-Expires=60"
        return {"expiresIn": 60, "headers": headers, "mode": "presigned", "url": url}

    def offer(self, plan: object) -> None:
        payload = plan if isinstance(plan, bytes) else json.dumps(plan).encode("utf-8")
        self.http.replies[("POST", "/bot/media/plan")] = (200, payload)

    def test_a_planned_video_goes_straight_to_the_store_without_the_seats_token(self) -> None:
        sha256 = sha256_hex(WEBM)
        plan = self.plan(WEBM, "video/webm")
        self.offer(plan)
        stored = self.bot.put_media(self.file("clip.webm", WEBM))
        self.assertEqual(stored, StoredMedia(sha256=sha256, mime="video/webm", size_bytes=len(WEBM)))
        asked, put, done = self.http.requests
        self.assertEqual(asked[:2], ("POST", "/bot/media/plan"))
        self.assertEqual(json.loads(asked[3]), {"mime": "video/webm", "sha256": sha256, "size": len(WEBM)})
        self.assertEqual(asked[2]["authorization"], f"Bearer {BOT_TOKEN}")
        self.assertEqual((put[0], put[1], put[3]), ("PUT", f"{STORE_PATH}/{sha256}?X-Amz-Expires=60", WEBM))
        self.assertEqual(
            {name: value for name, value in put[2].items() if name not in TRANSPORT_HEADERS}, plan["headers"]
        )
        self.assertNotIn("authorization", put[2])
        self.assertNotIn(BOT_TOKEN, repr(put[1:3]))
        self.assertEqual((done[0], done[1], done[3]), ("POST", f"/bot/media/{sha256}/complete", b"{}"))
        self.assertEqual(
            (done[2]["content-type"], done[2]["authorization"]), ("application/json", f"Bearer {BOT_TOKEN}")
        )

    def test_a_plan_that_names_no_length_still_sends_a_sized_body(self) -> None:
        plan = self.plan(WEBM, "video/webm")
        del plan["headers"]["content-length"]
        self.offer(plan)
        self.bot.put_media(self.file("clip.webm", WEBM))
        [(_, _, headers, body)] = [request for request in self.http.requests if request[0] == "PUT"]
        self.assertEqual((headers["content-length"], body), (str(len(WEBM)), WEBM))
        self.assertNotIn("transfer-encoding", headers)

    def test_the_name_settles_a_type_the_first_bytes_leave_open(self) -> None:
        page = b"Proof of the fix\n<p>It passes.</p>\n"
        held = self.file("held.blob", page)
        answer = {"mime": "text/plain", "realm": "seat:bot-a", "sha256": sha256_hex(page), "size": len(page)}
        self.http.replies[("POST", "/bot/media")] = (200, json.dumps(answer).encode("utf-8"))
        for name in ("notes.html", "notes.txt", None):
            self.bot.put_media(held, name)
        plans = [json.loads(body)["mime"] for _, target, _, body in self.http.requests if target == "/bot/media/plan"]
        self.assertEqual(plans, ["text/html", "text/plain", "text/plain"])

    def test_a_store_that_refuses_or_drops_the_bytes_is_down_and_nothing_is_reported_stored(self) -> None:
        clip = self.file("clip.webm", WEBM)
        sha256 = sha256_hex(WEBM)
        self.offer(self.plan(WEBM, "video/webm"))
        for status in (403, 400, 404, 409, 413, 500, 302):
            with self.subTest(status=status):
                self.http.replies[("PUT", f"{STORE_PATH}/{sha256}")] = (status, b"")
                with self.assertRaises(HomeStoreError) as failure:
                    self.bot.put_media(clip)
                self.assertIs(type(failure.exception), HomeStoreError)
                self.assertIn(f"HTTP {status}", str(failure.exception))
        gone = LoopbackHttp()
        gone.close()
        self.offer(self.plan(WEBM, "video/webm", gone.url))
        with self.assertRaises(HomeStoreError) as failure:
            self.bot.put_media(clip)
        self.assertIs(type(failure.exception), HomeStoreError)
        self.assertNotIn("X-Amz", str(failure.exception))
        self.assertEqual(set(self.http.targets()), {"/bot/media/plan"})

    def test_a_plan_that_is_not_a_usable_upload_is_the_store_being_down_and_no_byte_leaves(self) -> None:
        clip = self.file("clip.webm", WEBM)
        good = self.plan(WEBM, "video/webm")
        path = good["url"].removeprefix(self.http.url)
        plans: dict[str, object] = {
            "not JSON": b"not json",
            "NaN": b'{"mode":NaN}',
            "a list": [],
            "no mode": {},
            "an unknown mode": {**good, "mode": "tape"},
            "no address": {**good, "url": None},
            "plain HTTP to another machine": {**good, "url": f"http://example.test{path}"},
            "an address with a user": {**good, "url": f"https://user@example.test{path}"},
            "headers in a list": {**good, "headers": []},
            "a header that is not text": {**good, "headers": {**good["headers"], "x-extra": 7}},
            "a header that starts another": {**good, "headers": {**good["headers"], "x-extra": "a\r\nX-More: b"}},
            "a header with no name": {**good, "headers": {**good["headers"], "": "a"}},
            "another size": {**good, "headers": {**good["headers"], "Content-Length": "1"}},
        }
        for name, plan in plans.items():
            with self.subTest(plan=name):
                self.offer(plan)
                with self.assertRaises(HomeStoreError) as failure:
                    self.bot.put_media(clip)
                self.assertIs(type(failure.exception), HomeStoreError)
        self.assertEqual(set(self.http.targets()), {"/bot/media/plan"})
        self.assertEqual(self.http.targets("PUT"), [])

    def test_a_refused_plan_or_completion_sorts_like_any_other_answer(self) -> None:
        clip = self.file("clip.webm", WEBM)
        plan = self.plan(WEBM, "video/webm")
        table = (
            *((status, HomeRefusedError) for status in REFUSED_STATUSES),
            *((status, HomeDeferredError) for status in DEFERRED_STATUSES),
            *((status, HomeStoreError) for status in DOWN_STATUSES),
        )
        for route in ("/bot/media/plan", f"/bot/media/{sha256_hex(WEBM)}/complete"):
            for status, expected in table:
                with self.subTest(route=route, status=status):
                    self.offer(plan)
                    kept = self.http.replies[("POST", route)]
                    self.http.replies[("POST", route)] = (status, b"{}")
                    with self.assertRaises(HomeStoreError) as failure:
                        self.bot.put_media(clip)
                    self.assertIs(type(failure.exception), expected)
                    self.http.replies[("POST", route)] = kept
        self.assertEqual(len(self.http.targets("PUT")), len(table))

    def test_a_media_answer_that_names_no_stored_file_is_the_store_being_down(self) -> None:
        for payload in (b"not json", b"[]", b'{"sha256":7,"mime":"image/png","size":64}', b'{"size":NaN}', b"{}"):
            with self.subTest(payload=payload):
                self.http.replies[("POST", "/bot/media")] = (200, payload)
                with self.assertRaises(HomeStoreError) as failure:
                    self.bot.put_media(self.picture)
                self.assertIs(type(failure.exception), HomeStoreError)

    def test_statuses_sort_into_refused_deferred_and_down(self) -> None:
        table = (
            *((status, HomeRefusedError) for status in REFUSED_STATUSES),
            *((status, HomeDeferredError) for status in DEFERRED_STATUSES),
            *((status, HomeStoreError) for status in DOWN_STATUSES),
        )
        for status, expected in table:
            with self.subTest(status=status):
                self.http.replies = dict.fromkeys(
                    (("POST", "/bot/chat/receipt"), ("POST", "/bot/media")), (status, b"{}")
                )
                with self.assertRaises(HomeStoreError) as judged:
                    judge(status, "the home store")
                with self.assertRaises(HomeStoreError) as sent:
                    self.bot.receipt(self.receipt)
                with self.assertRaises(HomeStoreError) as stored:
                    self.bot.put_media(self.picture)
                found = (type(judged.exception), type(sent.exception), type(stored.exception))
                self.assertEqual(found, (expected, expected, expected))
        self.http.replies = {("POST", "/bot/chat/receipt"): (201, b"{}")}
        self.bot.receipt(self.receipt)
        self.assertEqual(len(self.http.requests), 3 * len(table) + 1)

    def test_an_unreachable_home_store_is_down_not_refused(self) -> None:
        gone = LoopbackHttp()
        gone.close()
        bot = BotRoutes(gone.url, Secret(BOT_TOKEN))
        for action in (lambda: bot.receipt(self.receipt), lambda: bot.put_media(self.picture)):
            with self.assertRaises(HomeStoreError) as failure:
                action()
            self.assertIs(type(failure.exception), HomeStoreError)


class JmapMailTest(WireCase):
    def setUp(self) -> None:
        super().setUp()
        self.jmap = FakeJmap()
        self.mail = self.mail_to("captain")

    def mail_to(self, captain: str, jmap: FakeJmap | None = None) -> JmapMail:
        refused = RefusedCopies(self.seat.unsent)
        return JmapMail(SESSION_URL, Secret(MAIL_KEY), captain, refused, jmap or self.jmap)

    def stays_queued(self, item: Json | None = None) -> None:
        with self.assertRaises(HomeStoreError) as failure:
            self.mail_to("captain").chat(item or stored_reply())
        self.assertNotIsInstance(failure.exception, HomeRefusedError)

    def refused_for_good(self, item: Json | None = None) -> None:
        with self.assertRaises(HomeRefusedError):
            self.mail_to("captain").chat(item or stored_reply())

    def test_a_chat_is_mailed_to_the_captain_as_chat_1(self) -> None:
        self.mail.chat(stored_reply())
        [mail] = self.jmap.delivered
        self.assertEqual(
            (mail["subject"], mail["to"], mail["from"]),
            ("CHAT: bot-a", [{"email": f"captain@{DOMAIN}"}], [{"email": f"bot-a@{DOMAIN}"}]),
        )
        self.assertEqual(
            self.jmap.words(),
            {
                "answers": ["m1"],
                "attachments": [{"mime": "image/png", "name": "shot.png", "sha256": STORED_PNG, "size": 64}],
                "bot": "bot-a",
                "clientId": "c1",
                "qd": "chat/1",
                "quote": {"id": "m1", "text": "door file"},
                "text": "Done. It matches.",
            },
        )
        self.assertEqual(self.jmap.held_in("sent"), ["made-1"])
        self.assertEqual({url for _, url, _ in self.jmap.requests}, {SESSION_URL, API_URL})
        self.assertEqual({headers["authorization"] for _, _, headers in self.jmap.requests}, {f"Bearer {MAIL_KEY}"})
        posted = {headers.get("content-type") for method, _, headers in self.jmap.requests if method == "POST"}
        self.assertEqual(posted, {"application/json"})

    def test_a_chat_that_answers_nothing_and_carries_nothing_has_only_its_four_fields(self) -> None:
        self.mail.chat(reply_envelope("Morning.", "c2", [], SEAT, 0, EPOCH))
        self.assertEqual(self.jmap.words(), {"bot": "bot-a", "clientId": "c2", "qd": "chat/1", "text": "Morning."})

    def test_a_stored_reply_under_an_id_the_store_would_drop_is_refused_before_anything_is_mailed(self) -> None:
        for client_id in UNSAFE_CLIENT_IDS:
            with self.subTest(client_id=client_id):
                self.refused_for_good(reply_envelope("On it.", client_id, ["m1"], SEAT, 0, EPOCH))
        self.assertEqual((self.jmap.delivered, self.jmap.requests), ([], []))

    def test_the_captains_address_is_the_configured_account_or_full_address(self) -> None:
        for captain, address in (("skipper", f"skipper@{DOMAIN}"), (f"skipper@{DOMAIN}", f"skipper@{DOMAIN}")):
            with self.subTest(captain=captain):
                jmap = FakeJmap(mailboxes=("skipper",))
                self.mail_to(captain, jmap).chat(stored_reply())
                self.assertEqual([mail["to"] for mail in jmap.delivered], [[{"email": address}]])
        for captain in ("", *MALFORMED_CAPTAINS):
            with self.subTest(captain=captain), self.assertRaisesRegex(WireConfigError, "QD_CAPTAIN"):
                self.mail_to(captain)
        self.assertEqual(self.jmap.requests, [])

    def test_a_submission_that_is_not_pending_queued_nothing_so_the_copy_is_taken_back(self) -> None:
        unknown = FakeJmap(mailboxes=())
        with self.assertRaisesRegex(HomeStoreError, "QD_CAPTAIN") as nobody:
            self.mail_to("captain", unknown).chat(stored_reply())
        self.assertNotIsInstance(nobody.exception, HomeRefusedError)
        self.assertEqual((unknown.delivered, unknown.held_in("sent")), ([], []))
        for undo_status in ("final", "canceled", ""):
            with self.subTest(undo_status=undo_status):
                self.jmap.undo_status = undo_status
                self.stays_queued()
                self.assertEqual((self.jmap.delivered, self.jmap.held_in("sent")), ([], []))
        self.jmap.undo_status = None
        self.mail_to("captain").chat(stored_reply())
        self.assertEqual((self.jmap.subjects(), len(self.jmap.held_in("sent"))), (["CHAT: bot-a"], 1))

    def test_a_copy_that_cannot_be_taken_back_still_keeps_the_reply(self) -> None:
        self.jmap.undo_status = "final"
        self.jmap.frozen = True
        self.stays_queued()
        self.stays_queued()
        self.assertEqual((self.jmap.delivered, self.jmap.made), ([], 1))

    def test_a_refused_copy_stranded_in_sent_is_taken_back_and_never_counts_as_delivered(self) -> None:
        for fault in ("notUpdated", "HTTP 503", "dropped"):
            with self.subTest(fault=fault):
                jmap = FakeJmap(mailboxes=())
                jmap.take_back_faults = [fault]
                for stranded in (["made-1"], []):
                    with self.assertRaises(HomeStoreError) as failure:
                        self.mail_to("captain", jmap).chat(stored_reply())
                    self.assertNotIsInstance(failure.exception, HomeRefusedError)
                    self.assertEqual((jmap.delivered, jmap.held_in("sent")), ([], stranded))
                jmap.mailboxes = {"captain"}
                self.mail_to("captain", jmap).chat(stored_reply())
                self.mail_to("captain", jmap).chat(stored_reply())
                self.assertEqual((jmap.subjects(), jmap.held_in("sent"), jmap.made), (["CHAT: bot-a"], ["made-3"], 3))

    def test_server_trouble_is_transient_and_only_a_bad_message_is_permanent(self) -> None:
        for method in ("Identity/get", "Mailbox/get", "Email/query", "Email/set", "EmailSubmission/set"):
            for reason in ("serverUnavailable", "serverFail", "rateLimit"):
                with self.subTest(method=method, reason=reason):
                    self.jmap.method_errors = {method: reason}
                    self.stays_queued()
        self.jmap.method_errors = {}
        for status in (*REFUSED_STATUSES, *DEFERRED_STATUSES, *DOWN_STATUSES):
            with self.subTest(status=status):
                self.jmap.status = status
                self.stays_queued()
        self.jmap.status = 200
        for reason in ("rateLimit", "overQuota"):
            with self.subTest(set_error=reason):
                self.jmap.draft_refusal, self.jmap.submission_refusal = reason, None
                self.stays_queued()
                self.jmap.draft_refusal, self.jmap.submission_refusal = None, reason
                self.stays_queued()
        for reason in ("invalidEmail", "invalidProperties"):
            with self.subTest(set_error=reason):
                self.jmap.draft_refusal, self.jmap.submission_refusal = reason, None
                self.refused_for_good()
                self.jmap.draft_refusal, self.jmap.submission_refusal = None, reason
                self.refused_for_good()
        self.assertEqual(self.jmap.delivered, [])

    def test_a_resend_under_one_client_id_never_mails_the_captain_twice(self) -> None:
        self.jmap.lost = {"EmailSubmission/set"}
        self.stays_queued()
        self.assertEqual(len(self.jmap.delivered), 1)
        self.mail_to("captain").chat(stored_reply())
        self.mail.chat(stored_reply())
        self.assertEqual((len(self.jmap.delivered), self.jmap.made), (1, 1))
        self.refused_for_good(stored_reply(body="Other words."))
        self.mail.chat(stored_reply("c2", "Other words."))
        self.assertEqual([words["clientId"] for words in map(self.jmap.words, (0, 1))], ["c1", "c2"])
        self.assertEqual(self.jmap.made, 2)

    def test_a_card_is_mailed_as_card_1_once_and_only_under_the_bots_own_id(self) -> None:
        self.mail.card(card_item())
        self.mail_to("captain").card(card_item())
        [mail] = self.jmap.delivered
        self.assertEqual((mail["subject"], mail["to"]), (f"CARD: {CARD_TITLE}", [{"email": f"captain@{DOMAIN}"}]))
        self.assertEqual(
            self.jmap.words(),
            {
                "about": CARD_ABOUT,
                "card": "bot-a-7",
                "category": ["try-it"],
                "context": CARD_CONTEXT,
                "door": "two-way",
                "id": "bot-a-7",
                "lane": "bot-a",
                "options": [
                    {"label": "A. Ship it now", "pick": True},
                    {"label": "B. Wait for the review", "pick": False},
                ],
                "pick_why": CARD_WHY,
                "project": "Workstation",
                "qd": "card/1",
                "title": CARD_TITLE,
            },
        )
        for card_id in ("bot-b-7", "bot-a7", "Q7", "7"):
            with self.subTest(card_id=card_id), self.assertRaises(HomeRefusedError):
                self.mail.card(card_item(card_id))
        self.assertEqual(self.jmap.made, 1)

    def test_a_card_cannot_replace_its_schema_marker_or_its_card_reference(self) -> None:
        item = card_item()
        item["card"] = {**item["card"], "card": "bot-b-1", "qd": "chat/1"}
        self.mail.card(item)
        self.assertEqual((self.jmap.words()["qd"], self.jmap.words()["card"]), ("card/1", "bot-a-7"))

    def test_an_ack_marks_every_inbox_copy_handled_and_nothing_else(self) -> None:
        self.jmap.add("in-1", "inbox", "qd.mail-1@example.test")
        self.jmap.add("in-2", "inbox", "qd.mail-1@example.test")
        self.jmap.add("in-3", "inbox", "qd.mail-2@example.test")
        self.jmap.add("out-1", "sent", "qd.mail-3@example.test")
        self.mail.ack("qd.mail-1@example.test")
        marks = {email_id: email["keywords"] for email_id, email in self.jmap.emails.items()}
        handled = {"qd-handled": True}
        self.assertEqual(marks, {"in-1": handled, "in-2": handled, "in-3": {}, "out-1": {}})
        for mail_id in ("qd.mail-9@example.test", "qd.mail-3@example.test"):
            with self.subTest(mail_id=mail_id), self.assertRaises(HomeRefusedError):
                self.mail.ack(mail_id)
        self.jmap.frozen = True
        with self.assertRaises(HomeStoreError) as failure:
            self.mail.ack("qd.mail-2@example.test")
        self.assertIs(type(failure.exception), HomeStoreError)
        self.assertEqual(self.jmap.emails["in-3"]["keywords"], {})

    def test_captain_chats_are_pulled_oldest_first_as_seat_chat_1_under_their_mail_ids(self) -> None:
        extras = {
            "attachments": [{"mime": "image/png", "name": "door.png", "sha256": STORED_PNG, "size": 64}],
            "forwardedFrom": {
                "at": "2026-12-10T03:29:00-05:00",
                "from": "bot",
                "messageId": f"qd.{'0' * 32}.bot-b@{DOMAIN}",
                "seatId": "bot-b",
                "textSha256": STORED_PNG,
            },
            "quote": {"id": "m0", "text": "the door"},
        }
        late = self.jmap.deliver("in-1", captain_mail("r2", "And the window.", "2026-12-10T08:31:00Z", **extras))
        self.jmap.add("in-2", "inbox", "qd.mail-1@example.test")
        early = self.jmap.deliver("in-3", captain_mail("r1", "Check the door file."))
        self.jmap.add("out-1", "sent", "qd.mail-2@example.test")
        fetched = HostedHome(BotRoutes("https://example.test", Secret(BOT_TOKEN), no_bot_route), self.mail).fetch()
        self.assertEqual(
            fetched,
            [
                chat_envelope(early, "captain", "Check the door file.", RECEIVED_UNIX),
                {**chat_envelope(late, "captain", "And the window.", RECEIVED_UNIX + 60), **extras},
            ],
        )
        self.assertEqual([getattr(envelope_from(chat), "id", None) for chat in fetched], [early, late])
        self.assertRegex(early, rf"\Aqd\.[0-9a-f]{{32}}\.captain@{DOMAIN}\Z")
        asked = [(name, args) for name, args in self.jmap.calls if name.startswith("Email/")]
        self.assertEqual(
            asked,
            [
                (
                    "Email/query",
                    {
                        "accountId": "acct-1",
                        "filter": {"inMailbox": "box-inbox"},
                        "limit": 256,
                        "position": 0,
                        "sort": OLDEST_FIRST,
                    },
                ),
                (
                    "Email/get",
                    {
                        "accountId": "acct-1",
                        "fetchTextBodyValues": True,
                        "ids": ["in-3", "in-1", "in-2"],
                        "properties": [
                            "id",
                            "messageId",
                            "from",
                            "sender",
                            "subject",
                            "receivedAt",
                            "textBody",
                            "bodyValues",
                        ],
                    },
                ),
            ],
        )

    def test_mail_that_is_not_the_captains_chat_for_this_bot_is_never_pulled(self) -> None:
        good = captain_mail("r1", "Check the door file.")
        words = json.loads(good["bodyValues"]["b"]["value"])

        def worded(**changes: object) -> Json:
            return {"bodyValues": {"b": {"value": json.dumps({**words, **changes})}}}

        strangers: dict[str, Json] = {
            "another bot's chat subject": {"subject": "CHAT: bot-b"},
            "a card subject": {"subject": "CARD: Ship the door fix today?"},
            "a chat subject with more words": {"subject": "CHAT: bot-a now"},
            "no subject": {"subject": None},
            "another sender": {"from": [{"email": f"bot-b@{DOMAIN}"}]},
            "the captain's name at another domain": {"from": [{"email": "captain@elsewhere.example.test"}]},
            "the captain's address only as a display name": {
                "from": [{"email": f"bot-b@{DOMAIN}", "name": CAPTAIN_ADDRESS}]
            },
            "the captain beside a second sender": {"from": [{"email": CAPTAIN_ADDRESS}, {"email": f"bot-b@{DOMAIN}"}]},
            "no sender": {"from": None},
            "an empty sender list": {"from": []},
            "a sender that is not a list": {"from": {"email": CAPTAIN_ADDRESS}},
            "a sender entry that is bare text": {"from": [CAPTAIN_ADDRESS]},
            "a sender address that is not text": {"from": [{"email": 7}]},
            "a Sender header that names someone else": {"sender": [{"email": f"bot-b@{DOMAIN}"}]},
            "a Sender header that is not a list": {"sender": CAPTAIN_ADDRESS},
            "words that are not JSON": {"bodyValues": {"b": {"value": "Check the door file."}}},
            "words that are a list": {"bodyValues": {"b": {"value": "[]"}}},
            "words that hold a constant": {"bodyValues": {"b": {"value": '{"qd":"chat/1","bot":"bot-a","text":NaN}'}}},
            "words nested too deep": {"bodyValues": {"b": {"value": "[" * 200_000 + "]" * 200_000}}},
            "another schema": worded(qd="chat/2"),
            "words for another bot": worded(bot="bot-b"),
            "text that is not text": worded(text=7),
            "no body part": {"textBody": []},
            "a body part that names no value": {"textBody": [{"partId": "z", "type": "text/plain"}]},
            "body parts that are not parts": {"textBody": [7, {"partId": ["b"]}]},
            "body values that are not a mapping": {"bodyValues": 7},
            "a body value that is not a mapping": {"bodyValues": {"b": "Check the door file."}},
            "no message id": {"messageId": None},
            "an empty message id list": {"messageId": []},
            "a message id that is not text": {"messageId": [7]},
            "a message id that is not a list": {"messageId": f"qd.{'1' * 32}.{CAPTAIN_ADDRESS}"},
            "no arrival time": {"receivedAt": None},
            "an arrival time that is not a date": {"receivedAt": "yesterday"},
            "an arrival time without a zone": {"receivedAt": "2026-12-10T08:30:00"},
            "an arrival time that is a number": {"receivedAt": RECEIVED_UNIX},
        }
        for label, changes in strangers.items():
            with self.subTest(mail=label):
                jmap = FakeJmap()
                jmap.deliver("odd-1", {**captain_mail("s1", "Not for the seat."), **changes})
                wanted = jmap.deliver("in-1", good)
                self.assertEqual([chat["id"] for chat in self.mail_to("captain", jmap).fetch()], [wanted])

    def test_the_captains_own_address_is_taken_in_any_letter_case_and_as_the_sender_header(self) -> None:
        own = (
            {"from": [{"email": "Captain@Example.TEST", "name": "The Captain"}]},
            {"sender": [{"email": CAPTAIN_ADDRESS}]},
            {"sender": []},
        )
        for captain in ("captain", CAPTAIN_ADDRESS, "Captain@Example.Test"):
            for changes in own:
                with self.subTest(captain=captain, changes=changes):
                    jmap = FakeJmap()
                    wanted = jmap.deliver("in-1", {**captain_mail("r1", "Check the door file."), **changes})
                    self.assertEqual([chat["id"] for chat in self.mail_to(captain, jmap).fetch()], [wanted])

    def test_one_message_is_pulled_once_and_a_later_pull_reads_only_mail_it_has_not_judged(self) -> None:
        first = self.jmap.deliver("in-1", captain_mail("r1", "Check the door file."))
        self.jmap.deliver("in-2", captain_mail("r1", "Check the door file.", "2026-12-10T08:30:05Z"))
        self.jmap.deliver("odd-1", {**captain_mail("s1", "Not for the seat."), "subject": "CARD: Ship it?"})
        once = self.mail.fetch()
        self.assertEqual(once, [chat_envelope(first, "captain", "Check the door file.", RECEIVED_UNIX)])
        self.assertEqual(self.mail.fetch(), once)
        second = self.jmap.deliver("in-3", captain_mail("r2", "And the window.", "2026-12-10T08:31:00Z"))
        self.assertEqual([chat["id"] for chat in self.mail.fetch()], [first, second])
        read = [args["ids"] for name, args in self.jmap.calls if name == "Email/get"]
        self.assertEqual(read, [["in-1", "odd-1", "in-2"], ["in-3"]])

    def test_an_inbox_longer_than_one_page_is_pulled_whole(self) -> None:
        stamps = [f"2026-12-10T08:{number // 60:02d}:{number % 60:02d}Z" for number in range(300)]
        wanted = [
            self.jmap.deliver(f"in-{number:03d}", captain_mail(f"r{number}", f"Message {number}.", stamp))
            for number, stamp in enumerate(stamps)
        ]
        self.assertEqual([chat["id"] for chat in self.mail.fetch()], wanted)
        self.assertEqual([args["position"] for name, args in self.jmap.calls if name == "Email/query"], [0, 256])

    def test_mail_server_trouble_during_a_pull_is_the_store_being_down_and_the_next_pull_recovers(self) -> None:
        wanted = self.jmap.deliver("in-1", captain_mail("r1", "Check the door file."))
        troubles: dict[str, Callable[[], object]] = {
            "the query is not allowed": lambda: self.jmap.method_errors.update({"Email/query": "forbidden"}),
            "the read fails": lambda: self.jmap.method_errors.update({"Email/get": "serverFail"}),
            "the query answers no list": lambda: self.jmap.swapped.update({"Email/query": {"ids": 7}}),
            "the query lists a number": lambda: self.jmap.swapped.update({"Email/query": {"ids": [7]}}),
            "the query answers nothing": lambda: self.jmap.swapped.update({"Email/query": {}}),
            "the read answers no list": lambda: self.jmap.swapped.update({"Email/get": {"list": 7}}),
            "the read lists a number": lambda: self.jmap.swapped.update({"Email/get": {"list": [7]}}),
            "the read answers nothing": lambda: self.jmap.swapped.update({"Email/get": {}}),
            "the answer is lost": lambda: self.jmap.lost.add("Email/get"),
            "the answer is not an object": lambda: setattr(self.jmap, "raw", b"[]"),
        }
        for status in (401, 429, 500, 503):
            troubles[f"HTTP {status}"] = lambda status=status: setattr(self.jmap, "status", status)
        for label, break_it in troubles.items():
            with self.subTest(trouble=label):
                for mail in (self.mail_to(CAPTAIN_ADDRESS), self.mail_to("captain")):
                    break_it()
                    with self.assertRaises(HomeStoreError) as failure:
                        mail.fetch()
                    self.assertIs(type(failure.exception), HomeStoreError)
                    self.jmap.method_errors, self.jmap.swapped, self.jmap.raw, self.jmap.status = {}, {}, None, 200
                    self.jmap.lost.clear()
                    self.assertEqual([chat["id"] for chat in mail.fetch()], [wanted])

    def test_the_mail_key_never_leaves_the_sessions_own_origin(self) -> None:
        elsewhere = (
            "https://elsewhere.example.test/jmap/",
            "http://mail.example.test/jmap/",
            "https://mail.example.test:8443/jmap/",
            "https://[half-open",
            "https://mail.example.test:port/jmap/",
        )
        for api_url in elsewhere:
            with self.subTest(api_url=api_url):
                jmap = FakeJmap()
                jmap.session["apiUrl"] = api_url
                with self.assertRaises(HomeStoreError):
                    self.mail_to("captain", jmap).chat(stored_reply())
                self.assertEqual({url for _, url, _ in jmap.requests}, {SESSION_URL})

    def test_a_malformed_answer_is_server_trouble_and_never_a_crash(self) -> None:
        shapeless = (None, 7, "text", [], [7])
        misshapen = (
            {"list": 7},
            {"list": [7]},
            {"list": [{"id": ["x"], "role": ["inbox"]}]},
            {"ids": 7},
            {"created": 7, "notCreated": 7},
            {"created": {"m": 7, "s": 7}, "notCreated": {"m": 7, "s": 7}},
            {"updated": [["x"]], "notUpdated": 0},
        )
        for method in ("Identity/get", "Mailbox/get", "Email/query", "Email/set", "EmailSubmission/set"):
            for value in (*shapeless, *misshapen):
                with self.subTest(method=method, value=value):
                    jmap = FakeJmap()
                    jmap.add("in-1", "inbox", "qd.mail-1@example.test")
                    jmap.swapped = {method: value}
                    with contextlib.suppress(HomeStoreError):
                        self.mail_to("captain", jmap).chat(stored_reply())
                    with contextlib.suppress(HomeStoreError):
                        self.mail_to("captain", jmap).ack("qd.mail-1@example.test")
                    self.assertEqual(jmap.delivered, [])
        raws = (
            b'{"methodResponses":7}',
            b'{"methodResponses":[7]}',
            b'{"methodResponses":[["Identity/get",{}]]}',
            b'{"methodResponses":NaN}',
            b"[]",
            b'{"methodResponses":' + b"[" * 200_000 + b"]" * 200_000 + b"}",
        )
        for raw in raws:
            with self.subTest(raw=raw[:40]):
                self.jmap.raw = raw
                self.stays_queued()


class SelectionTest(WireCase):
    def hosted_env(self) -> dict[str, str]:
        return {
            "QD_HOME_URL": "https://example.test",
            "QD_BOT_TOKEN_FILE": str(self.file("bot.key", f"{BOT_TOKEN}\n".encode())),
            "QD_JMAP_SESSION_URL": SESSION_URL,
            "QD_JMAP_KEY_FILE": str(self.file("mail.key", f"{MAIL_KEY}\n".encode())),
            "QD_CAPTAIN": "captain",
        }

    def sock_env(self) -> dict[str, str]:
        return {
            "QD_HOME_SOCK": str(self.tmp / "seat.sock"),
            "QD_BOT_TOKEN_FILE": str(self.file("sock.key", f"{SOCK_TOKEN}\n".encode())),
        }

    def test_the_home_url_selects_hosted_the_socket_selects_local_and_neither_selects_nothing(self) -> None:
        self.assertIsNone(rich_home_from({"HOME": str(self.tmp), "QD_HOME_DIR": str(self.tmp)}, self.seat))
        local = rich_home_from(self.sock_env(), self.seat)
        assert isinstance(local, SeatSocketHome)
        self.assertEqual(
            (local.path, local.seat_id, local.token.bearer()), (self.tmp / "seat.sock", SEAT, f"Bearer {SOCK_TOKEN}")
        )
        hosted = rich_home_from({**self.hosted_env(), "QD_HOME_SOCK": str(self.tmp / "seat.sock")}, self.seat)
        self.assertIsInstance(hosted, HostedHome)
        self.assertIsInstance(hosted, RichHome)

    def test_a_hosted_home_names_each_missing_or_unsafe_setting(self) -> None:
        for name in ("QD_BOT_TOKEN_FILE", "QD_JMAP_SESSION_URL", "QD_JMAP_KEY_FILE", "QD_CAPTAIN"):
            for value in (None, ""):
                env = {key: held for key, held in self.hosted_env().items() if key != name}
                if value is not None:
                    env[name] = value
                with self.subTest(name=name, value=value), self.assertRaisesRegex(WireConfigError, name):
                    rich_home_from(env, self.seat)
        for captain in MALFORMED_CAPTAINS:
            with self.subTest(captain=captain), self.assertRaisesRegex(WireConfigError, "QD_CAPTAIN"):
                rich_home_from({**self.hosted_env(), "QD_CAPTAIN": captain}, self.seat)
        for name in ("QD_HOME_URL", "QD_JMAP_SESSION_URL"):
            with self.subTest(plain_http=name), self.assertRaises(WireConfigError):
                rich_home_from({**self.hosted_env(), name: "http://example.test/jmap/session"}, self.seat)
        for name in ("QD_BOT_TOKEN_FILE", "QD_JMAP_KEY_FILE"):
            loose = str(self.file("loose.key", b"value-for-tests\n", 0o644))
            with self.subTest(loose=name), self.assertRaises(WireConfigError) as failure:
                rich_home_from({**self.hosted_env(), name: loose}, self.seat)
            self.assertNotIn("value-for-tests", str(failure.exception))

    def test_a_local_home_needs_the_seats_private_token_file(self) -> None:
        sock = {"QD_HOME_SOCK": str(self.tmp / "seat.sock")}
        for value in (None, ""):
            env = sock if value is None else {**sock, "QD_BOT_TOKEN_FILE": value}
            with self.subTest(value=value), self.assertRaisesRegex(WireConfigError, "needs QD_BOT_TOKEN_FILE"):
                rich_home_from(env, self.seat)
        loose = self.file("loose.key", f"{SOCK_TOKEN}\n".encode(), 0o644)
        for path in (loose, self.tmp / "absent.key"):
            with self.subTest(path=path.name), self.assertRaises(WireConfigError) as failure:
                rich_home_from({**sock, "QD_BOT_TOKEN_FILE": str(path)}, self.seat)
            self.assertNotIn(SOCK_TOKEN, str(failure.exception))


class CliCase(WireCase):
    def setUp(self) -> None:
        super().setUp()
        self.env = {
            "HOME": str(self.tmp),
            "PATH": os.environ.get("PATH", ""),
            "QD_SEAT": SEAT,
            "QD_SEAT_DIR": str(self.seat.path),
        }

    def qd(self, *argv: str, stdin: str = "") -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, self.env, clear=True),
            mock.patch.object(sys, "stdin", io.StringIO(stdin)),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = cli.main(list(argv))
        shown = out.getvalue() + err.getvalue()
        self.assertEqual([secret for secret in (BOT_TOKEN, MAIL_KEY, SOCK_TOKEN) if secret in shown], [])
        return code, out.getvalue(), err.getvalue()

    def ok(self, *argv: str, stdin: str = "") -> Json:
        code, out, err = self.qd(*argv, stdin=stdin)
        self.assertEqual(code, 0, err)
        return dict(json.loads(out))

    def refused(self, *argv: str, stdin: str = "") -> str:
        code, out, err = self.qd(*argv, stdin=stdin)
        self.assertEqual((code, out, err.count("\n")), (2, "", 1), err)
        self.assertTrue(err.startswith("qd: "), err)
        return err

    def run_qd(self, *argv: str) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, "-B", str(QD), *argv]
        return subprocess.run(command, capture_output=True, text=True, env=self.env, check=False, timeout=30)

    def dir_home(self) -> pathlib.Path:
        root = self.tmp / "home-dir"
        for name in ("to-seat", "from-seat"):
            (root / name).mkdir(parents=True, exist_ok=True)
        return root


class CliLocalTest(CliCase):
    def setUp(self) -> None:
        super().setUp()
        self.desk = FakeDesk()
        self.sock = self.tmp / "local" / "seat.sock"
        self.env["QD_HOME_SOCK"] = str(self.sock)
        self.env["QD_BOT_TOKEN_FILE"] = str(self.file("sock.key", f"{SOCK_TOKEN}\n".encode()))

    def serve(self) -> None:
        server = LineSocketServer(self.sock, self.desk)
        self.addCleanup(server.close)

    def test_the_socket_without_the_seats_token_file_exits_2_and_asks_nothing(self) -> None:
        self.serve()
        del self.env["QD_BOT_TOKEN_FILE"]
        for argv in (("inbox", "--tier", "B"), ("seat", "sync"), ("reply", "On it.", "--client-id", "c1")):
            with self.subTest(argv=argv):
                self.assertIn("QD_HOME_SOCK needs QD_BOT_TOKEN_FILE", self.refused(*argv))
        self.assertEqual((self.desk.requests, self.queued_ids(), self.outbox_ids()), ([], [], []))

    def test_a_pull_seat_lists_reads_answers_and_asks_through_the_local_socket(self) -> None:
        self.serve()
        self.desk.captain_says("m1", "Check the door file.", forwarded=True)
        self.desk.captain_says("m2", "And the window.")
        listed = self.ok("inbox", "--tier", "B")
        self.assertEqual(
            (listed["delivered"], listed["pull"], listed["outbox"]),
            (["m1", "m2"], True, {"pending": 0, "reachable": True, "refused": [], "sent": []}),
        )
        self.assertEqual(
            [(item["msg_id"], item["text"], item["read"], item["reply_queued"]) for item in listed["items"]],
            [("m1", "Check the door file.", False, False), ("m2", "And the window.", False, False)],
        )
        self.assertEqual([item.get("forwardedFrom") for item in listed["items"]], [ORIGIN, None])
        self.assertEqual(self.ok("read", "m1"), {"flushed": True, "missing": [], "read": ["m1"]})
        self.assertEqual(self.desk.marks, [("m1", "delivered"), ("m2", "delivered"), ("m1", "read")])
        picture = self.file("shot.png", PNG)
        argv = ("reply", "Done.", "It", "matches.", "--to", "m1", "--quote", "m1", "--quote-text", "door file")
        answered = self.qd(*argv, "--attach", str(picture), "--client-id", "c1")
        self.assertEqual(answered, (0, '{"answers":["m1"],"client_id":"c1","flushed":true}\n', ""))
        sent = self.desk.chats["c1"]
        self.assertEqual(
            (sent["body"], sent["answers"], sent["quote"], sent["attachments"]),
            (
                "Done. It matches.",
                ["m1"],
                {"id": "m1", "text": "door file"},
                [{"name": "shot.png", "sha256": STORED_PNG}],
            ),
        )
        self.assertEqual(self.ok("owed"), {"owed": ["m2"]})
        self.assertEqual(self.ok(*card_argv()), {"card_id": "bot-a-7", "flushed": True})
        card = self.desk.cards["bot-a-7"]
        self.assertEqual(
            (card["title"], card["options"]),
            (CARD_TITLE, [{"key": "A", "label": "Ship it now"}, {"key": "B", "label": "Wait for the review"}]),
        )
        self.assertEqual((self.queued_ids(), self.refused_ids(), self.outbox_ids()), ([], [], []))

    def queue_while_the_home_is_away(self) -> None:
        self.offered("m1")
        self.seat.publish_outbox(receipt_envelope("read", "m1", SEAT, self.seat.read_gen(), EPOCH))
        code, out, _ = self.qd("reply", "On it.", "--to", "m1", "--client-id", "c1")
        self.assertEqual((code, json.loads(out)["flushed"]), (0, False))
        code, out, _ = self.qd("seat", "flush")
        self.assertEqual((code, json.loads(out)), (1, {"pending": 1, "reachable": False, "refused": [], "sent": []}))
        self.assertEqual((self.queued_ids(), self.ok("owed")), (["reply-c1"], {"owed": ["m1"]}))
        self.serve()
        self.desk.captain_says("m1", "Can you check the door file?")

    def test_seat_flush_sends_what_waits_in_the_queue_once_the_home_answers_and_leaves_the_outbox(self) -> None:
        self.queue_while_the_home_is_away()
        flushed = self.ok("seat", "flush")
        self.assertEqual(flushed, {"pending": 0, "reachable": True, "refused": [], "sent": ["reply-c1"]})
        self.assertEqual((sorted(self.desk.chats), self.desk.marks), (["c1"], []))
        self.assertEqual((self.queued_ids(), self.outbox_ids()), ([], ["receipt-read-m1"]))
        self.assertEqual((self.journaled(ANSWER), self.ok("owed")), ([["m1", "c1"]], {"owed": []}))

    def test_seat_flush_sets_a_refused_reply_aside_and_its_message_stays_owed(self) -> None:
        self.queue_while_the_home_is_away()
        self.desk.client_errors["c1"] = "bad_request"
        flushed = self.ok("seat", "flush")
        self.assertEqual(flushed, {"pending": 0, "reachable": True, "refused": ["reply-c1"], "sent": []})
        self.assertEqual((self.desk.chats, self.desk.marks, self.journaled(ANSWER)), ({}, [], []))
        self.assertEqual(
            (self.queued_ids(), self.refused_ids(), self.outbox_ids()), ([], ["reply-c1"], ["receipt-read-m1"])
        )
        self.assertEqual(self.ok("owed"), {"owed": ["m1"]})

    def test_seat_flush_keeps_a_deferred_reply_queued_and_exits_1(self) -> None:
        self.queue_while_the_home_is_away()
        self.desk.client_errors["c1"] = "not_addressed"
        code, out, _ = self.qd("seat", "flush")
        self.assertEqual((code, json.loads(out)), (1, {"pending": 1, "reachable": True, "refused": [], "sent": []}))
        self.assertEqual((self.queued_ids(), self.refused_ids(), self.ok("owed")), (["reply-c1"], [], {"owed": ["m1"]}))

    def test_the_wake_tier_decides_whether_inbox_pulls(self) -> None:
        self.serve()
        self.desk.captain_says("m1", "Check the door file.")
        self.notice("n1")
        pushed = self.ok("inbox")
        self.assertEqual((pushed["pull"], pushed["delivered"], self.desk.requests), (False, [], []))
        self.assertEqual([item["msg_id"] for item in pushed["items"]], ["n1"])
        self.env["QD_PUSH_TIER"] = "C"
        pulled = self.ok("inbox")
        self.assertEqual((pulled["pull"], pulled["delivered"]), (True, ["m1"]))
        self.assertEqual([item["msg_id"] for item in pulled["items"]], ["n1", "m1"])
        self.assertEqual(self.ok("inbox", "--tier", "A")["pull"], False)
        self.assertIn("A, B, C", self.refused("inbox", "--tier", "Z"))
        self.env["QD_PUSH_TIER"] = "b"
        self.refused("inbox")

    def test_a_reply_queued_while_the_store_is_down_and_refused_later_leaves_the_message_owed(self) -> None:
        self.chat("m1")
        self.chat("m2")
        queued = self.qd("reply", "hi", "--to", "m1", "--client-id", "c1")
        self.assertEqual(queued, (0, '{"answers":["m1"],"client_id":"c1","flushed":false}\n', ""))
        waiting = self.ok("inbox")
        self.assertEqual(waiting["outbox"], {"pending": 1, "reachable": False, "refused": [], "sent": []})
        self.assertEqual(
            [(item["msg_id"], item["reply_queued"]) for item in waiting["items"]], [("m1", True), ("m2", False)]
        )
        self.assertEqual((self.journaled(ANSWER), self.journaled(REPLY)), ([], []))
        self.assertEqual(self.ok("owed"), {"owed": ["m1", "m2"]})
        self.serve()
        self.desk.captain_says("m1", "Can you check the door file?")
        self.desk.client_errors = {"c1": "bad_request"}
        self.assertEqual(
            self.ok("inbox")["outbox"], {"pending": 0, "reachable": True, "refused": ["reply-c1"], "sent": []}
        )
        self.assertEqual(self.ok("owed"), {"owed": ["m1", "m2"]})
        self.assertEqual(self.ok("read", "m1"), {"flushed": True, "missing": [], "read": ["m1"]})
        self.assertEqual((self.journaled(ANSWER), self.queued_ids(), self.refused_ids()), ([], [], ["reply-c1"]))
        self.desk.client_errors = {}
        again = self.qd("reply", "answer two", "--to", "m2", "--client-id", "c1")
        self.assertEqual(again, (0, '{"answers":["m2"],"client_id":"c1","flushed":true}\n', ""))
        self.assertEqual((self.journaled(ANSWER), self.ok("owed")), ([["m2", "c1"]], {"owed": ["m1"]}))
        self.assertEqual(self.desk.chats["c1"]["body"], "answer two")

    def test_only_a_permanent_refusal_exits_2_and_every_short_lived_error_keeps_the_reply(self) -> None:
        self.serve()
        self.chat("m1")
        for code in REFUSED_CODES:
            with self.subTest(code=code):
                self.desk.errors = {"reply": code}
                refusal = self.refused("reply", "On it.", "--to", "m1", "--client-id", f"c-{code.replace('_', '-')}")
                self.assertIn(f"refused this reply (the local home store refused it: {code})", refusal)
        self.assertEqual(self.refused_ids(), sorted(f"reply-c-{code.replace('_', '-')}" for code in REFUSED_CODES))
        kept = []
        for number, code in enumerate((*DEFERRED_CODES, *DOWN_CODES)):
            with self.subTest(code=code):
                self.desk.errors = {"reply": code}
                kept.append(f"reply-k{number}")
                answered = self.qd("reply", "On it.", "--to", "m1", "--client-id", f"k{number}")
                self.assertEqual(answered, (0, f'{{"answers":["m1"],"client_id":"k{number}","flushed":false}}\n', ""))
        self.assertEqual((self.queued_ids(), self.journaled(ANSWER), self.desk.chats), (sorted(kept), [], {}))
        self.assertEqual(self.ok("owed"), {"owed": ["m1"]})
        self.desk.errors = {}
        self.assertEqual(self.ok("inbox")["outbox"], {"pending": 0, "reachable": True, "refused": [], "sent": kept})
        self.assertEqual(sorted(self.desk.chats), [f"k{number}" for number in range(len(kept))])
        self.assertEqual((self.ok("owed"), len(self.journaled(ANSWER))), ({"owed": []}, len(kept)))

    def test_a_refused_card_or_ack_exits_2_with_one_line(self) -> None:
        self.serve()
        self.notice("n1")
        self.desk.errors = {"card": "bad_request"}
        self.assertIn("refused this card", self.refused(*card_argv()))
        self.assertIn("refused this acknowledgement", self.refused("ack", "qd.mail-1@example.test"))
        self.assertIn("seat message", self.refused("ack", "n1"))
        self.assertIn("one token", self.refused("ack", "two words"))
        self.assertEqual(len(self.refused_ids()), 2)
        self.assertEqual((self.queued_ids(), self.desk.cards), ([], {}))

    def test_every_reply_refusal_exits_2_with_one_line_and_sends_nothing(self) -> None:
        self.serve()
        self.chat("m1", "Check the door file.")
        self.notice("n1")
        nine = [flag for number in range(9) for flag in ("--attach", str(self.file(f"shot-{number}.png", PNG)))]
        refusals = (
            ("reply", "On it.", "--to", "n1"),
            ("reply", "On it.", "--to", "m9"),
            ("reply", ""),
            ("reply", "On it.", "--quote", "m9"),
            ("reply", "On it.", "--quote", "n1"),
            ("reply", "On it.", "--quote", "m1", "--quote-text", "words that are not in it"),
            ("reply", "On it.", "--attach", str(self.tmp / "absent.png")),
            ("reply", "On it.", "--attach", str(self.file("empty.png", b""))),
            ("reply", "On it.", "--attach", str(self.file("fake.png", b"not a picture"))),
            ("reply", "On it.", "--attach", str(self.tmp)),
            ("reply", "On it.", *nine),
        )
        for argv in refusals:
            with self.subTest(argv=argv[:6]):
                self.refused(*argv, "--client-id", "c1")
        self.assertEqual((self.desk.requests, self.queued_ids(), self.journaled(REPLY)), ([], [], []))
        self.assertEqual(os.listdir(self.seat.queue), [])

    def test_hidden_marks_in_an_attachment_name_are_refused_before_anything_is_sent(self) -> None:
        self.serve()
        self.chat("m1")
        for mark in HIDDEN_MARKS:
            with self.subTest(mark=ascii(mark)):
                picture = self.file(f"shot{mark}.png", PNG)
                refusal = self.refused("reply", "See it.", "--to", "m1", "--attach", str(picture))
                self.assertIn("plain file name", refusal)
        self.assertEqual((self.desk.requests, self.queued_ids(), self.journaled(REPLY)), ([], [], []))
        plain = self.file("caf\u00e9 shot.png", PNG)
        self.assertTrue(
            self.ok("reply", "See it.", "--to", "m1", "--attach", str(plain), "--client-id", "c1")["flushed"]
        )
        self.assertEqual(self.desk.chats["c1"]["attachments"], [{"name": "caf\u00e9 shot.png", "sha256": STORED_PNG}])

    def test_control_and_direction_marks_never_reach_the_captain_in_a_card(self) -> None:
        self.serve()
        for mark in CARD_MARKS:
            with self.subTest(mark=ascii(mark)):
                self.refused(*card_argv(title=f"Ship the door{mark}fix today?"))
                self.qd(*card_argv(options=(f"Ship{mark}it now", "Wait for the review")))
        self.assertEqual(self.refused_ids(), [])
        sent = json.dumps(self.desk.requests, ensure_ascii=False)
        self.assertEqual([ascii(mark) for mark in CARD_MARKS if mark in sent], [])
        for mark in CARD_MARKS[2:]:
            with self.subTest(option_mark=ascii(mark)):
                self.refused(*card_argv(options=("Ship it now", f"Wait{mark}for the review")))

    def test_a_mermaid_click_is_caught_in_a_blockquote_and_in_capitals(self) -> None:
        self.serve()
        self.chat("m1")
        for body in (QUOTED_CLICK, LOUD_CLICK, LOUD_CLICK.replace("CLICK", "Click")):
            with self.subTest(body=body):
                self.assertIn("click handler", self.refused("reply", body, "--to", "m1", "--mermaid"))
        self.assertIn("no mermaid block", self.refused("reply", "No picture here.", "--to", "m1", "--mermaid"))
        self.assertEqual((self.desk.requests, self.queued_ids()), ([], []))
        self.assertTrue(self.ok("reply", QUOTED_DIAGRAM, "--to", "m1", "--mermaid", "--client-id", "c1")["flushed"])
        self.assertEqual(self.desk.chats["c1"]["body"], QUOTED_DIAGRAM)

    def test_an_ambiguous_reply_warns_and_require_target_refuses(self) -> None:
        self.serve()
        self.offered("m1", "m2")
        code, out, warning = self.qd("reply", "On", "it.", "--client-id", "c1")
        self.assertEqual((code, out), (0, '{"answers":[],"client_id":"c1","flushed":true}\n'))
        self.assertIn("name the ones this reply answers with --to", warning)
        self.assertIn("2 unanswered Captain messages", self.refused("reply", "On", "it.", "--require-target"))
        self.assertEqual((self.ok("owed"), sorted(self.desk.chats)), ({"owed": ["m1", "m2"]}, ["c1"]))

    def test_reply_reads_its_words_from_standard_input_or_a_file(self) -> None:
        self.serve()
        self.ok("reply", "-", "--client-id", "c1", stdin="From a pipe.\n")
        self.ok("reply", "--body-file", str(self.file("words.md", b"From a file.\n")), "--client-id", "c2")
        self.assertEqual([self.desk.chats[key]["body"] for key in ("c1", "c2")], ["From a pipe.", "From a file."])

    def test_a_body_file_that_cannot_be_read_is_refused_in_one_plain_line(self) -> None:
        self.serve()
        folder = self.tmp / "folder"
        folder.mkdir()
        for path in (self.tmp / "absent.md", folder):
            for argv in (["reply"], card_argv()):
                with self.subTest(path=path.name, command=argv[0]):
                    refusal = self.refused(*argv, "--body-file", str(path))
                    self.assertIn("--body-file cannot be read", refusal)
                    self.assertNotIn("Traceback", refusal)
        self.assertEqual((self.desk.requests, self.queued_ids(), self.outbox_ids()), ([], [], []))

    def test_text_that_is_not_utf_8_is_refused_in_one_plain_line(self) -> None:
        self.serve()
        words = self.file("words.md", b"caf\xe9 \xff\xfe")
        for argv in (
            ("reply", "--body-file", str(words)),
            ("reply", "bad \udcff words"),
            tuple(card_argv(title="Ship \udcff today?")),
        ):
            with self.subTest(argv=ascii(argv)):
                self.assertNotIn("Traceback", self.refused(*argv))
        self.assertEqual((self.desk.requests, self.queued_ids(), self.outbox_ids()), ([], [], []))

    def test_the_directory_bridge_wins_when_it_is_named_beside_the_socket(self) -> None:
        self.serve()
        self.chat("m1")
        root = self.dir_home()
        sent = self.qd("reply", "On it.", "--to", "m1", "--client-id", "c1", "--home-dir", str(root))
        self.assertEqual(sent, (0, '{"answers":["m1"],"client_id":"c1","flushed":true}\n', ""))
        self.env["QD_HOME_DIR"] = str(root)
        self.assertIn("QD_HOME_SOCK", self.refused("ack", "qd.mail-1@example.test"))
        self.assertEqual(
            ([item["id"] for item in self.kept(root / "from-seat")], self.desk.requests), (["reply-c1"], [])
        )

    def test_the_installed_command_speaks_to_the_local_socket(self) -> None:
        self.serve()
        self.chat("m1")
        sent = self.run_qd("reply", "On it.", "--to", "m1", "--client-id", "c1")
        self.assertEqual(
            (sent.returncode, sent.stdout, sent.stderr), (0, '{"answers":["m1"],"client_id":"c1","flushed":true}\n', "")
        )
        self.desk.errors = {"reply": "bad_request"}
        refused = self.run_qd("reply", "Again.", "--to", "m1", "--client-id", "c2")
        self.assertEqual((refused.returncode, refused.stdout, refused.stderr.count("\n")), (2, "", 1))
        self.assertTrue(refused.stderr.startswith("qd: the home store refused this reply"), refused.stderr)
        self.assertEqual((sorted(self.desk.chats), self.journaled(ANSWER)), (["c1"], [["m1", "c1"]]))


class CliHostedTest(CliCase):
    def setUp(self) -> None:
        super().setUp()
        self.hosted = FakeHosted()
        self.addCleanup(self.hosted.close)
        self.jmap = self.hosted.jmap
        self.env.update(
            {
                "QD_HOME_URL": self.hosted.http.url,
                "QD_BOT_TOKEN_FILE": str(self.file("bot.key", f"{BOT_TOKEN}\n".encode())),
                "QD_JMAP_SESSION_URL": self.hosted.session_url,
                "QD_JMAP_KEY_FILE": str(self.file("mail.key", f"{MAIL_KEY}\n".encode())),
                "QD_CAPTAIN": "captain",
            }
        )

    def bot_targets(self) -> list[str]:
        return [target for target in self.hosted.http.targets("POST") if not target.startswith("/jmap")]

    def test_a_hosted_seat_reads_answers_asks_and_acknowledges(self) -> None:
        self.chat("m1", "Check the door file.")
        self.assertEqual(self.ok("read", "m1"), {"flushed": True, "missing": [], "read": ["m1"]})
        self.assertEqual(
            [(receipt["id"], receipt["seat_id"]) for receipt in self.hosted.receipts], [("receipt-read-m1", SEAT)]
        )
        picture = self.file("shot.png", PNG)
        argv = ("reply", "Done.", "It", "matches.", "--to", "m1", "--quote", "m1", "--quote-text", "door file")
        answered = self.qd(*argv, "--attach", str(picture), "--client-id", "c1")
        self.assertEqual(answered, (0, '{"answers":["m1"],"client_id":"c1","flushed":true}\n', ""))
        self.assertEqual(self.hosted.uploads, [PNG])
        self.assertEqual(
            (self.jmap.subjects(), self.jmap.delivered[0]["to"]), (["CHAT: bot-a"], [{"email": f"captain@{DOMAIN}"}])
        )
        self.assertEqual(
            self.jmap.words(),
            {
                "answers": ["m1"],
                "attachments": [
                    {"mime": "image/png", "name": "shot.png", "sha256": STORED_PNG, "size": len(cleaned(PNG))}
                ],
                "bot": "bot-a",
                "clientId": "c1",
                "qd": "chat/1",
                "quote": {"id": "m1", "text": "door file"},
                "text": "Done. It matches.",
            },
        )
        self.assertEqual(self.ok(*card_argv()), {"card_id": "bot-a-7", "flushed": True})
        self.assertEqual(self.jmap.subjects(), ["CHAT: bot-a", f"CARD: {CARD_TITLE}"])
        self.assertEqual(self.jmap.words(), {**card_item()["card"], "card": "bot-a-7", "qd": "card/1"})
        self.jmap.add("in-1", "inbox", "qd.mail-1@example.test")
        acked = self.ok("ack", "qd.mail-1@example.test")
        self.assertEqual((list(acked), self.jmap.emails["in-1"]["keywords"]), (["ack_id"], {"qd-handled": True}))
        self.assertEqual(self.bot_targets(), ["/bot/chat/receipt", "/bot/media/plan", "/bot/media"])
        self.assertEqual(self.hosted.plans, [{"mime": "image/png", "sha256": sha256_hex(PNG), "size": len(PNG)}])
        self.assertEqual((self.queued_ids(), self.refused_ids(), self.outbox_ids()), ([], [], []))
        self.assertEqual((self.journaled(ANSWER), self.ok("owed")), ([["m1", "c1"]], {"owed": []}))

    def test_a_hosted_pull_seat_hears_the_captain_with_nothing_put_in_the_spool_by_hand(self) -> None:
        heard = self.jmap.deliver("in-1", captain_mail("r1", "Check the door file."))
        self.jmap.deliver("odd-1", {**captain_mail("s1", "Not from the captain."), "from": [{"email": "x@x.test"}]})
        self.jmap.deliver("odd-2", captain_mail("s2", "A quote that is not a quote.", quote="the door"))
        self.jmap.deliver("odd-3", {**captain_mail("s3", "An id that is no token."), "messageId": ["not a token"]})
        self.jmap.add("in-9", "inbox", "qd.mail-1@example.test")
        pushed = self.ok("inbox")
        self.assertEqual((pushed["pull"], pushed["items"], self.kept(self.seat.spool)), (False, [], []))
        listed = self.ok("inbox", "--tier", "B")
        self.assertEqual(
            (listed["delivered"], listed["pull"], listed["outbox"]),
            ([heard], True, {"pending": 0, "reachable": True, "refused": [], "sent": []}),
        )
        self.assertEqual(
            [(item["msg_id"], item["sender"], item["text"], item["at_unix"]) for item in listed["items"]],
            [(heard, "captain", "Check the door file.", RECEIVED_UNIX)],
        )
        again = self.ok("inbox", "--tier", "C")
        self.assertEqual([item["msg_id"] for item in again["items"]], [heard])
        self.assertEqual([item["id"] for item in self.kept(self.seat.spool)], [heard])
        delivered = {(receipt["msg_id"], receipt["state"]) for receipt in self.hosted.receipts}
        self.assertEqual(delivered, {(heard, "delivered")})
        self.assertEqual(self.ok("read", heard), {"flushed": True, "missing": [], "read": [heard]})
        answered = self.ok("reply", "On it.", "--to", heard, "--client-id", "c1")
        self.assertEqual((answered["answers"], answered["flushed"]), ([heard], True))
        self.assertEqual(self.jmap.words()["answers"], [heard])
        for tier in ("B", "C"):
            after = self.ok("inbox", "--tier", tier)
            self.assertEqual((after["items"], after["delivered"], self.kept(self.seat.spool)), ([], [], []))
        self.assertEqual((self.ok("owed"), self.journaled(ANSWER)), ({"owed": []}, [[heard, "c1"]]))
        self.assertEqual(
            [(receipt["msg_id"], receipt["state"]) for receipt in self.hosted.receipts],
            [(heard, "delivered"), (heard, "delivered"), (heard, "read")],
        )

    def test_an_armed_hosted_seat_wakes_on_the_captains_mail_and_reports_it_delivered(self) -> None:
        heard = self.jmap.deliver("in-1", captain_mail("r1", "Check the door file."))
        self.env["QD_OWNER_PID"] = str(os.getpid())
        armed = self.run_qd("seat", "arm", "--poll-s", "0.05")
        self.assertEqual((armed.returncode, armed.stdout, armed.stderr), (0, "qd: 1 new (1 urgent)\n", ""))
        self.assertEqual([item["id"] for item in self.kept(self.seat.spool)], [heard])
        self.assertEqual(
            [(receipt["msg_id"], receipt["state"]) for receipt in self.hosted.receipts], [(heard, "delivered")]
        )

    def test_a_mail_server_that_is_down_leaves_a_pull_seat_listing_what_it_already_holds(self) -> None:
        self.chat("m1", "Check the door file.")
        self.jmap.status = 503
        listed = self.ok("inbox", "--tier", "B")
        self.assertEqual(([item["msg_id"] for item in listed["items"]], listed["delivered"]), (["m1"], ["m1"]))

    def test_an_unknown_captain_account_keeps_the_reply_until_it_is_set_right(self) -> None:
        self.chat("m1")
        self.env["QD_CAPTAIN"] = "nobody"
        kept = self.qd("reply", "On it.", "--to", "m1", "--client-id", "c1")
        self.assertEqual(kept, (0, '{"answers":["m1"],"client_id":"c1","flushed":false}\n', ""))
        self.assertEqual((self.jmap.delivered, self.jmap.held_in("sent")), ([], []))
        self.assertEqual(
            (self.queued_ids(), self.journaled(ANSWER), self.ok("owed")), (["reply-c1"], [], {"owed": ["m1"]})
        )
        self.env["QD_CAPTAIN"] = "captain"
        sent = self.qd("reply", "On it.", "--to", "m1", "--client-id", "c1")
        self.assertEqual(sent, (0, '{"answers":["m1"],"client_id":"c1","flushed":true}\n', ""))
        self.assertEqual([mail["to"] for mail in self.jmap.delivered], [[{"email": f"captain@{DOMAIN}"}]])
        self.assertEqual(
            (self.queued_ids(), self.journaled(ANSWER), self.ok("owed")), ([], [["m1", "c1"]], {"owed": []})
        )

    def test_a_refused_copy_left_in_sent_never_settles_the_reply(self) -> None:
        self.chat("m1")
        self.env["QD_CAPTAIN"] = "nobody"
        self.jmap.take_back_faults = ["HTTP 503"]
        argv = ("reply", "On it.", "--to", "m1", "--client-id", "c1")
        self.assertFalse(self.ok(*argv)["flushed"])
        self.assertEqual(self.jmap.held_in("sent"), ["made-1"])
        self.assertFalse(self.ok(*argv)["flushed"])
        self.assertEqual((self.jmap.delivered, self.jmap.held_in("sent")), ([], []))
        self.assertEqual(
            (self.queued_ids(), self.journaled(ANSWER), self.ok("owed")), (["reply-c1"], [], {"owed": ["m1"]})
        )
        self.env["QD_CAPTAIN"] = "captain"
        self.assertEqual(self.ok("inbox")["outbox"]["sent"], ["reply-c1"])
        self.assertEqual([mail["to"] for mail in self.jmap.delivered], [[{"email": f"captain@{DOMAIN}"}]])
        self.assertEqual(
            (self.queued_ids(), self.journaled(ANSWER), self.ok("owed")), ([], [["m1", "c1"]], {"owed": []})
        )

    def test_a_hosted_card_names_the_lane_the_captains_card_list_files_it_under(self) -> None:
        self.assertTrue(self.ok(*card_argv())["flushed"])
        self.assertEqual(self.jmap.words()["lane"], SEAT)
        self.assertTrue(self.ok(*card_argv(number="8"), "--lane", "Launch")["flushed"])
        words = self.jmap.words()
        self.assertEqual(
            [words[field] for field in ("id", "project", "lane", "title")],
            ["bot-a-8", "Workstation", "Launch", CARD_TITLE],
        )

    def test_a_missing_or_malformed_captain_is_refused_before_anything_is_kept_or_sent(self) -> None:
        self.chat("m1")
        for captain in ("", *MALFORMED_CAPTAINS):
            with self.subTest(captain=captain):
                self.env["QD_CAPTAIN"] = captain
                self.assertIn("QD_CAPTAIN", self.refused("reply", "On it.", "--to", "m1", "--client-id", "c1"))
        del self.env["QD_CAPTAIN"]
        self.assertIn("QD_CAPTAIN", self.refused("reply", "On it.", "--to", "m1", "--client-id", "c1"))
        self.assertIn("QD_CAPTAIN", self.refused("read", "m1"))
        self.assertEqual((self.hosted.http.requests, self.queued_ids(), self.journaled(REPLY)), ([], [], []))

    def test_an_exposed_key_file_is_refused_without_showing_the_key(self) -> None:
        self.chat("m1")
        for name in ("QD_BOT_TOKEN_FILE", "QD_JMAP_KEY_FILE"):
            with self.subTest(name=name):
                pathlib.Path(self.env[name]).chmod(0o644)
                self.assertIn("private file", self.refused("reply", "On it.", "--to", "m1"))
                pathlib.Path(self.env[name]).chmod(0o600)
        self.assertEqual((self.hosted.http.requests, self.queued_ids()), ([], []))

    def test_receipt_statuses_set_aside_only_what_the_home_store_can_never_take(self) -> None:
        kept = []
        for status in (*REFUSED_STATUSES, *DEFERRED_STATUSES, *DOWN_STATUSES[:4]):
            with self.subTest(status=status):
                self.chat(f"m{status}")
                self.hosted.statuses = {"/bot/chat/receipt": status}
                answer = self.ok("read", f"m{status}")
                self.assertEqual(answer["read"], [f"m{status}"])
                if status not in REFUSED_STATUSES:
                    self.assertFalse(answer["flushed"])
                    kept.append(f"receipt-read-m{status}")
        self.assertEqual(self.refused_ids(), [f"receipt-read-m{status}" for status in REFUSED_STATUSES])
        self.assertEqual((self.outbox_ids(), self.hosted.receipts), (sorted(kept), []))
        self.hosted.statuses = {}
        self.assertEqual(self.ok("inbox")["outbox"], {"pending": 0, "reachable": True, "refused": [], "sent": []})
        self.assertEqual(sorted(receipt["id"] for receipt in self.hosted.receipts), sorted(kept))

    def test_media_and_mail_statuses_keep_the_reply_unless_the_refusal_is_permanent(self) -> None:
        self.chat("m1")
        picture = self.file("shot.png", PNG)
        for status in REFUSED_STATUSES:
            with self.subTest(status=status):
                self.hosted.statuses = {"/bot/media": status}
                argv = ("reply", "See it.", "--to", "m1", "--attach", str(picture), "--client-id", f"c{status}")
                self.assertIn(f"HTTP {status}", self.refused(*argv))
        kept = []
        for status in (*DEFERRED_STATUSES, *DOWN_STATUSES[:4]):
            with self.subTest(status=status):
                self.hosted.statuses = {"/bot/media": status}
                kept.append(f"reply-c{status}")
                argv = ("reply", "See it.", "--to", "m1", "--attach", str(picture), "--client-id", f"c{status}")
                self.assertEqual(self.ok(*argv), {"answers": ["m1"], "client_id": f"c{status}", "flushed": False})
        self.hosted.statuses = {}
        self.jmap.status = 503
        kept.append("reply-mail")
        self.assertFalse(self.ok("reply", "On it.", "--to", "m1", "--client-id", "mail")["flushed"])
        self.assertEqual((self.queued_ids(), self.jmap.delivered, self.journaled(ANSWER)), (sorted(kept), [], []))
        self.assertEqual(self.refused_ids(), [f"reply-c{status}" for status in REFUSED_STATUSES])
        self.jmap.status = 200
        self.assertEqual(self.ok("inbox")["outbox"], {"pending": 0, "reachable": True, "refused": [], "sent": kept})
        self.assertEqual(len(self.jmap.delivered), len(kept))
        self.assertEqual((self.ok("owed"), len(self.journaled(ANSWER))), ({"owed": []}, len(kept)))

    def test_a_client_id_the_hosted_store_would_drop_is_refused(self) -> None:
        self.chat("m1")
        for client_id in UNSAFE_CLIENT_IDS:
            with self.subTest(client_id=client_id):
                self.assertIn("client id", self.refused("reply", "On it.", "--to", "m1", "--client-id", client_id))
                self.assertIn("client id", self.refused(*card_argv(), "--client-id", client_id))
        self.assertEqual((self.hosted.http.requests, self.queued_ids(), self.journaled(REPLY)), ([], [], []))
        longest = "c" * 80
        self.assertTrue(self.ok("reply", "On it.", "--to", "m1", "--client-id", longest)["flushed"])
        self.assertEqual(self.jmap.words()["clientId"], longest)

    def test_a_reply_written_before_the_hosted_settings_never_goes_out_under_an_id_the_store_drops(self) -> None:
        self.chat("m1")
        home_url = self.env.pop("QD_HOME_URL")
        self.assertIn("client id", self.refused("reply", "On it.", "--to", "m1", "--client-id", "c.1"))
        self.env["QD_HOME_URL"] = home_url
        self.qd("inbox")
        mailed = [self.jmap.words(number)["clientId"] for number in range(len(self.jmap.delivered))]
        self.assertEqual([client_id for client_id in mailed if CLIENT_ID_RULE.fullmatch(client_id) is None], [])
        held = self.outbox_ids() + self.queued_ids() + self.refused_ids()
        self.assertTrue(held or self.ok("owed") == {"owed": ["m1"]})

    def test_repeating_a_sent_reply_or_card_mails_the_captain_once(self) -> None:
        self.chat("m1")
        argv = ("reply", "On it.", "--to", "m1", "--client-id", "c1")
        self.assertEqual(
            [self.qd(*argv)[:2] for _ in range(2)], [(0, '{"answers":["m1"],"client_id":"c1","flushed":true}\n')] * 2
        )
        self.assertIn("client_id_conflict", self.refused("reply", "Other words.", "--to", "m1", "--client-id", "c1"))
        self.assertEqual([self.ok(*card_argv()) for _ in range(2)], [{"card_id": "bot-a-7", "flushed": True}] * 2)
        self.assertEqual(self.jmap.subjects(), ["CHAT: bot-a", f"CARD: {CARD_TITLE}"])
        self.assertIn("refused this card", self.refused(*card_argv(options=("Ship it now", "Never ship it"))))
        self.assertEqual((self.jmap.subjects(), self.queued_ids()), (["CHAT: bot-a", f"CARD: {CARD_TITLE}"], []))

    def test_card_flags_become_the_card_the_captain_reads(self) -> None:
        context = "The fix is ready.\nThe review is open."
        argv = ["card", "--title", CARD_TITLE, "--project", "Workstation", "--about", CARD_ABOUT, "--context", context]
        argv += ["--option", "Ship it now", "--option", "Wait for the review", "--option", "Drop the fix"]
        argv += ["--pick", "B", "--pick-why", CARD_WHY, "--category", "strategy", "--category", "high-risk"]
        argv += ["--door", "one-way", "--number", "12", "The", "longer", "story."]
        self.assertEqual(self.ok(*argv), {"card_id": "bot-a-12", "flushed": True})
        self.assertEqual(
            self.jmap.words(),
            {
                "about": CARD_ABOUT,
                "card": "bot-a-12",
                "category": ["strategy", "high-risk"],
                "context": context,
                "door": "one-way",
                "id": "bot-a-12",
                "lane": "bot-a",
                "note": "The longer story.",
                "options": [
                    {"label": "A. Ship it now", "pick": False},
                    {"label": "B. Wait for the review", "pick": True},
                    {"label": "C. Drop the fix", "pick": False},
                ],
                "pick_why": CARD_WHY,
                "project": "Workstation",
                "qd": "card/1",
                "title": CARD_TITLE,
            },
        )
        unnumbered = [self.ok(*card_argv(number=""), "--client-id", "c9") for _ in range(2)]
        self.assertEqual((unnumbered[0], len(self.jmap.delivered)), (unnumbered[1], 2))
        self.assertRegex(unnumbered[0]["card_id"], r"\Abot-a-[1-9][0-9]{0,8}\Z")
        for extra in (
            ("--pick", "C"),
            ("--number", "0"),
            ("--number", "1000000000"),
            ("--category", "try-it"),
            ("--option", "Third", "--option", "Fourth", "--option", "Fifth"),
        ):
            with self.subTest(extra=extra):
                self.refused(*card_argv(), *extra)
        self.refused(*card_argv(options=("Only one",)))
        self.assertEqual((len(self.jmap.delivered), self.queued_ids(), self.refused_ids()), (2, [], []))

    def test_an_ack_for_mail_the_inbox_does_not_hold_exits_2(self) -> None:
        refusal = self.refused("ack", "qd.mail-9@example.test")
        self.assertIn("refused this acknowledgement", refusal)
        self.assertEqual((self.queued_ids(), len(self.refused_ids())), ([], 1))


class FlushTurnTest(CliCase):
    def setUp(self) -> None:
        super().setUp()
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        self.addCleanup(self.pool.shutdown)
        self.chat("m1", "Check the door file.")

    def local(self, park_sends: bool = False) -> tuple[FakeDesk, ParkedHome]:
        desk = FakeDesk()
        desk.captain_says("m1", "Check the door file.")
        server = LineSocketServer(self.tmp / "local" / "seat.sock", desk)
        self.addCleanup(server.close)
        return desk, self.parked(sock_home(server.path), park_sends)

    def parked(self, home: RichHome, park_sends: bool = False) -> ParkedHome:
        parked = ParkedHome(home, park_sends)
        self.addCleanup(parked.release.set)
        return parked

    def waiter_pass(self, home: ParkedHome) -> None:
        config, out = WaiterConfig(), io.StringIO()
        Waiter(self.seat, self.journal, home, system_table(), SystemClock(), config, out, {}).drain_outbox(0.0)

    def reply_parked_mid_upload(self, home: ParkedHome, *attachments: pathlib.Path) -> tuple[int, str, str]:
        argv = ["reply", "On it.", "--to", "m1", "--client-id", "c1"]
        for attachment in attachments:
            argv += ["--attach", str(attachment)]
        with mock.patch.object(cli, "home_of", return_value=home):
            replying = self.pool.submit(self.qd, *argv)
            self.assertTrue(home.parked.wait(PEER_PATIENCE_S))
            passing = self.pool.submit(self.waiter_pass, home)
            with self.assertRaises(concurrent.futures.TimeoutError):
                passing.result(timeout=TURN_WAIT_S)
            self.assertEqual(home.uploads, 1)
            home.release.set()
            passing.result(timeout=PEER_PATIENCE_S)
            return replying.result(timeout=PEER_PATIENCE_S)

    def test_a_waiter_pass_waits_out_a_hosted_reply_so_one_upload_one_sent_copy_and_one_mail_go_out(self) -> None:
        hosted = FakeHosted()
        self.addCleanup(hosted.close)
        mail = JmapMail(hosted.session_url, Secret(MAIL_KEY), "captain", RefusedCopies(self.seat.unsent))
        home = self.parked(HostedHome(BotRoutes(hosted.http.url, Secret(BOT_TOKEN)), mail))
        answered = self.reply_parked_mid_upload(home, self.file("shot.png", PNG))
        self.assertEqual(answered, (0, '{"answers":["m1"],"client_id":"c1","flushed":true}\n', ""))
        self.assertEqual((home.uploads, hosted.uploads), (1, [PNG]))
        self.assertEqual((hosted.jmap.subjects(), hosted.jmap.held_in("sent")), (["CHAT: bot-a"], ["made-1"]))
        self.assertEqual((self.queued_ids(), self.refused_ids(), self.journaled(ANSWER)), ([], [], [["m1", "c1"]]))

    def test_a_waiter_pass_waits_out_a_local_reply_so_its_attachments_are_never_pruned_under_it(self) -> None:
        desk, home = self.local()
        answered = self.reply_parked_mid_upload(home, self.file("one.png", PNG), self.file("two.png", PNG + b"\x00"))
        self.assertEqual(answered, (0, '{"answers":["m1"],"client_id":"c1","flushed":true}\n', ""))
        self.assertEqual([entry["name"] for entry in desk.chats["c1"]["attachments"]], ["one.png", "two.png"])
        self.assertEqual((home.uploads, len(desk.uploads)), (2, 2))
        self.assertEqual((self.queued_ids(), self.refused_ids(), owed(self.seat, self.journal)), ([], [], []))

    def test_a_reply_the_waiter_pass_refused_first_exits_2_and_its_message_stays_owed(self) -> None:
        desk, home = self.local(park_sends=True)
        self.seat.publish_outbox(receipt_envelope("read", "m1", SEAT, 0, EPOCH))
        argv = ("reply", "On it.", "--to", "m1", "--quote", "m0", "--quote-text", "the window", "--client-id", "c1")
        with mock.patch.object(cli, "home_of", return_value=home):
            passing = self.pool.submit(self.waiter_pass, home)
            self.assertTrue(home.parked.wait(PEER_PATIENCE_S))
            replying = self.pool.submit(self.qd, *argv)
            with self.assertRaises(concurrent.futures.TimeoutError):
                replying.result(timeout=TURN_WAIT_S)
            self.assertEqual(self.queued_ids(), ["reply-c1"])
            home.release.set()
            passing.result(timeout=PEER_PATIENCE_S)
            code, out, err = replying.result(timeout=PEER_PATIENCE_S)
        self.assertEqual((code, out, err.count("\n")), (2, "", 1), err)
        self.assertIn("refused this reply (on an earlier delivery pass)", err)
        self.assertEqual((desk.chats, desk.marks, self.journaled(ANSWER)), ({}, [("m1", "read")], []))
        self.assertEqual(
            (self.queued_ids(), self.refused_ids(), owed(self.seat, self.journal)), ([], ["reply-c1"], ["m1"])
        )

    def test_the_turn_lock_is_never_taken_for_a_queued_item_and_outlives_the_flush(self) -> None:
        desk, home = self.local()
        home.release.set()
        with mock.patch.object(cli, "home_of", return_value=home):
            self.assertEqual(self.qd("reply", "On it.", "--to", "m1", "--client-id", "c1")[0], 0)
            self.assertEqual(self.qd("reply", "Again.", "--to", "m1", "--client-id", "c2")[0], 0)
        self.assertEqual(sorted(desk.chats), ["c1", "c2"])
        self.assertEqual(os.listdir(self.seat.queue), [FLUSH_LOCK])
        self.assertEqual(stat.S_IMODE((self.seat.queue / FLUSH_LOCK).stat().st_mode), 0o600)

    def test_seat_flush_waits_out_a_delivery_pass_so_a_queued_reply_goes_out_once(self) -> None:
        desk, home = self.local(park_sends=True)
        request = ReplyRequest(body="On it.", to=("m1",), client_id="c1")
        absent = sock_home(self.tmp / "absent.sock")
        self.assertFalse(rich_reply(self.seat, self.journal, absent, request, EPOCH).flushed)
        with mock.patch.object(cli, "home_of", return_value=home):
            passing = self.pool.submit(self.waiter_pass, home)
            self.assertTrue(home.parked.wait(PEER_PATIENCE_S))
            flushing = self.pool.submit(self.qd, "seat", "flush")
            with self.assertRaises(concurrent.futures.TimeoutError):
                flushing.result(timeout=TURN_WAIT_S)
            home.release.set()
            passing.result(timeout=PEER_PATIENCE_S)
            code, out, _ = flushing.result(timeout=PEER_PATIENCE_S)
        self.assertEqual((code, json.loads(out)), (0, {"pending": 0, "reachable": True, "refused": [], "sent": []}))
        self.assertEqual((len(desk.of("reply")), sorted(desk.chats), self.queued_ids()), (1, ["c1"], []))


class CliPlainTest(CliCase):
    def sent_home(self, root: pathlib.Path) -> list[Json]:
        return self.kept(root / "from-seat")

    def test_rich_flags_and_rich_commands_exit_2_without_a_rich_home(self) -> None:
        self.offered("m1")
        picture = self.file("shot.png", PNG)
        root = self.dir_home()
        rich = (
            ("reply", "On it.", "--to", "m1", "--attach", str(picture)),
            ("reply", "On it.", "--to", "m1", "--quote", "m1"),
            ("reply", "On it.", "--require-target"),
            ("ack", "qd.mail-1@example.test"),
            ("seat", "flush"),
            tuple(card_argv()),
        )
        for home in ((), ("--home-dir", str(root))):
            for argv in rich:
                with self.subTest(argv=argv[:4], home=home[:1]):
                    refusal = self.refused(*argv, *home)
                    self.assertIn("QD_HOME_SOCK", refusal)
                    self.assertIn("QD_HOME_URL", refusal)
        self.assertEqual((self.outbox_ids(), self.queued_ids(), self.journaled(REPLY)), ([], [], []))
        self.assertEqual((self.sent_home(root), self.ok("owed")), ([], {"owed": ["m1"]}))

    def test_a_plain_reply_keeps_its_stage_1b_output_wire_shape_and_outbox(self) -> None:
        self.chat("m1")
        self.chat("m2")
        root = self.dir_home()
        sent = self.qd("reply", "On", "it.", "--to", "m1", "--client-id", "c1", "--home-dir", str(root))
        self.assertEqual(sent, (0, '{"answers":["m1"],"client_id":"c1","flushed":true}\n', ""))
        [reply] = self.sent_home(root)
        self.assertEqual(reply, reply_envelope("On it.", "c1", ["m1"], SEAT, self.seat.read_gen(), reply["at_unix"]))
        kept = self.qd("reply", "Later.", "--to", "m2", "--client-id", "c2")
        self.assertEqual(kept[:2], (0, '{"answers":["m2"],"client_id":"c2","flushed":false}\n'))
        self.assertEqual((self.outbox_ids(), self.queued_ids()), (["reply-c2"], []))
        self.assertEqual(self.journaled(ANSWER), [["m1", "c1"], ["m2", "c2"]])
        self.assertEqual(self.ok("owed"), {"owed": []})

    def test_inbox_over_the_directory_bridge_pulls_only_on_tiers_b_and_c(self) -> None:
        root = self.dir_home()
        waiting = canonical_json(chat_envelope("m1", "captain", "Check the door file.", EPOCH))
        (root / "to-seat" / "1-a.json").write_text(waiting, encoding="utf-8")
        self.notice("n1")
        pushed = self.ok("inbox", "--home-dir", str(root))
        self.assertEqual((pushed["pull"], pushed["delivered"]), (False, []))
        self.assertEqual([item["msg_id"] for item in pushed["items"]], ["n1"])
        pulled = self.ok("inbox", "--tier", "B", "--home-dir", str(root))
        self.assertEqual((pulled["pull"], pulled["delivered"]), (True, ["m1"]))
        self.assertEqual(
            pulled["items"][1],
            {
                "at_unix": EPOCH,
                "kind": "captain_chat",
                "msg_id": "m1",
                "read": False,
                "reply_queued": False,
                "sender": "captain",
                "text": "Check the door file.",
                "urgent": True,
            },
        )
        self.assertEqual([item["id"] for item in self.sent_home(root)], ["receipt-delivered-m1"])
        offline = self.ok("inbox", "--tier", "C")
        self.assertEqual((offline["pull"], offline["outbox"]["reachable"]), (True, False))

    def test_hooks_load_no_network_module_when_no_rich_home_is_configured(self) -> None:
        start = process_start_time(system_table(), os.getpid())
        assert start is not None
        probe = "\n".join(
            (
                "import io, json, sys",
                "from qd_cli.cli import main",
                "for event in sys.argv[1:]:",
                "    sys.stdin = io.StringIO('{}')",
                "    main(['seat', 'hook', event])",
                f"loaded = [name for name in {NETWORK_MODULES!r} if name in sys.modules]",
                "sys.stderr.write(json.dumps(loaded))",
            )
        )
        env = {**self.env, "PYTHONPATH": str(PACKAGE_ROOT), "QD_OWNER_PID": str(os.getpid()), "QD_OWNER_START": start}
        done = subprocess.run(
            [sys.executable, "-B", "-c", probe, *HOOK_EVENTS],
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=30,
        )
        self.assertEqual((done.returncode, done.stdout.count("\n")), (0, len(HOOK_EVENTS)), done.stderr)
        self.assertEqual(json.loads(done.stderr), [])


if __name__ == "__main__":
    unittest.main()
