import hashlib
import sys
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from localwire import iso

import support

SINCE = "2026-12-10T08:00:00Z"


class ChatCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = support.Home()
        self.addCleanup(self.home.close)
        self.home.register("bot-a", "A")
        self.home.register("bot-b", "B")
        self.home.login()

    def _row(self, seat_id: str = "bot-a") -> dict[str, Any]:
        rows = self.home.call("GET", "/captain/api/chats").json
        found: dict[str, Any] = next(row for row in rows if row["bot"]["id"] == seat_id)
        return found

    def _thread(self, seat_id: str = "bot-a", query: str = "") -> dict[str, Any]:
        reply = self.home.call("GET", f"/captain/api/chat/{seat_id}{query}")
        self.assertEqual(reply.status, 200)
        thread: dict[str, Any] = reply.json
        return thread

    def _post(self, seat_id: str, action: str, body: dict[str, Any]) -> support.Reply:
        return self.home.call("POST", f"/captain/api/chat/{seat_id}/{action}", body)


class SendTest(ChatCase):
    def test_a_sent_message_is_stored_once_per_client_id(self) -> None:
        first = self.home.say("bot-a", "hello", "c1")
        again = self.home.say("bot-a", "hello", "c1")
        self.assertEqual(again, first)
        thread = self._thread()
        self.assertEqual([item["id"] for item in thread["messages"]], [first["id"]])
        self.assertEqual(first["from"], "captain")
        self.assertEqual(first["receipt"]["state"], "sent")
        self.assertEqual(first["csrf"], self.home.csrf)

    def test_a_client_id_reused_for_another_payload_is_a_conflict_that_stores_nothing(self) -> None:
        source = self.home.bot_reply("bot-a", "r1", "the door file matches", [])["id"]
        blob = self.home.keep(b"log line\n")
        quote = {"id": source, "text": "door"}
        files = [{"sha256": blob["sha256"], "name": "log.txt"}]
        first = self.home.say("bot-a", "hello", "c1", quote=quote, attachments=files)
        before = self.home.store.newest_seq()
        described = [{**files[0], "mime": blob["mime"], "size": blob["size"]}]
        same = self.home.say("bot-a", "hello", "c1", quote=quote, attachments=described)
        self.assertEqual(same, first)
        bodies: tuple[dict[str, Any], ...] = (
            {"text": "changed words", "quote": quote, "attachments": files},
            {"text": "hello", "attachments": files},
            {"text": "hello", "quote": {"id": source, "text": "file"}, "attachments": files},
            {"text": "hello", "quote": quote},
            {"text": "hello", "quote": quote, "attachments": [{**files[0], "name": "other.txt"}]},
        )
        for body in bodies:
            with self.subTest(body=body):
                refused = self._post("bot-a", "send", {**body, "clientId": "c1"})
                self.assertEqual((refused.status, refused.json), (409, {"error": "key_conflict"}))
        self.assertEqual(self.home.store.newest_seq(), before)
        kept = self._thread()["messages"]
        self.assertEqual([(item["id"], item["text"]) for item in kept[1:]], [(first["id"], "hello")])

    def test_bad_sends_are_refused(self) -> None:
        cases: tuple[dict[str, Any], ...] = (
            {"text": "", "clientId": "c1"},
            {"text": "before\x00after", "clientId": "c1"},
            {"text": "half a \ud83d pair", "clientId": "c1"},
            {"text": 5, "clientId": "c1"},
            {"text": "x", "clientId": "has space"},
            {"text": "x", "clientId": "c" * 81},
            {"text": "x", "clientId": "c1", "extra": 1},
            {"text": "x"},
        )
        for body in cases:
            with self.subTest(body=body):
                self.assertEqual(self._post("bot-a", "send", body).status, 400)
        body = {"text": "x", "clientId": "c1"}
        self.assertEqual(self._post("bot-c", "send", body).status, 404)
        self.assertEqual(self._thread()["messages"], [])

    def test_the_thread_pages_by_fifty(self) -> None:
        sent = [self.home.say("bot-a", f"m{n}", f"c{n}")["id"] for n in range(55)]
        newest = self._thread()
        self.assertEqual([item["id"] for item in newest["messages"]], sent[5:])
        self.assertTrue(newest["older"])
        older = self._thread(query=f"?before={sent[5]}")
        self.assertEqual([item["id"] for item in older["messages"]], sent[:5])
        self.assertFalse(older["older"])
        later = self._thread(query=f"?after={sent[52]}")
        self.assertEqual([item["id"] for item in later["messages"]], sent[53:])
        for query in ("?before=missing", f"?before={sent[0]}&after={sent[1]}"):
            reply = self.home.call("GET", "/captain/api/chat/bot-a" + query)
            self.assertEqual(reply.status, 400)


class ReceiptViewTest(ChatCase):
    def test_delivered_then_read_show_on_the_message_and_the_thread(self) -> None:
        sent = self.home.say("bot-a", "hello", "c1")
        self.home.clock.advance(5)
        self.assertTrue(self.home.receipt("bot-a", sent["id"], "delivered")["ok"])
        shown = self._thread()["messages"][0]["receipt"]
        self.assertEqual(shown["state"], "delivered")
        self.assertEqual(shown["deliveredAt"], iso(self.home.clock()))
        self.assertIsNone(shown["readAt"])
        self.assertIsNone(self._thread()["seenUpTo"])
        self.home.clock.advance(5)
        self.home.receipt("bot-a", sent["id"], "read")
        thread = self._thread()
        self.assertEqual(thread["messages"][0]["receipt"]["state"], "read")
        self.assertEqual(thread["seenUpTo"], sent["id"])
        self.assertEqual(thread["seenAt"], iso(self.home.clock()))

    def test_a_reply_advances_read_for_exactly_the_answered_messages(self) -> None:
        one = self.home.say("bot-a", "one", "c1")["id"]
        two = self.home.say("bot-a", "two", "c2")["id"]
        three = self.home.say("bot-a", "three", "c3")["id"]
        self.home.say("bot-b", "elsewhere", "c1")
        reply = self.home.bot_reply("bot-a", "r1", "done", [three, one])
        self.assertTrue(reply["ok"])
        states = {
            item["id"]: item["receipt"]["state"] for item in self._thread()["messages"] if item["from"] == "captain"
        }
        self.assertEqual(states, {one: "read", two: "sent", three: "read"})
        elsewhere = self._thread("bot-b")["messages"][0]["receipt"]["state"]
        self.assertEqual(elsewhere, "sent")
        stored = self._thread()["messages"][-1]
        self.assertEqual((stored["from"], stored["answers"]), ("bot", [three, one]))
        self.assertNotIn("receipt", stored)

    def test_a_reply_that_answers_anything_but_a_captain_message_of_its_thread_is_refused_whole(self) -> None:
        one = self.home.say("bot-a", "one", "c1")["id"]
        other = self.home.say("bot-b", "elsewhere", "c1")["id"]
        own = self.home.bot_reply("bot-a", "r0", "noted", [])["id"]
        before = self.home.store.newest_seq()
        for number, named in enumerate(([other], ["nope"], [own], [one, "nope"]), 1):
            with self.subTest(named=named):
                reply = self.home.bot_reply("bot-a", f"r{number}", "done", named)
                self.assertEqual(reply, {"ok": False, "error": "bad_request"})
        self.assertEqual(self.home.store.newest_seq(), before)
        kept = self._thread()["messages"]
        self.assertEqual([item["id"] for item in kept], [one, own])
        self.assertEqual(kept[0]["receipt"]["state"], "sent")

    def test_a_reply_is_stored_once_per_client_id(self) -> None:
        first = self.home.bot_reply("bot-a", "r1", "done", [])
        again = self.home.bot_reply("bot-a", "r1", "done", [])
        self.assertEqual((first["fresh"], again["fresh"]), (True, False))
        self.assertEqual(first["id"], again["id"])
        changed = self.home.bot_reply("bot-a", "r1", "done again", [])
        self.assertEqual(changed, {"ok": False, "error": "key_conflict"})
        self.assertEqual([item["text"] for item in self._thread()["messages"]], ["done"])

    def test_unread_follows_the_newest_captain_message(self) -> None:
        self.assertFalse(self._row()["unread"])
        self.home.say("bot-a", "hello", "c1")
        self.assertFalse(self._row()["unread"])
        reply = self.home.bot_reply("bot-a", "r1", "first", [])
        self.home.bot_reply("bot-a", "r2", "second", [])
        self.assertTrue(self._row()["unread"])
        self.assertEqual(self._thread()["firstUnread"], reply["id"])
        self.home.say("bot-a", "thanks", "c2")
        self.assertFalse(self._row()["unread"])
        self.assertIsNone(self._thread()["firstUnread"])

    def test_the_row_shows_the_newest_message_and_a_changing_rev(self) -> None:
        empty = self._row()
        self.assertEqual((empty["preview"], empty["at"], empty["last"]), ("", "", ""))
        sent = self.home.say("bot-a", "x" * 200, "c1")
        row = self._row()
        self.assertEqual(row["preview"], "x" * 160)
        self.assertEqual((row["last"], row["at"]), (sent["id"], sent["at"]))
        self.assertEqual(row["bot"], {"id": "bot-a", "name": "Bot-A"})
        self.assertEqual(row["rev"], self._thread()["rev"])
        self.assertNotEqual(row["rev"], empty["rev"])
        self.home.receipt("bot-a", sent["id"], "delivered")
        delivered = self._row()["rev"]
        self.assertNotEqual(delivered, row["rev"])
        self.home.receipt("bot-a", sent["id"], "delivered")
        self.assertEqual(self._row()["rev"], delivered)
        self.home.receipt("bot-a", sent["id"], "read")
        self.assertNotEqual(self._row()["rev"], delivered)


class AlertTest(ChatCase):
    def test_undelivered_is_raised_for_tier_a_only(self) -> None:
        sent = self.home.say("bot-a", "hello", "c1")
        self.home.say("bot-b", "hello", "c1")
        self.home.clock.advance(60)
        self.assertNotIn("undelivered", self._row("bot-a"))
        self.home.clock.advance(1)
        self.assertEqual(self._row("bot-a")["undelivered"], {"since": sent["at"]})
        self.assertNotIn("undelivered", self._row("bot-b"))
        self.assertNotIn("deliveredUnread", self._row("bot-a"))
        self.home.receipt("bot-a", sent["id"], "delivered")
        self.assertNotIn("undelivered", self._row("bot-a"))

    def test_delivered_unread_is_raised_for_any_tier(self) -> None:
        for seat_id in ("bot-a", "bot-b"):
            sent = self.home.say(seat_id, "hello", "c1")
            self.home.receipt(seat_id, sent["id"], "delivered")
        since = iso(self.home.clock())
        self.home.clock.advance(61)
        for seat_id in ("bot-a", "bot-b"):
            row = self._row(seat_id)
            self.assertEqual(row["deliveredUnread"], {"since": since})
            self.assertNotIn("undelivered", row)
            self.home.receipt(seat_id, self._row(seat_id)["last"], "read")
            self.assertNotIn("deliveredUnread", self._row(seat_id))

    def test_quiet_names_the_oldest_unanswered_message(self) -> None:
        one = self.home.say("bot-a", "one", "c1")
        self.home.clock.advance(100)
        two = self.home.say("bot-a", "two", "c2")
        for sent in (one, two):
            self.home.receipt("bot-a", sent["id"], "read")
        self.home.clock.advance(3500)
        self.assertNotIn("quiet", self._row())
        self.home.clock.advance(1)
        self.assertEqual(self._row()["quiet"], {"since": one["at"]})
        self.home.bot_reply("bot-a", "r0", "noted, nothing answered", [])
        self.assertEqual(self._row()["quiet"], {"since": one["at"]})
        self.home.bot_reply("bot-a", "r1", "answer to one", [one["id"]])
        self.assertNotIn("quiet", self._row())
        self.home.clock.advance(100)
        self.assertEqual(self._row()["quiet"], {"since": two["at"]})
        self.home.bot_reply("bot-a", "r2", "answer to two", [two["id"]])
        self.assertNotIn("quiet", self._row())

    def test_an_alert_changes_the_rev(self) -> None:
        self.home.say("bot-a", "hello", "c1")
        before = self._row()["rev"]
        self.home.clock.advance(61)
        self.assertNotEqual(self._row()["rev"], before)


class WaiterAlertTest(ChatCase):
    def _project(self, **changes: Any) -> None:
        support.write_projection(self.home.sfleet, "main", support.snapshot(**changes))
        self.home.fleet.tick()

    def test_a_down_waiter_shows_on_the_commander_row_only(self) -> None:
        self._project(waiter="down", since=SINCE)
        self.assertEqual(self._row("bot-a")["waiterDown"], {"since": SINCE})
        self.assertNotIn("waiterDown", self._row("bot-b"))
        for seq, waiter in enumerate(("up", "unconfirmed"), 11):
            self._project(waiter=waiter, since=SINCE, seq=seq)
            self.assertNotIn(b"waiter", self.home.call("GET", "/captain/api/chats").body)

    def test_the_rev_follows_the_waiter_and_matches_the_thread(self) -> None:
        self.home.say("bot-a", "hello", "c1")
        self._project()
        up, other = self._row("bot-a")["rev"], self._row("bot-b")["rev"]
        self.assertEqual(self._thread("bot-a")["rev"], up)
        self._project(waiter="down", seq=11)
        down = self._row("bot-a")["rev"]
        self.assertNotEqual(down, up)
        self.assertEqual(self._thread("bot-a")["rev"], down)
        self.assertEqual(self._row("bot-b")["rev"], other)
        self._project(seq=12)
        self.assertEqual(self._row("bot-a")["rev"], up)

    def test_a_restart_hides_the_alert_in_its_grace_and_after_it(self) -> None:
        grace = self.home.clock() + 30
        self._project(lifecycle="restarting", grace_until=grace, waiter="down", since=SINCE)
        self.assertNotIn("waiterDown", self._row())
        self.home.clock.advance(30)
        self.assertNotIn(b"waiter", self.home.call("GET", "/captain/api/chats").body)

    def test_a_fleet_that_is_not_running_shows_no_alert(self) -> None:
        for seq, lifecycle in enumerate(("down", "paused", "moved"), 11):
            with self.subTest(lifecycle=lifecycle):
                self._project(lifecycle=lifecycle, waiter="down", since=SINCE, seq=seq)
                self.assertNotIn(b"waiter", self.home.call("GET", "/captain/api/chats").body)
        self._project(waiter="down", since=SINCE, seq=14)
        self.assertEqual(self._row()["waiterDown"], {"since": SINCE})

    def test_a_commander_with_no_chat_row_gets_none(self) -> None:
        self._project(commander="bot-c", waiter="down", since=SINCE)
        reply = self.home.call("GET", "/captain/api/chats")
        self.assertEqual(sorted(row["bot"]["id"] for row in reply.json), ["bot-a", "bot-b"])
        self.assertNotIn(b"waiter", reply.body)


class QuoteTest(ChatCase):
    def test_a_quote_of_a_message_in_the_same_thread_is_kept(self) -> None:
        reply = self.home.bot_reply("bot-a", "r1", "the door file matches", [])
        quote = {"id": reply["id"], "text": "door file"}
        sent = self.home.say("bot-a", "which one?", "c1", quote=quote)
        self.assertEqual(
            sent["quote"],
            {
                "id": reply["id"],
                "from": "bot",
                "at": iso(self.home.clock()),
                "text": "door file",
            },
        )
        card_quote = {"cardId": "seat:bot-a:card1", "version": 2}
        sent = self.home.say("bot-a", "about this", "c2", quote=card_quote)
        self.assertEqual(sent["quote"], card_quote)

    def test_a_quote_that_does_not_match_is_refused(self) -> None:
        mine = self.home.bot_reply("bot-a", "r1", "the door file matches", [])["id"]
        theirs = self.home.bot_reply("bot-b", "r1", "the door file matches", [])["id"]
        cases: tuple[Any, ...] = (
            {"id": mine, "text": "window"},
            {"id": theirs, "text": "door"},
            {"id": "missing", "text": "door"},
            {"id": mine, "text": ""},
            {"id": mine},
            {"id": mine, "text": "door", "from": "captain"},
            {"cardId": "card", "version": 0},
            {"cardId": "card", "version": True},
            {"cardId": "../card", "version": 1},
            "door",
            None,
        )
        for number, quote in enumerate(cases):
            with self.subTest(quote=quote):
                body = {"text": "x", "clientId": f"q{number}", "quote": quote}
                reply = self._post("bot-a", "send", body)
                self.assertEqual((reply.status, reply.json), (422, {"error": "quote"}))
        self.assertEqual(len(self._thread()["messages"]), 1)

    def test_a_bot_reply_may_quote_its_own_thread_only(self) -> None:
        sent = self.home.say("bot-a", "check the door", "c1")
        good = {"id": sent["id"], "text": "door"}
        reply = self.home.bot_reply("bot-a", "r1", "done", [], quote=good)
        self.assertTrue(reply["ok"])
        refused = self.home.bot_reply("bot-b", "r1", "done", [], quote=good)
        self.assertEqual(refused, {"ok": False, "error": "quote"})


class ForwardTest(ChatCase):
    def test_a_forward_is_a_captain_message_with_a_server_envelope(self) -> None:
        blob = self.home.upload("bot-a", b"log line\n", "log.txt")
        files = [{"sha256": blob["sha256"], "name": "log.txt"}]
        source = self.home.bot_reply("bot-a", "r1", "the log", [], attachments=files)
        sent_at = iso(self.home.clock())
        self.home.clock.advance(30)
        body = {"fromSeatId": "bot-a", "messageId": source["id"], "clientId": "f1"}
        reply = self._post("bot-b", "forward", body)
        self.assertEqual(reply.status, 200)
        forwarded = reply.json
        self.assertEqual(forwarded["from"], "captain")
        self.assertEqual(forwarded["text"], "the log")
        self.assertNotEqual(forwarded["id"], source["id"])
        self.assertEqual(
            forwarded["forwardedFrom"],
            {
                "seatId": "bot-a",
                "messageId": source["id"],
                "from": "bot",
                "at": sent_at,
                "textSha256": hashlib.sha256(b"the log").hexdigest(),
            },
        )
        self.assertEqual(forwarded["attachments"][0]["sha256"], blob["sha256"])
        self.assertTrue(self.home.store.has_grant(blob["sha256"], "seat:bot-b"))
        again = self._post("bot-b", "forward", body).json
        self.assertEqual(again["id"], forwarded["id"])
        self.assertEqual(len(self._thread("bot-b")["messages"]), 1)
        inbox = self.home.seat({"op": "inbox", "seat_id": "bot-b"})["messages"]
        self.assertEqual(inbox[0]["sender"], "captain")

    def test_a_forward_client_id_reused_for_another_payload_is_a_conflict(self) -> None:
        one = self.home.bot_reply("bot-a", "r1", "the log", [])["id"]
        two = self.home.bot_reply("bot-a", "r2", "the other log", [])["id"]
        body = {"fromSeatId": "bot-a", "messageId": one, "clientId": "f1"}
        first = self._post("bot-b", "forward", body).json
        resent = {"text": "the log", "clientId": "f1", "forwardedFrom": first["forwardedFrom"]}
        self.assertEqual(self._post("bot-b", "send", resent).json["id"], first["id"])
        refused = (
            self._post("bot-b", "forward", {**body, "messageId": two}),
            self._post("bot-b", "send", {"text": "the log", "clientId": "f1"}),
        )
        for reply in refused:
            self.assertEqual((reply.status, reply.json), (409, {"error": "key_conflict"}))
        self.assertEqual([item["id"] for item in self._thread("bot-b")["messages"]], [first["id"]])

    def test_an_unknown_source_is_not_found(self) -> None:
        source = self.home.bot_reply("bot-a", "r1", "the log", [])["id"]
        cases = (("bot-a", "missing"), ("bot-b", source), ("bot-c", source))
        for number, (seat_id, message_id) in enumerate(cases):
            body = {
                "fromSeatId": seat_id,
                "messageId": message_id,
                "clientId": f"f{number}",
            }
            reply = self._post("bot-b", "forward", body)
            self.assertEqual((reply.status, reply.json), (404, {"error": "not_found"}))
        body = {"fromSeatId": "bot-a", "messageId": source, "clientId": "f9"}
        self.assertEqual(self._post("bot-c", "forward", body).status, 404)

    def test_a_client_envelope_must_match_the_stored_source(self) -> None:
        source = self.home.bot_reply("bot-a", "r1", "the log", [])["id"]
        true = {
            "seatId": "bot-a",
            "messageId": source,
            "from": "bot",
            "at": iso(self.home.clock()),
            "textSha256": hashlib.sha256(b"the log").hexdigest(),
        }
        sent = self.home.say("bot-b", "the log", "c1", forwardedFrom=true)
        self.assertEqual(sent["forwardedFrom"], true)
        forged: tuple[Any, ...] = (
            {**true, "from": "captain"},
            {**true, "seatId": "bot-b"},
            {**true, "messageId": "missing"},
            {**true, "at": "2020-01-01T00:00:00Z"},
            {**true, "textSha256": hashlib.sha256(b"other").hexdigest()},
            {**true, "extra": 1},
            {"seatId": "bot-a"},
            "bot-a",
        )
        for number, envelope in enumerate(forged):
            with self.subTest(envelope=envelope):
                body = {
                    "text": "the log",
                    "clientId": f"x{number}",
                    "forwardedFrom": envelope,
                }
                reply = self._post("bot-b", "send", body)
                self.assertEqual(reply.status, 422)
                self.assertEqual(reply.json, {"error": "forward"})
        body = {"text": "other words", "clientId": "y1", "forwardedFrom": true}
        self.assertEqual(self._post("bot-b", "send", body).status, 422)

    def test_the_bot_inbox_shows_where_a_forward_came_from(self) -> None:
        source = self.home.bot_reply("bot-a", "r1", "the log", [])["id"]
        body = {"fromSeatId": "bot-a", "messageId": source, "clientId": "f1"}
        forwarded = self._post("bot-b", "forward", body).json
        self.home.say("bot-b", "plain words", "c1")
        inbox = self.home.seat({"op": "inbox", "seat_id": "bot-b"})["messages"]
        self.assertEqual(inbox[0]["forwardedFrom"], forwarded["forwardedFrom"])
        self.assertNotIn("forwardedFrom", inbox[1])

    def test_a_claimed_forward_takes_a_file_from_the_seat_it_came_from_and_from_no_other(self) -> None:
        self.home.register("bot-c")
        kept = self.home.upload("bot-a", b"log line\n", "log.txt")["sha256"]
        other = self.home.upload("bot-c", b"unrelated\n", "other.txt")["sha256"]
        mine = {"sha256": kept, "name": "log.txt"}
        theirs = {"sha256": other, "name": "other.txt"}
        source = self.home.bot_reply("bot-a", "r1", "the log", [], attachments=[mine])
        true = {
            "seatId": "bot-a",
            "messageId": source["id"],
            "from": "bot",
            "at": iso(self.home.clock()),
            "textSha256": hashlib.sha256(b"the log").hexdigest(),
        }
        for number, files in enumerate(([theirs], [mine, theirs])):
            body = {
                "text": "the log",
                "clientId": f"x{number}",
                "forwardedFrom": true,
                "attachments": files,
            }
            reply = self._post("bot-b", "send", body)
            self.assertEqual((reply.status, reply.json), (422, {"error": "attachment"}))
        self.assertFalse(self.home.store.has_grant(kept, "seat:bot-b"))
        self.assertFalse(self.home.store.has_grant(other, "seat:bot-b"))
        sent = self.home.say("bot-b", "the log", "x9", forwardedFrom=true, attachments=[mine])
        self.assertEqual(sent["forwardedFrom"], true)
        self.assertEqual([item["sha256"] for item in sent["attachments"]], [kept])
        self.assertTrue(self.home.store.has_grant(kept, "seat:bot-b"))
        self.assertFalse(self.home.store.has_grant(kept, "captain"))


class AttachmentTest(ChatCase):
    def test_the_server_fills_type_and_size_and_grants_the_seat(self) -> None:
        blob = self.home.keep(b"notes\n")
        files = [{"sha256": blob["sha256"], "name": "notes.txt"}]
        sent = self.home.say("bot-b", "", "c1", attachments=files)
        self.assertEqual(
            sent["attachments"],
            [
                {
                    "sha256": blob["sha256"],
                    "mime": "text/plain; charset=utf-8",
                    "size": 6,
                    "name": "notes.txt",
                }
            ],
        )
        self.assertTrue(self.home.store.has_grant(blob["sha256"], "seat:bot-b"))
        inbox = self.home.seat({"op": "inbox", "seat_id": "bot-b"})["messages"]
        self.assertEqual(inbox[0]["attachments"], sent["attachments"])

    def test_an_unknown_or_ill_named_attachment_is_refused(self) -> None:
        blob = self.home.keep(b"notes\n")["sha256"]
        cases: tuple[tuple[Any, int], ...] = (
            ([{"sha256": "0" * 64, "name": "x"}], 422),
            ([{"sha256": blob, "name": "../x"}], 400),
            ([{"sha256": blob, "name": ""}], 400),
            ([{"sha256": blob, "name": "x", "mime": "text/html"}], 400),
            ([{"sha256": "../" + blob, "name": "x"}], 400),
            ("x", 400),
        )
        for number, (files, status) in enumerate(cases):
            body = {"text": "x", "clientId": f"a{number}", "attachments": files}
            self.assertEqual(self._post("bot-b", "send", body).status, status)

    def test_the_attachment_shape_of_the_contract_is_taken_when_it_matches_the_blob(self) -> None:
        data = b"notes from bot-b\n"
        contract = {
            "sha256": hashlib.sha256(data).hexdigest(),
            "mime": "text/plain; charset=utf-8",
            "size": len(data),
            "name": "notes.txt",
        }
        self.assertEqual(self.home.keep(data)["sha256"], contract["sha256"])
        body = {"text": "Hello", "clientId": "client-1", "attachments": [contract]}
        reply = self._post("bot-b", "send", body)
        self.assertEqual((reply.status, reply.json["attachments"]), (200, [contract]))
        wrong: tuple[dict[str, Any], ...] = (
            dict(contract, size=len(data) + 1),
            dict(contract, size=float(len(data))),
            dict(contract, mime="text/html"),
        )
        for number, attachment in enumerate(wrong):
            body = {"text": "Hello", "clientId": f"client-9{number}", "attachments": [attachment]}
            refused = self._post("bot-b", "send", body)
            self.assertEqual((refused.status, refused.json), (422, {"error": "attachment"}))

    def test_a_bot_may_attach_only_what_its_own_realm_holds(self) -> None:
        blob = self.home.upload("bot-a", b"notes\n", "notes.txt")["sha256"]
        files = [{"sha256": blob, "name": "notes.txt"}]
        refused = self.home.bot_reply("bot-b", "r1", "see", [], attachments=files)
        self.assertEqual(refused, {"ok": False, "error": "attachment"})
        allowed = self.home.bot_reply("bot-a", "r1", "see", [], attachments=files)
        self.assertTrue(allowed["ok"])

    def test_a_file_only_a_seat_holds_is_attached_only_once_the_captain_holds_it(self) -> None:
        blob = self.home.upload("bot-a", b"notes\n", "notes.txt")["sha256"]
        files = [{"sha256": blob, "name": "notes.txt"}]
        for seat_id in ("bot-a", "bot-b"):
            reply = self._post(seat_id, "send", {"text": "see", "clientId": "c1", "attachments": files})
            self.assertEqual((reply.status, reply.json), (422, {"error": "attachment"}))
        self.assertFalse(self.home.store.has_grant(blob, "seat:bot-b"))
        self.assertEqual(self._thread("bot-b")["messages"], [])
        self.assertEqual(self.home.keep(b"notes\n")["sha256"], blob)
        sent = self.home.say("bot-b", "see", "c1", attachments=files)
        self.assertEqual([item["sha256"] for item in sent["attachments"]], [blob])
        self.assertTrue(self.home.store.has_grant(blob, "seat:bot-b"))


if __name__ == "__main__":
    unittest.main()
