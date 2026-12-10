import os
import pathlib
import sys
import unittest

sys.path[:0] = [str(pathlib.Path(__file__).resolve().parent), str(pathlib.Path(__file__).resolve().parents[1])]

from comp2_support import NOW, SEAT, CrashAt, PassAt, SeatCase, SimulatedCrash, chat, notice

from qd_cli.envelope import KIND_RECEIPT, KIND_REPLY
from qd_cli.journal import ANSWER, DONE, READ, REPLY
from qd_cli.receipts import PULL_TIERS, TIERS, InboxResult, ReceiptError, ack, inbox
from qd_cli.reply import mark_read
from qd_cli.reply_cmd import ReplyRequest, reply
from qd_cli.sendq import FlushResult, flush
from qd_cli.wire import KIND_MAIL_ACK

MAIL_ID = "qd.0123456789abcdef0123456789abcdef.bot-b@example.test"
DELIVERED_M1 = {
    "at_unix": NOW,
    "format": "chat-receipt/1",
    "gen": 0,
    "id": "receipt-delivered-m1",
    "kind": "receipt",
    "msg_id": "m1",
    "seat_id": SEAT,
    "state": "delivered",
}


class ReceiptCase(SeatCase):
    def inbox(self, tier: str = "A") -> InboxResult:
        return inbox(self.seat, self.journal, self.home, tier, NOW)

    def listed(self, tier: str = "A") -> list[str]:
        return [entry.msg_id for entry in self.inbox(tier).entries]

    def flush(self) -> FlushResult:
        return flush(self.seat, self.journal, self.home)

    def say(self, to: str, client_id: str, body: str = "On it.") -> None:
        reply(self.seat, self.journal, self.home, ReplyRequest(body=body, to=(to,), client_id=client_id), NOW)

    def ack(self, mail_id: str = MAIL_ID) -> str:
        return ack(self.seat, self.journal, self.home, mail_id, NOW)


class InboxTest(ReceiptCase):
    def test_it_lists_unanswered_chat_and_open_notices_in_arrival_order(self) -> None:
        self.deliver(chat("m1", "First."), notice("n1", "Decision needed for a42"), chat("m2", "Second."))
        listed = self.inbox().entries
        self.assertEqual(
            [entry.as_json() for entry in listed],
            [
                {
                    "at_unix": NOW - 60,
                    "kind": "captain_chat",
                    "msg_id": "m1",
                    "read": False,
                    "reply_queued": False,
                    "sender": "captain",
                    "text": "First.",
                    "urgent": True,
                },
                {
                    "at_unix": NOW - 60,
                    "kind": "fleet_notice",
                    "msg_id": "n1",
                    "read": False,
                    "reply_queued": False,
                    "sender": "sfleet:main",
                    "text": "Decision needed for a42",
                    "urgent": True,
                },
                {
                    "at_unix": NOW - 60,
                    "kind": "captain_chat",
                    "msg_id": "m2",
                    "read": False,
                    "reply_queued": False,
                    "sender": "captain",
                    "text": "Second.",
                    "urgent": True,
                },
            ],
        )

    def test_answered_chat_and_done_notices_are_not_listed(self) -> None:
        self.deliver(chat("m1"), chat("m2"), notice("n1"), notice("n2"))
        self.journal.append(ANSWER, 0, "m1", "c1")
        self.journal.append(DONE, 0, "n1")
        self.assertEqual(self.listed(), ["m2", "n2"])

    def test_a_read_message_stays_listed_until_it_is_answered(self) -> None:
        self.deliver(chat("m1"))
        mark_read(self.seat, self.journal, ["m1"], NOW)
        self.assertEqual([(entry.msg_id, entry.read) for entry in self.inbox().entries], [("m1", True)])
        self.say("m1", "c1")
        self.assertEqual(self.listed(), [])

    def test_a_message_whose_reply_waits_for_the_home_is_listed_as_queued(self) -> None:
        self.deliver(chat("m1"), chat("m2"))
        self.home.down = True
        self.say("m1", "c1")
        waiting = self.inbox()
        self.assertEqual(
            [(entry.msg_id, entry.reply_queued) for entry in waiting.entries], [("m1", True), ("m2", False)]
        )
        self.assertEqual((waiting.flush.reachable, waiting.flush.pending), (False, 1))

    def test_listing_sends_what_waits_once_the_home_is_back(self) -> None:
        self.deliver(chat("m1"))
        self.home.down = True
        self.say("m1", "c1")
        self.home.down = False
        drained = self.inbox()
        self.assertEqual((drained.flush.sent, drained.flush.pending), (("reply-c1",), 0))
        self.assertEqual((self.lines(ANSWER), self.listed(), self.owed()), (["answer 0 m1 c1"], [], []))

    def test_a_reply_refused_during_the_listing_is_reported_and_its_message_stays(self) -> None:
        self.deliver(chat("m1"))
        self.home.down = True
        self.say("m1", "c1")
        self.home.down = False
        self.home.refusing = {KIND_REPLY}
        result = self.inbox()
        self.assertEqual((result.flush.refused, result.flush.sent), (("reply-c1",), ()))
        self.assertEqual([entry.msg_id for entry in result.entries], ["m1"])
        self.assertEqual((self.lines(ANSWER), self.lines(REPLY)), ([], []))
        self.assertEqual((self.owed(), self.spool_ids(), self.refused_ids()), (["m1"], ["m1"], ["reply-c1"]))
        after = self.inbox().entries
        self.assertEqual([(entry.msg_id, entry.reply_queued) for entry in after], [("m1", False)])
        self.assertEqual(mark_read(self.seat, self.journal, ["m1"], NOW), [])

    def test_only_a_reply_the_home_accepted_clears_what_is_listed(self) -> None:
        self.offered(chat("m1"), chat("m2"))
        mark_read(self.seat, self.journal, ["m1", "m2"], NOW)
        self.inbox("B")
        reply(self.seat, self.journal, self.home, ReplyRequest(body="A reply that names nothing."), NOW)
        self.assertEqual((self.listed(), self.owed()), (["m1", "m2"], ["m1", "m2"]))
        self.say("m2", "c2", "Answering the second.")
        self.assertEqual((self.listed(), self.owed()), (["m1"], ["m1"]))


class TierTest(ReceiptCase):
    def test_the_pull_tiers_are_b_and_c(self) -> None:
        self.home.inbound = [chat("m1")]
        pulled = {tier: bool(self.listed(tier)) for tier in TIERS}
        self.assertEqual(pulled, {"A": False, "B": True, "C": True})
        self.assertEqual({tier for tier, pulls in pulled.items() if pulls}, PULL_TIERS)

    def test_a_tier_a_seat_lists_only(self) -> None:
        self.deliver(chat("m1"))
        self.home.inbound = [chat("m2")]
        result = self.inbox("A")
        self.assertEqual(([entry.msg_id for entry in result.entries], result.delivered), (["m1"], ()))
        self.assertEqual((self.home.fetches, self.home.sent, self.names(self.seat.outbox)), (0, [], []))
        self.assertEqual(self.spool_ids(), ["m1"])

    def test_pull_tiers_spool_each_new_chat_once(self) -> None:
        for tier in sorted(PULL_TIERS):
            with self.subTest(tier=tier):
                self.fresh_seat()
                self.home.inbound = [chat("m1", "First."), chat("m2", "Second.")]
                first = self.inbox(tier)
                self.assertEqual(
                    [(entry.msg_id, entry.text) for entry in first.entries], [("m1", "First."), ("m2", "Second.")]
                )
                self.assertEqual(first.delivered, ("m1", "m2"))
                self.assertEqual(self.listed(tier), ["m1", "m2"])
                self.assertEqual((self.spool_ids(), len(self.names(self.seat.spool))), (["m1", "m2"], 2))
                self.assertEqual(self.owed(), ["m1", "m2"])

    def test_a_pulled_chat_the_seat_already_answered_is_not_spooled_again(self) -> None:
        self.home.inbound = [chat("m1")]
        self.inbox("B")
        self.say("m1", "c1")
        self.assertEqual(self.spool_ids(), [])
        self.assertEqual((self.listed("B"), self.spool_ids(), self.owed()), ([], [], []))

    def test_only_well_formed_captain_chat_is_spooled(self) -> None:
        self.home.inbound = [
            notice("n1"),
            {**chat("m2"), "id": "bad id"},
            {**chat("m3"), "surprise": True},
            {**chat("m4"), "kind": "reply"},
            {**chat("m5"), "text": "half a pair \ud83d"},
            {"id": "m6"},
            {**chat("m7"), "sent_at_unix": 1.5},
            chat("m1"),
        ]
        self.assertEqual(self.listed("B"), ["m1"])
        self.assertEqual((self.spool_ids(), self.seat.list_spool().invalid), (["m1"], 0))

    def test_pull_tiers_queue_a_delivered_receipt_for_chat_only(self) -> None:
        for tier in sorted(PULL_TIERS):
            with self.subTest(tier=tier):
                self.fresh_seat()
                self.deliver(chat("m1"), notice("n1"))
                self.home.down = True
                result = self.inbox(tier)
                self.assertEqual((result.delivered, result.flush.reachable), (("m1",), False))
                self.assertEqual(self.outbox(), [DELIVERED_M1])
                self.home.down = False
                self.flush()
                self.assertEqual((self.home.sent, self.outbox()), ([DELIVERED_M1], []))

    def test_a_delivered_receipt_that_still_waits_is_not_queued_twice(self) -> None:
        self.deliver(chat("m1"))
        self.home.down = True
        self.inbox("B")
        self.assertEqual(self.inbox("C").delivered, ())
        self.assertEqual(len(self.names(self.seat.outbox)), 1)
        self.home.down = False
        self.flush()
        self.assertEqual(self.home.sent, [DELIVERED_M1])

    def test_delivered_is_never_asserted_after_read(self) -> None:
        self.deliver(chat("m1"))
        mark_read(self.seat, self.journal, ["m1"], NOW)
        self.flush()
        self.assertEqual(self.inbox("B").delivered, ())
        self.assertEqual([item["state"] for item in self.home.sent], ["read"])

    def test_a_home_that_is_down_still_lists_what_the_seat_holds(self) -> None:
        self.deliver(chat("m1"))
        self.home.down = True
        result = self.inbox("B")
        self.assertEqual(([entry.msg_id for entry in result.entries], result.flush.reachable), (["m1"], False))
        self.assertEqual(self.home.fetches, 1)

    def test_only_receipts_ever_wait_in_the_stage_one_outbox(self) -> None:
        self.home.inbound = [chat("m1"), chat("m2")]
        self.home.failing = {KIND_RECEIPT, KIND_REPLY, KIND_MAIL_ACK}
        self.inbox("C")
        mark_read(self.seat, self.journal, ["m1"], NOW)
        self.say("m2", "c1")
        self.ack()
        self.assertEqual(
            [(item["kind"], item["id"]) for item in self.outbox()],
            [("receipt", "receipt-delivered-m1"), ("receipt", "receipt-delivered-m2"), ("receipt", "receipt-read-m1")],
        )
        self.assertEqual(len(self.names(self.seat.outbox)), 3)
        self.assertEqual([item["kind"] for item in self.queued()], [KIND_REPLY, KIND_MAIL_ACK])

    def test_a_crash_while_spooling_a_pulled_chat_shows_no_torn_message(self) -> None:
        for point in ("publish:created", "publish:written", "publish:file-fsynced"):
            with self.subTest(point=point):
                self.fresh_seat()
                self.home.inbound = [chat("m1")]
                self.use_fault(CrashAt(point))
                with self.assertRaises(SimulatedCrash):
                    self.inbox("B")
                self.use_fault()
                self.assertEqual((self.spool_ids(), self.seat.list_spool().invalid, self.outbox()), ([], 0, []))
                self.assertEqual(self.inbox("B").delivered, ("m1",))
                self.assertEqual((self.spool_ids(), self.home.sent), (["m1"], [DELIVERED_M1]))

    def test_a_crash_after_a_pulled_chat_is_spooled_keeps_it_and_its_receipt_follows(self) -> None:
        for skip in (0, 1):
            with self.subTest(skip=skip):
                self.fresh_seat()
                self.home.inbound = [chat("m1")]
                self.use_fault(CrashAt("publish:dir-fsynced", skip))
                with self.assertRaises(SimulatedCrash):
                    self.inbox("B")
                self.use_fault()
                self.assertEqual(self.spool_ids(), ["m1"])
                self.inbox("B")
                self.assertEqual((self.spool_ids(), len(self.names(self.seat.spool))), (["m1"], 1))
                self.assertEqual((self.home.sent, self.outbox()), ([DELIVERED_M1], []))


class AckTest(ReceiptCase):
    def test_ack_queues_and_sends_a_bot_mail_acknowledgement(self) -> None:
        ack_id = self.ack()
        self.assertRegex(ack_id, r"^mail-ack-[0-9a-f]{32}$")
        self.assertEqual(
            self.home.sent,
            [
                {
                    "at_unix": NOW,
                    "format": "mail-ack/1",
                    "id": ack_id,
                    "kind": "mail_ack",
                    "mail_id": MAIL_ID,
                    "seat_id": SEAT,
                }
            ],
        )
        self.assertEqual((self.queued(), self.names(self.seat.outbox)), ([], []))

    def test_ack_never_clears_owed_or_touches_the_journal(self) -> None:
        self.offered(chat("m1"))
        before = self.lines()
        self.ack()
        self.assertEqual((self.owed(), self.spool_ids(), self.lines()), (["m1"], ["m1"], before))
        self.assertEqual(self.lines(ANSWER) + self.lines(READ) + self.lines(DONE), [])

    def test_ack_refuses_a_captain_chat_or_notice_id(self) -> None:
        self.deliver(chat("m1"), notice("n1"))
        for msg_id in ("m1", "n1"):
            with self.subTest(msg_id=msg_id), self.assertRaisesRegex(ReceiptError, "is a seat message, not bot mail"):
                self.ack(msg_id)
        self.assertEqual((self.home.sent, self.queued(), self.names(self.seat.outbox)), ([], [], []))
        self.assertEqual((self.owed(), self.lines()), (["m1"], []))

    def test_ack_refuses_a_malformed_mail_id(self) -> None:
        for mail_id in ("", "two words", "line\nbreak", "tab\tbed", "nul\x00", "del\x7f", "m" * 999):
            with self.subTest(mail_id=mail_id[:20]), self.assertRaisesRegex(ReceiptError, "one token without spaces"):
                self.ack(mail_id)
        self.assertEqual((self.home.sent, self.queued()), ([], []))
        self.assertEqual(self.home.sent_kinds(KIND_MAIL_ACK), [])
        self.ack("m" * 998)
        self.assertEqual(len(self.home.sent_kinds(KIND_MAIL_ACK)), 1)

    def test_the_same_mail_id_always_names_the_same_acknowledgement(self) -> None:
        self.home.down = True
        first, again, other = self.ack(), self.ack(), self.ack(MAIL_ID.replace("bot-b", "bot-c"))
        self.assertEqual(first, again)
        self.assertNotEqual(first, other)
        self.assertEqual([item["id"] for item in self.queued(KIND_MAIL_ACK)], [first, other])
        self.assertEqual(len(self.names(self.seat.queue)), 2)
        self.home.down = False
        self.assertEqual(self.flush().sent, (first, other))
        self.assertEqual([item["mail_id"] for item in self.home.sent], [MAIL_ID, MAIL_ID.replace("bot-b", "bot-c")])

    def test_a_refused_acknowledgement_is_reported_and_set_aside(self) -> None:
        self.home.refusing = {KIND_MAIL_ACK}
        with self.assertRaisesRegex(ReceiptError, r"refused this acknowledgement .*kept under refused/"):
            self.ack()
        self.assertEqual((self.home.sent, self.queued()), ([], []))
        self.assertEqual([item["mail_id"] for item in self.refused()], [MAIL_ID])
        self.home.refusing = set()
        self.assertEqual(self.flush().sent, ())

    def test_an_acknowledgement_another_pass_refused_first_is_reported(self) -> None:
        self.home.refusing = {KIND_MAIL_ACK}
        self.use_fault(PassAt("publish:dir-fsynced", self.flush))
        with self.assertRaisesRegex(
            ReceiptError, r"refused this acknowledgement \(on an earlier delivery pass\).*kept under refused/"
        ):
            self.ack()
        self.assertEqual((self.home.sent, self.queued()), ([], []))
        self.assertEqual([item["mail_id"] for item in self.refused()], [MAIL_ID])

    def test_an_acknowledgement_refused_long_ago_does_not_fail_the_one_sent_now(self) -> None:
        self.home.refusing = {KIND_MAIL_ACK}
        with self.assertRaises(ReceiptError):
            self.ack()
        self.home.refusing = set()
        ack_id = self.ack()
        self.assertEqual(([item["id"] for item in self.home.sent], self.queued()), ([ack_id], []))

    def test_an_acknowledgement_refused_after_it_was_queued_is_reported_by_the_flush(self) -> None:
        self.home.down = True
        ack_id = self.ack()
        self.home.down = False
        self.home.refusing = {KIND_MAIL_ACK}
        refused = self.inbox().flush
        self.assertEqual((refused.refused, refused.pending), ((ack_id,), 0))
        self.assertEqual((self.queued(), self.refused_ids()), ([], [ack_id]))

    def test_a_deferred_acknowledgement_waits_and_is_sent_later(self) -> None:
        self.home.deferring = {KIND_MAIL_ACK}
        ack_id = self.ack()
        self.assertEqual(([item["id"] for item in self.queued()], self.refused()), ([ack_id], []))
        self.home.deferring = set()
        self.assertEqual(self.flush().sent, (ack_id,))

    def test_a_crash_while_queueing_an_acknowledgement_heals_on_the_next_ack(self) -> None:
        for point in (
            "publish:created",
            "publish:file-fsynced",
            "publish:renamed",
            "home:send:applied",
            "remove:before",
        ):
            with self.subTest(point=point):
                self.fresh_seat()
                self.use_fault(CrashAt(point))
                with self.assertRaises(SimulatedCrash):
                    self.ack()
                self.use_fault()
                ack_id = self.ack()
                self.assertEqual({item["id"] for item in self.home.sent}, {ack_id})
                self.assertEqual((self.queued(), self.names(self.seat.outbox), self.lines()), ([], [], []))


class CommandTest(ReceiptCase):
    def test_a_reply_queued_then_refused_never_loses_the_captain_message(self) -> None:
        self.deliver(chat("m1"))
        self.home.down = True
        queued = self.qd("reply", "--to", "m1", "--client-id", "c1", "hi")
        self.assertEqual((queued.code, queued.out), (0, {"answers": ["m1"], "client_id": "c1", "flushed": False}))
        self.home.down = False
        self.home.refusing = {KIND_REPLY}
        listing = self.qd("inbox")
        self.assertEqual(listing.code, 0)
        self.assertEqual(listing.out["outbox"], {"pending": 0, "reachable": True, "refused": ["reply-c1"], "sent": []})
        items = listing.out["items"]
        assert isinstance(items, list)
        self.assertEqual([item["msg_id"] for item in items], ["m1"])
        self.assertEqual(self.qd("owed").out, {"owed": ["m1"]})
        read = self.qd("read", "m1")
        self.assertEqual((read.code, read.out["read"], read.out["missing"]), (0, ["m1"], []))
        self.assertEqual(self.qd("owed").out, {"owed": ["m1"]})
        self.assertEqual((self.lines(ANSWER), self.lines(REPLY), self.refused_ids()), ([], [], ["reply-c1"]))

    def test_inbox_takes_its_tier_from_the_flag_and_refuses_an_unknown_one(self) -> None:
        self.home.inbound = [chat("m1")]
        listed = self.qd("inbox")
        self.assertEqual((listed.code, listed.out["pull"], listed.out["items"], self.home.fetches), (0, False, [], 0))
        pulled = self.qd("inbox", "--tier", "B")
        self.assertEqual((pulled.code, pulled.out["pull"], pulled.out["delivered"]), (0, True, ["m1"]))
        unknown = self.qd("inbox", "--tier", "D")
        self.assertEqual((unknown.code, unknown.out), (2, {}))

    def test_ack_exits_zero_with_the_id_when_the_home_accepts(self) -> None:
        ran = self.qd("ack", MAIL_ID)
        self.assertEqual(ran.code, 0)
        self.assertEqual(ran.out, {"ack_id": self.home.sent[0]["id"]})

    def test_a_refused_ack_exits_two_and_prints_no_id(self) -> None:
        self.home.refusing = {KIND_MAIL_ACK}
        ran = self.qd("ack", MAIL_ID)
        self.assertEqual((ran.code, ran.out), (2, {}))
        self.assertIn("the home store refused this acknowledgement", ran.err)

    def test_ack_of_a_seat_message_exits_two(self) -> None:
        self.deliver(chat("m1"))
        ran = self.qd("ack", "m1")
        self.assertEqual((ran.code, ran.out, self.home.sent), (2, {}, []))
        self.assertIn("qd reply --to", ran.err)

    def test_ack_without_a_home_that_takes_it_exits_two_and_queues_nothing(self) -> None:
        bridge = self.bridge_dir()
        for home in ((), ("--home-dir", str(bridge))):
            with self.subTest(home=home):
                ran = self.qd_without_the_fake_home("ack", *home, MAIL_ID)
                self.assertEqual((ran.code, ran.out), (2, {}))
                self.assertIn("qd ack needs a home store that takes it", ran.err)
        self.assertEqual((self.queued(), self.names(self.seat.outbox), os.listdir(bridge / "from-seat")), ([], [], []))


if __name__ == "__main__":
    unittest.main()
