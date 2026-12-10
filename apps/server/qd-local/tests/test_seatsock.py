import contextlib
import hashlib
import json
import os
import socket
import stat
import sys
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from peercred import peer_uid
from seatsock import PROTOCOL, SeatSocket, SeatSocketRefusedError

import support


class DeskTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = support.Home()
        self.addCleanup(self.home.close)
        self.home.register("bot-a")
        self.home.login()

    def test_register_is_an_upsert(self) -> None:
        request = {
            "op": "register",
            "seat_id": "bot-b",
            "name": "Bot B",
            "kind": "commander",
            "cli_kind": "agy",
            "push_tier": "C",
            "fleet_ledger_id": support.LEDGER_A,
        }
        wanted = {"ok": True, "seat_id": "bot-b", "protocol": PROTOCOL}
        self.assertEqual(self.home.seat(request), wanted)
        before = self.home.store.newest_seq()
        self.assertEqual(self.home.seat(request), wanted)
        self.assertEqual(self.home.store.newest_seq(), before)
        self.home.seat({**request, "name": "Bot Bee", "push_tier": "A"})
        seat = self.home.store.seat("bot-b")
        self.assertIsNotNone(seat)
        if seat is not None:
            self.assertEqual((seat.name, seat.push_tier), ("Bot Bee", "A"))
            self.assertEqual((seat.kind, seat.cli_kind), ("commander", "agy"))
            self.assertEqual(seat.fleet_ledger_id, support.LEDGER_A)
        self.assertEqual(len(self.home.store.seats()), 2)

    def test_a_bad_register_is_refused(self) -> None:
        good = {
            "op": "register",
            "seat_id": "bot-b",
            "name": "Bot B",
            "kind": "plain",
            "cli_kind": "omp",
            "push_tier": "A",
            "fleet_ledger_id": None,
        }
        changes: tuple[dict[str, Any], ...] = (
            {"seat_id": "../bot"},
            {"seat_id": ""},
            {"name": ""},
            {"name": "two\nlines"},
            {"kind": "machine"},
            {"push_tier": "D"},
            {"cli_kind": 5},
            {"fleet_ledger_id": "not-a-ledger"},
        )
        for change in changes:
            reply = self.home.seat({**good, **change})
            self.assertEqual(reply, {"ok": False, "error": "bad_request"}, change)
        self.assertIsNone(self.home.store.seat("bot-b"))

    def test_unknown_ops_and_lines_that_are_not_objects_are_refused(self) -> None:
        self.assertEqual(self.home.seat({"op": "shutdown"})["error"], "unknown_op")
        self.assertEqual(self.home.seat({})["error"], "unknown_op")
        for line in (b"not json\n", b"[1]\n", b"\n"):
            reply = self.home.seats.handle(line, support.forbidden_read)
            self.assertEqual(reply, {"ok": False, "error": "bad_request"})
        reply = self.home.seat({"op": "inbox", "seat_id": "bot-z"})
        self.assertEqual(reply, {"ok": False, "error": "unknown_seat"})

    def test_the_inbox_lists_unread_captain_messages_oldest_first(self) -> None:
        one = self.home.say("bot-a", "one", "c1")
        two = self.home.say("bot-a", "two", "c2", quote={"id": one["id"], "text": "on"})
        self.home.bot_reply("bot-a", "r1", "noted", [])
        self.home.receipt("bot-a", one["id"], "delivered")
        inbox = self.home.seat({"op": "inbox", "seat_id": "bot-a"})
        self.assertTrue(inbox["ok"])
        self.assertEqual(
            inbox["messages"][0],
            {
                "format": "seat-chat/1",
                "id": one["id"],
                "kind": "captain_chat",
                "sender": "captain",
                "sent_at_unix": int(self.home.clock()),
                "text": "one",
            },
        )
        self.assertEqual(inbox["messages"][1]["quote"]["id"], one["id"])
        self.assertEqual([item["id"] for item in inbox["messages"]], [one["id"], two["id"]])
        self.home.receipt("bot-a", one["id"], "read")
        inbox = self.home.seat({"op": "inbox", "seat_id": "bot-a"})
        self.assertEqual([item["id"] for item in inbox["messages"]], [two["id"]])

    def test_a_receipt_is_taken_only_for_a_message_addressed_to_the_seat(self) -> None:
        self.home.register("bot-b")
        sent = self.home.say("bot-a", "one", "c1")["id"]
        reply = self.home.receipt("bot-a", sent, "delivered")
        self.assertEqual(reply, {"ok": True, "msg_id": sent, "state": "delivered"})
        self.assertEqual(self.home.receipt("bot-a", sent, "delivered"), reply)
        other = self.home.receipt("bot-b", sent, "read")
        self.assertEqual(other, {"ok": False, "error": "not_addressed"})
        unknown = self.home.receipt("bot-a", "m0000", "read")
        self.assertEqual(unknown, {"ok": False, "error": "not_addressed"})
        bot = self.home.bot_reply("bot-a", "r1", "noted", [])["id"]
        self.assertEqual(self.home.receipt("bot-a", bot, "read")["error"], "not_addressed")

    def test_a_malformed_receipt_is_refused(self) -> None:
        sent = self.home.say("bot-a", "one", "c1")["id"]
        good = {
            "format": "chat-receipt/1",
            "kind": "receipt",
            "id": f"receipt-read-{sent}",
            "msg_id": sent,
            "seat_id": "bot-a",
            "state": "read",
            "gen": 1,
            "at_unix": int(self.home.clock()),
        }
        changes: tuple[dict[str, Any], ...] = (
            {"format": "chat-receipt/2"},
            {"id": f"receipt-delivered-{sent}"},
            {"state": "seen"},
            {"gen": "1"},
            {"at_unix": -5},
            {"msg_id": 7},
        )
        for change in changes:
            reply = self.home.seat({**good, **change})
            self.assertEqual(reply, {"ok": False, "error": "bad_request"}, change)
        self.assertTrue(self.home.seat(good)["ok"])
        self.assertTrue(self.home.seat({**good, "op": "receipt"})["ok"])

    def test_a_malformed_reply_is_refused(self) -> None:
        good = {
            "format": "chat-reply/1",
            "kind": "reply",
            "id": "reply-r1",
            "seat_id": "bot-a",
            "client_id": "r1",
            "body": "words",
            "answers": [],
            "gen": 1,
            "at_unix": int(self.home.clock()),
        }
        changes: tuple[dict[str, Any], ...] = (
            {"format": "chat-reply/2"},
            {"id": "reply-other"},
            {"body": ""},
            {"body": 5},
            {"answers": "m1"},
            {"answers": [5]},
            {"gen": None},
            {"client_id": "has space", "id": "reply-has space"},
        )
        for change in changes:
            reply = self.home.seat({**good, **change})
            self.assertEqual(reply, {"ok": False, "error": "bad_request"}, change)
        unknown = self.home.seat({**good, "seat_id": "bot-z"})
        self.assertEqual(unknown, {"ok": False, "error": "unknown_seat"})
        self.assertTrue(self.home.seat(good)["ok"])
        self.assertTrue(self.home.seat({**good, "op": "reply"})["ok"])

    def test_every_accepted_change_adds_a_stream_event(self) -> None:
        store = self.home.store
        steps = (
            lambda: self.home.register("bot-b"),
            lambda: self.home.say("bot-a", "one", "c1"),
            lambda: self.home.receipt("bot-a", self._last("bot-a"), "delivered"),
            lambda: self.home.bot_reply("bot-a", "r1", "noted", []),
            lambda: self.home.upload("bot-a", b"data"),
            lambda: self.home.seat(
                {
                    "op": "card",
                    "seat_id": "bot-a",
                    "card_id": "q1",
                    "title": "Pick",
                    "body": "",
                    "options": [{"key": "A", "label": "Yes"}],
                    "sent_at_unix": 1,
                }
            ),
        )
        kinds = []
        for step in steps:
            before = store.newest_seq()
            step()
            self.assertEqual(store.newest_seq(), before + 1)
            event = store.event(before + 1)
            if event is not None:
                kinds.append(event.kind)
        self.assertEqual(kinds, ["refresh", "refresh", "refresh", "refresh", "media", "refresh"])

    def _last(self, seat_id: str) -> str:
        return str(self.home.store.inbox(seat_id)[-1].id)

    def test_a_bad_card_is_refused(self) -> None:
        good = {
            "op": "card",
            "seat_id": "bot-a",
            "card_id": "q1",
            "title": "Pick",
            "body": "Which?",
            "options": [{"key": "A", "label": "Yes"}, {"key": "B", "label": "No"}],
            "sent_at_unix": 1,
        }
        changes: tuple[dict[str, Any], ...] = (
            {"card_id": "a/b"},
            {"title": ""},
            {"options": []},
            {"options": [{"key": "A", "label": "Yes"}, {"key": "A", "label": "No"}]},
            {"options": [{"key": "A", "label": "Yes", "door": "one_way"}]},
            {"options": [{"key": "A"}]},
            {"sent_at_unix": "now"},
        )
        for change in changes:
            reply = self.home.seat({**good, **change})
            self.assertEqual(reply, {"ok": False, "error": "bad_request"}, change)
        self.assertEqual(self.home.call("GET", "/captain/cards").json["cards"], [])


class SocketTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = support.Home()
        self.addCleanup(self.home.close)
        self.sockets: list[SeatSocket] = []

    def _listen(self, peer: Any = peer_uid) -> SeatSocket:
        listening = SeatSocket(self.home.home, self.home.seats, peer)
        listening.start()
        self.sockets.append(listening)
        self.addCleanup(listening.close)
        return listening

    def _ask(self, request: dict[str, Any], payload: bytes = b"") -> bytes:
        path = self.home.home / "seat.sock"
        heard = b""
        with (
            contextlib.suppress(ConnectionResetError, BrokenPipeError),
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client,
        ):
            client.settimeout(2.0)
            client.connect(str(path))
            client.sendall(json.dumps(request).encode("utf-8") + b"\n" + payload)
            client.shutdown(socket.SHUT_WR)
            while chunk := client.recv(65536):
                heard += chunk
        return heard

    def _register(self) -> dict[str, Any]:
        return {
            "op": "register",
            "seat_id": "bot-a",
            "name": "Bot A",
            "kind": "plain",
            "cli_kind": "omp",
            "push_tier": "A",
            "fleet_ledger_id": None,
        }

    def test_the_socket_is_private(self) -> None:
        listening = self._listen()
        info = os.lstat(listening.path)
        self.assertTrue(stat.S_ISSOCK(info.st_mode))
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.lstat(self.home.home).st_mode), 0o700)
        self.assertEqual(listening.path, self.home.home / "seat.sock")

    def test_one_line_in_one_line_out(self) -> None:
        self._listen()
        heard = self._ask(self._register())
        self.assertTrue(heard.endswith(b"\n"))
        self.assertEqual(heard.count(b"\n"), 1)
        self.assertEqual(json.loads(heard)["ok"], True)
        self.assertIsNotNone(self.home.store.seat("bot-a"))
        self.assertEqual(json.loads(self._ask({"op": "nope"}))["error"], "unknown_op")

    def test_a_peer_of_another_user_gets_no_answer(self) -> None:
        self._listen(lambda _peer: os.geteuid() + 1)
        self.assertEqual(self._ask(self._register()), b"")
        self.assertIsNone(self.home.store.seat("bot-a"))

    def test_the_real_peer_reader_names_this_user(self) -> None:
        left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with left, right:
            self.assertEqual(peer_uid(left), os.geteuid())

    def test_media_bytes_follow_the_line(self) -> None:
        self._listen()
        self._ask(self._register())
        data = support.HTML_PAGE * 3000
        request = {
            "op": "media",
            "seat_id": "bot-a",
            "size": len(data),
            "name": "p.html",
        }
        reply = json.loads(self._ask(request, data))
        self.assertEqual(
            reply,
            {
                "ok": True,
                "sha256": hashlib.sha256(data).hexdigest(),
                "mime": "text/html; charset=utf-8",
                "size": len(data),
            },
        )
        short = json.loads(self._ask(request, data[:100]))
        self.assertEqual(short, {"ok": False, "error": "short_body"})

    def test_a_line_without_an_end_is_refused(self) -> None:
        self._listen()
        path = self.home.home / "seat.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2.0)
            client.connect(str(path))
            client.sendall(b'{"op":"inbox"')
            client.shutdown(socket.SHUT_WR)
            heard = client.recv(65536)
        self.assertEqual(json.loads(heard), {"ok": False, "error": "bad_request"})

    def test_a_stale_socket_file_is_replaced(self) -> None:
        path = self.home.home / "seat.sock"
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(path))
        stale.close()
        self._listen()
        self.assertEqual(json.loads(self._ask(self._register()))["ok"], True)

    def test_a_live_socket_or_a_plain_file_is_not_replaced(self) -> None:
        first = self._listen()
        second = SeatSocket(self.home.home, self.home.seats)
        with self.assertRaises(SeatSocketRefusedError):
            second.start()
        self.assertEqual(json.loads(self._ask(self._register()))["ok"], True)
        first.close()
        first.path.write_text("not a socket", encoding="utf-8")
        with self.assertRaises(SeatSocketRefusedError):
            second.start()
        self.assertEqual(first.path.read_text(encoding="utf-8"), "not a socket")

    def test_close_removes_the_socket_and_may_be_called_twice(self) -> None:
        listening = self._listen()
        listening.close()
        listening.close()
        self.assertFalse(listening.path.exists())


if __name__ == "__main__":
    unittest.main()
