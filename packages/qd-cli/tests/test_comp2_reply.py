import contextlib
import json
import os
import pathlib
import stat
import subprocess
import sys
import time
import unittest
from collections.abc import Iterator
from unittest import mock

sys.path[:0] = [str(pathlib.Path(__file__).resolve().parent), str(pathlib.Path(__file__).resolve().parents[1])]

from comp2_support import (
    MP4,
    NOW,
    PAGE,
    PNG,
    SEAT,
    WEBM,
    CrashAt,
    PassAt,
    Recorder,
    SeatCase,
    SimulatedCrash,
    chat,
    notice,
    promptly,
)

import chaos
from qd_cli import media
from qd_cli.delivery import flush_outbox
from qd_cli.envelope import KIND_REPLY, STATE_READ, receipt_envelope, reply_digest
from qd_cli.fsutil import sha256_hex
from qd_cli.home import StoredMedia
from qd_cli.journal import ANSWER, DONE, READ, REPLY
from qd_cli.procinfo import Owner
from qd_cli.reply import mark_read
from qd_cli.reply_cmd import MAX_ENVELOPE_BYTES, ReplyError, ReplyRequest, ReplyResult, mermaid_problems, reply
from qd_cli.seat_dir import SeatDir, SeatError
from qd_cli.sendq import FlushResult, flush
from qd_cli.waiter import Arm, Waiter
from qd_cli.wire import MAX_ANSWERS, MAX_ATTACHMENTS, MAX_BODY_CHARS, MAX_NAME_CHARS, MAX_QUOTE_CHARS

DIGEST = reply_digest("On it.", SEAT)
REPLY_LINE = f"reply 0 c1 {DIGEST}"
OFFER_M1 = '{"id":"m1","kind":"captain_chat"'
DIAGRAM = "Here is the flow.\n\n```mermaid\nflowchart TD\n  A[Ask] --> B{Decide}\n```\n"
HANDLER = "click handler or script"
SETTLE_POINTS = {
    "publish:dir-fsynced",
    "home:send:applied",
    "journal:reply:fsynced",
    "journal:answer:fsynced",
    "remove:unlinked",
}


def offered_text(answer: dict[str, object]) -> str:
    steps = answer.get("injectSteps", [])
    return "\n".join(step["systemMessage"]["systemMessage"] for step in steps) if isinstance(steps, list) else ""


class WatchedSeat(SeatDir):
    locked = False

    @contextlib.contextmanager
    def mutex(self, wait_s: float | None = None) -> Iterator[None]:
        with super().mutex(wait_s):
            before, self.locked = self.locked, True
            try:
                yield
            finally:
                self.locked = before


class ReplyCase(SeatCase):
    def send(self, request: ReplyRequest) -> ReplyResult:
        return reply(self.seat, self.journal, self.home, request, NOW)

    def say(self, body: str = "On it.", to: tuple[str, ...] | None = None, client_id: str | None = None) -> ReplyResult:
        return self.send(ReplyRequest(body=body, to=to, client_id=client_id))

    def flush(self) -> FlushResult:
        return flush(self.seat, self.journal, self.home)

    def refusal(self, request: ReplyRequest) -> str:
        try:
            self.send(request)
        except ReplyError as error:
            return str(error)
        return ""

    def queue_while_down(self, client_id: str = "c1", to: tuple[str, ...] | None = None) -> ReplyResult:
        self.home.down = True
        result = self.say(to=to, client_id=client_id)
        self.home.down = False
        return result


class AnswersTest(ReplyCase):
    def test_no_offered_message_sends_empty_answers(self) -> None:
        self.deliver(chat("m1"))
        result = self.say(client_id="c1")
        self.assertEqual(result.answers, ())
        self.assertEqual(self.home.sent_kinds(KIND_REPLY)[0]["answers"], [])
        self.assertEqual((self.lines(ANSWER), self.lines(REPLY)), ([], [REPLY_LINE]))
        self.assertEqual(self.owed(), ["m1"])

    def test_exactly_one_offered_message_is_answered(self) -> None:
        self.offered(chat("m1"))
        result = self.say(client_id="c1")
        self.assertEqual((result.answers, result.flushed), (("m1",), True))
        self.assertEqual(self.home.sent_kinds(KIND_REPLY)[0]["answers"], ["m1"])
        self.assertEqual(self.lines(ANSWER), ["answer 0 m1 c1"])
        self.assertEqual((self.owed(), self.spool_ids()), ([], []))

    def test_two_offered_messages_send_empty_answers_and_stay_owed(self) -> None:
        self.offered(chat("m1"), chat("m2"))
        result = self.say()
        self.assertEqual((result.answers, result.candidates), ((), ("m1", "m2")))
        self.assertEqual(self.home.sent_kinds(KIND_REPLY)[0]["answers"], [])
        self.assertEqual(self.owed(), ["m1", "m2"])

    def test_require_target_refuses_an_ambiguous_reply_and_saves_nothing(self) -> None:
        self.offered(chat("m1"), chat("m2"))
        with self.assertRaisesRegex(ReplyError, "2 unanswered Captain messages"):
            self.send(ReplyRequest(body="On it.", require_target=True))
        self.assertEqual((self.queued(), self.home.sent, self.lines(REPLY)), ([], [], []))
        self.assertEqual(self.owed(), ["m1", "m2"])

    def test_require_target_refuses_when_nothing_was_offered(self) -> None:
        self.deliver(chat("m1"))
        with self.assertRaisesRegex(ReplyError, "0 unanswered Captain messages"):
            self.send(ReplyRequest(body="On it.", require_target=True))
        self.assertEqual((self.queued(), self.home.sent), ([], []))

    def test_require_target_passes_with_one_candidate_or_a_named_target(self) -> None:
        self.offered(chat("m1"), chat("m2"))
        named = self.send(ReplyRequest(body="On it.", to=("m2",), require_target=True))
        alone = self.send(ReplyRequest(body="On it.", require_target=True))
        self.assertEqual((named.answers, alone.answers, self.owed()), (("m2",), ("m1",), []))

    def test_replying_to_the_first_message_never_clears_the_second(self) -> None:
        self.offered(chat("m1"), chat("m2"))
        result = self.say(to=("m1",), client_id="c1")
        self.assertEqual(result.answers, ("m1",))
        self.assertEqual((self.owed(), self.spool_ids()), (["m2"], ["m2"]))
        self.assertEqual(self.lines(ANSWER), ["answer 0 m1 c1"])

    def test_one_message_offered_by_two_invocations_is_still_one_candidate(self) -> None:
        self.deliver(chat("m1"))
        self.open_turn()
        self.offer("m1", inv="i1")
        self.offer("m1", inv="i2")
        self.assertEqual(self.say().answers, ("m1",))
        self.assertEqual(self.owed(), [])

    def test_messages_offered_across_invocations_of_one_turn_are_ambiguous(self) -> None:
        self.deliver(chat("m1"), chat("m2"))
        self.open_turn()
        self.offer("m1", inv="i1")
        self.offer("m2", inv="i2")
        self.assertEqual(self.say().answers, ())
        self.assertEqual(self.owed(), ["m1", "m2"])

    def test_second_reply_in_a_turn_targets_the_one_message_left(self) -> None:
        self.offered(chat("m1"), chat("m2"))
        self.say(to=("m1",))
        self.assertEqual(self.say().answers, ("m2",))
        self.assertEqual(self.owed(), [])

    def test_offers_from_a_closed_turn_do_not_count(self) -> None:
        self.offered(chat("m1"))
        self.close_turn()
        self.assertEqual(self.say().answers, ())
        self.assertEqual(self.owed(), ["m1"])

    def test_offers_from_an_older_generation_do_not_count(self) -> None:
        self.offered(chat("m1"))
        self.seat.bump_gen()
        self.assertEqual(self.say().answers, ())
        self.open_turn("t2")
        self.offer("m1", turn="t2")
        self.assertEqual(self.say(client_id="c2").answers, ("m1",))
        self.assertEqual(self.lines(ANSWER), ["answer 1 m1 c2"])

    def test_a_fleet_notice_offered_beside_one_chat_does_not_make_it_ambiguous(self) -> None:
        self.offered(chat("m1"), notice("n1"))
        result = self.say()
        self.assertEqual(result.answers, ("m1",))
        self.assertEqual((self.spool_ids(), self.lines(DONE)), (["n1"], []))

    def test_explicit_targets_are_recorded_exactly_in_order_without_repeats(self) -> None:
        self.offered(chat("m1"), chat("m2"), chat("m3"))
        result = self.say(to=("m3", "m1", "m3"), client_id="c1")
        self.assertEqual(result.answers, ("m3", "m1"))
        self.assertEqual(self.home.sent_kinds(KIND_REPLY)[0]["answers"], ["m3", "m1"])
        self.assertEqual(self.lines(ANSWER), ["answer 0 m3 c1", "answer 0 m1 c1"])
        self.assertEqual(self.owed(), ["m2"])

    def test_explicit_targets_need_no_open_turn(self) -> None:
        self.deliver(chat("m1"))
        self.assertEqual(self.say(to=("m1",)).answers, ("m1",))
        self.assertEqual(self.owed(), [])

    def test_a_fleet_notice_is_refused_in_answers(self) -> None:
        self.offered(chat("m1"), notice("n1"))
        with self.assertRaisesRegex(SeatError, "n1 is a fleet notice"):
            self.say(to=("m1", "n1"))
        self.assertEqual((self.queued(), self.home.sent, self.lines(ANSWER)), ([], [], []))
        self.assertEqual(self.owed(), ["m1"])

    def test_a_finished_fleet_notice_is_still_refused_in_answers(self) -> None:
        self.journal.append(DONE, 0, "n1")
        with self.assertRaisesRegex(SeatError, "n1 is a fleet notice"):
            self.say(to=("n1",))
        self.assertEqual(self.queued(), [])

    def test_an_unknown_id_is_refused_in_answers(self) -> None:
        self.deliver(chat("m1"))
        with self.assertRaisesRegex(SeatError, "unknown_chat_id: m9"):
            self.say(to=("m1", "m9"))
        self.assertEqual((self.queued(), self.home.sent, self.owed()), ([], [], ["m1"]))

    def test_an_answered_and_collected_message_can_be_named_again(self) -> None:
        self.offered(chat("m1"))
        self.say(to=("m1",), client_id="c1")
        self.assertEqual(self.spool_ids(), [])
        self.assertEqual(self.say("More detail.", to=("m1",), client_id="c2").answers, ("m1",))
        self.assertEqual(self.lines(ANSWER), ["answer 0 m1 c1", "answer 0 m1 c2"])

    def test_a_reply_answers_at_most_the_number_the_home_takes(self) -> None:
        ids = tuple(f"m{number}" for number in range(MAX_ANSWERS + 1))
        self.deliver(*(chat(msg_id) for msg_id in ids))
        with self.assertRaisesRegex(ReplyError, f"at most {MAX_ANSWERS} messages"):
            self.say(to=ids)
        self.assertEqual((self.queued(), self.home.sent), ([], []))
        self.assertEqual(len(self.say(to=ids[:MAX_ANSWERS]).answers), MAX_ANSWERS)


class HomeDecidesTest(ReplyCase):
    def test_a_reply_queued_while_the_home_is_down_leaves_the_message_owed(self) -> None:
        self.offered(chat("m1"))
        self.home.down = True
        result = self.say(client_id="c1")
        self.assertEqual((result.answers, result.flushed), (("m1",), False))
        self.assertEqual((self.lines(ANSWER), self.lines(REPLY)), ([], []))
        self.assertEqual((self.owed(), self.spool_ids()), (["m1"], ["m1"]))
        self.assertEqual([item["id"] for item in self.queued()], ["reply-c1"])
        self.assertEqual(self.home.sent, [])

    def test_the_answer_and_reply_lines_appear_only_after_the_home_accepts(self) -> None:
        self.offered(chat("m1"))
        self.queue_while_down()
        waiting = self.flush_while_down()
        self.assertEqual((waiting.sent, waiting.pending, waiting.reachable), ((), 1, False))
        self.assertEqual((self.lines(ANSWER), self.lines(REPLY)), ([], []))
        drained = self.flush()
        self.assertEqual((drained.sent, drained.refused, drained.pending), (("reply-c1",), (), 0))
        self.assertEqual((self.lines(REPLY), self.lines(ANSWER)), ([REPLY_LINE], ["answer 0 m1 c1"]))
        self.assertEqual((self.owed(), self.spool_ids(), self.queued()), ([], [], []))
        self.assertEqual(self.home.sent_kinds(KIND_REPLY)[0]["answers"], ["m1"])

    def flush_while_down(self) -> FlushResult:
        self.home.down = True
        result = self.flush()
        self.home.down = False
        return result

    def test_a_reply_refused_after_it_was_queued_journals_nothing_and_stays_owed(self) -> None:
        self.offered(chat("m1"))
        self.queue_while_down()
        self.home.refusing = {KIND_REPLY}
        refused = self.flush()
        self.assertEqual((refused.sent, refused.refused, refused.pending), ((), ("reply-c1",), 0))
        self.assertEqual(refused.refusal("reply-c1"), "the home store refused the item")
        self.assertEqual((self.lines(ANSWER), self.lines(REPLY)), ([], []))
        self.assertEqual((self.owed(), self.spool_ids()), (["m1"], ["m1"]))
        self.assertEqual((self.queued(), self.refused_ids()), ([], ["reply-c1"]))
        self.assertEqual(self.refused()[0]["answers"], ["m1"])

    def test_a_message_whose_reply_was_refused_can_still_be_read(self) -> None:
        self.offered(chat("m1"))
        self.queue_while_down()
        self.home.refusing = {KIND_REPLY}
        self.flush()
        self.assertEqual(mark_read(self.seat, self.journal, ["m1"], NOW), [])
        self.assertEqual(self.lines(READ), ["read 0 m1"])
        self.assertEqual([item["id"] for item in self.outbox()], ["receipt-read-m1"])
        self.assertEqual(self.owed(), ["m1"])

    def test_a_reply_refused_right_away_fails_loudly_and_answers_nothing(self) -> None:
        self.offered(chat("m1"))
        self.home.refusing = {KIND_REPLY}
        with self.assertRaisesRegex(ReplyError, r"the home store refused this reply .*kept under refused/"):
            self.say(client_id="c1")
        self.assertEqual((self.lines(ANSWER), self.lines(REPLY)), ([], []))
        self.assertEqual((self.owed(), self.spool_ids()), (["m1"], ["m1"]))
        self.assertEqual((self.queued(), self.refused_ids()), ([], ["reply-c1"]))

    def test_a_reply_another_pass_refused_first_fails_loudly_and_answers_nothing(self) -> None:
        self.offered(chat("m1"))
        self.home.refusing = {KIND_REPLY}
        self.use_fault(PassAt("publish:dir-fsynced", self.flush))
        with self.assertRaisesRegex(
            ReplyError, r"the home store refused this reply \(on an earlier delivery pass\).*kept under refused/"
        ):
            self.say(client_id="c1")
        self.assertEqual((self.lines(ANSWER), self.lines(REPLY), self.home.sent), ([], [], []))
        self.assertEqual((self.owed(), self.spool_ids()), (["m1"], ["m1"]))
        self.assertEqual((self.queued(), self.refused_ids()), ([], ["reply-c1"]))

    def test_a_reply_another_pass_delivered_first_is_reported_as_sent(self) -> None:
        self.offered(chat("m1"))
        self.use_fault(PassAt("publish:dir-fsynced", self.flush))
        result = self.say(client_id="c1")
        self.assertEqual((result.answers, result.flushed), (("m1",), True))
        self.assertEqual(
            ([item["id"] for item in self.home.sent], self.lines(ANSWER)), (["reply-c1"], ["answer 0 m1 c1"])
        )
        self.assertEqual((self.owed(), self.queued(), self.refused()), ([], [], []))

    def test_a_refused_reply_is_never_sent_again(self) -> None:
        self.offered(chat("m1"))
        self.queue_while_down()
        self.home.refusing = {KIND_REPLY}
        self.flush()
        self.home.refusing = set()
        again = self.flush()
        self.assertEqual((again.sent, again.refused, again.pending), ((), (), 0))
        self.assertEqual((self.home.sent, self.owed()), ([], ["m1"]))

    def test_a_deferred_reply_stays_queued_and_is_sent_later(self) -> None:
        self.offered(chat("m1"))
        self.home.deferring = {KIND_REPLY}
        result = self.say(client_id="c1")
        self.assertEqual((result.answers, result.flushed), (("m1",), False))
        self.assertEqual((self.lines(ANSWER), self.owed(), self.refused()), ([], ["m1"], []))
        waiting = self.flush()
        self.assertEqual((waiting.sent, waiting.refused, waiting.pending, waiting.reachable), ((), (), 1, True))
        self.home.deferring = set()
        self.assertEqual(self.flush().sent, ("reply-c1",))
        self.assertEqual((self.lines(ANSWER), self.owed()), (["answer 0 m1 c1"], []))

    def test_a_refusal_or_a_deferral_never_blocks_the_items_behind_it(self) -> None:
        self.deliver(chat("m1"), chat("m2"), chat("m3"))
        self.home.down = True
        for number in (1, 2, 3):
            self.say(to=(f"m{number}",), client_id=f"c{number}")
        self.home.down = False
        self.home.refusing, self.home.deferring = {"reply-c1"}, {"reply-c2"}
        mixed = self.flush()
        self.assertEqual((mixed.sent, mixed.refused, mixed.pending), (("reply-c3",), ("reply-c1",), 1))
        self.assertTrue(mixed.reachable)
        self.assertEqual((self.lines(ANSWER), self.owed()), (["answer 0 m3 c3"], ["m1", "m2"]))
        self.assertEqual([item["id"] for item in self.queued()], ["reply-c2"])

    def test_a_home_that_goes_down_mid_flush_stops_and_keeps_the_rest(self) -> None:
        self.deliver(chat("m1"), chat("m2"), chat("m3"))
        self.home.down = True
        for number in (1, 2, 3):
            self.say(to=(f"m{number}",), client_id=f"c{number}")
        self.home.down = False
        self.home.failing = {"reply-c2"}
        partial = self.flush()
        self.assertEqual((partial.sent, partial.refused, partial.pending), (("reply-c1",), (), 2))
        self.assertFalse(partial.reachable)
        self.assertEqual(self.home.calls, ["send:reply-c1"])
        self.assertEqual((self.lines(ANSWER), self.owed()), (["answer 0 m1 c1"], ["m2", "m3"]))
        self.assertEqual([item["id"] for item in self.queued()], ["reply-c2", "reply-c3"])
        self.assertEqual(self.refused(), [])

    def test_replies_are_sent_in_the_order_they_were_queued(self) -> None:
        self.deliver(chat("m1"), chat("m2"), chat("m3"))
        self.home.down = True
        for number in (2, 3, 1):
            self.say(to=(f"m{number}",), client_id=f"c{number}")
        self.home.down = False
        self.assertEqual(self.flush().sent, ("reply-c2", "reply-c3", "reply-c1"))

    def test_a_damaged_or_foreign_queue_file_is_never_sent_and_blocks_nothing(self) -> None:
        self.offered(chat("m1"))
        self.queue_while_down()
        queued = self.queued()[0]
        strays = {
            "1-1-0a0b0c0d.json": '{"id": "reply-c0"',
            "2-1-0a0b0c0d.json": json.dumps({**queued, "client_id": "c9", "id": "reply-c9", "seat_id": "bot-b"}),
            "3-1-0a0b0c0d.json": json.dumps({**queued, "id": "note-c8", "kind": "note"}),
            "4-1-0a0b0c0d.json": json.dumps([queued]),
        }
        for name, text in strays.items():
            (self.seat.queue / name).write_text(text, encoding="utf-8")
        drained = self.flush()
        self.assertEqual((drained.sent, drained.refused, drained.reachable), (("reply-c1",), (), True))
        self.assertEqual([item["id"] for item in self.home.sent], ["reply-c1"])
        self.assertEqual((self.lines(ANSWER), self.owed()), (["answer 0 m1 c1"], []))


class OutboxTest(ReplyCase):
    def test_a_reply_never_lands_in_the_stage_one_outbox(self) -> None:
        self.offered(chat("m1"), chat("m2"))
        self.queue_while_down("c1", ("m1",))
        self.assertEqual(self.names(self.seat.outbox), [])
        self.home.refusing = {"reply-c1"}
        self.flush()
        self.assertEqual(self.names(self.seat.outbox), [])
        self.say(to=("m2",), client_id="c2")
        self.assertEqual(self.names(self.seat.outbox), [])

    def test_a_refused_reply_is_invisible_to_whatever_reads_the_outbox(self) -> None:
        self.offered(chat("m1"))
        self.home.refusing = {KIND_REPLY}
        with self.assertRaises(ReplyError):
            self.say(client_id="c1")
        self.home.refusing = set()
        self.assertEqual((self.names(self.seat.outbox), self.seat.list_outbox().items), ([], ()))
        self.assertEqual(len(self.names(self.seat.refused)), 1)
        self.assertTrue(flush_outbox(self.seat, self.journal, self.home.send))
        self.assertEqual((self.home.sent, self.owed()), ([], ["m1"]))
        self.assertEqual((self.lines(ANSWER), self.lines(REPLY)), ([], []))

    def test_a_refused_receipt_is_set_aside_instead_of_looping(self) -> None:
        self.deliver(chat("m1"))
        mark_read(self.seat, self.journal, ["m1"], NOW)
        self.home.refusing = {"receipt"}
        self.flush()
        self.home.refusing = set()
        again = self.flush()
        self.assertEqual((again.sent, again.pending, self.home.sent), ((), 0, []))
        self.assertEqual((self.outbox(), self.refused_ids()), ([], ["receipt-read-m1"]))

    def test_a_receipt_that_cannot_be_sent_holds_the_replies_back(self) -> None:
        self.deliver(chat("m1"))
        mark_read(self.seat, self.journal, ["m1"], NOW)
        self.home.failing = {"receipt"}
        result = self.say(to=("m1",), client_id="c1")
        self.assertFalse(result.flushed)
        self.assertEqual((self.home.sent, self.lines(ANSWER), self.owed()), ([], [], ["m1"]))
        self.home.failing = set()
        drained = self.flush()
        self.assertEqual((drained.sent, drained.pending), (("reply-c1",), 0))
        self.assertEqual(self.home.calls, ["send:receipt-read-m1", "send:reply-c1"])


class NextSessionTest(ReplyCase):
    def answer_in_a_session(self) -> None:
        self.deliver(chat("m1"))
        self.world.session_start()
        self.assertIn(OFFER_M1, offered_text(self.world.pre()))
        self.assertEqual(self.queue_while_down().answers, ("m1",))

    def next_session(self) -> str:
        self.world.restart_runtime()
        self.world.session_start()
        return offered_text(self.world.pre())

    def test_a_message_whose_reply_was_refused_is_offered_again(self) -> None:
        self.answer_in_a_session()
        self.home.refusing = {KIND_REPLY}
        self.assertEqual(self.flush().refused, ("reply-c1",))
        self.assertIn(OFFER_M1, self.next_session())

    def test_a_message_whose_reply_still_waits_is_offered_again(self) -> None:
        self.answer_in_a_session()
        self.assertIn(OFFER_M1, self.next_session())

    def test_a_message_whose_reply_the_home_accepted_is_not_offered_again(self) -> None:
        self.answer_in_a_session()
        self.assertEqual(self.flush().sent, ("reply-c1",))
        self.assertNotIn('"id":"m1"', self.next_session())


class ClientIdTest(ReplyCase):
    def test_the_client_id_defaults_to_a_fresh_one_the_home_accepts(self) -> None:
        first, second = self.say(), self.say()
        self.assertRegex(first.client_id, r"^c-[0-9a-f]{16}$")
        self.assertNotEqual(first.client_id, second.client_id)

    def test_the_same_words_under_a_queued_client_id_save_one_reply(self) -> None:
        self.offered(chat("m1"))
        self.home.down = True
        first, again = self.say(client_id="c1"), self.say(client_id="c1")
        self.assertEqual((first.answers, again.answers, again.flushed), (("m1",), ("m1",), False))
        self.assertEqual(len(self.names(self.seat.queue)), 1)
        self.home.down = False
        self.assertEqual(self.say(client_id="c1").flushed, True)
        self.assertEqual([item["id"] for item in self.home.sent], ["reply-c1"])
        self.assertEqual((self.lines(REPLY), self.lines(ANSWER)), ([REPLY_LINE], ["answer 0 m1 c1"]))

    def test_the_same_words_under_a_delivered_client_id_send_nothing_new(self) -> None:
        self.offered(chat("m1"))
        self.say(client_id="c1")
        again = self.say(client_id="c1")
        named = self.say(to=("m1",), client_id="c1")
        self.assertEqual((again.answers, named.answers), (("m1",), ("m1",)))
        self.assertEqual([item["id"] for item in self.home.sent], ["reply-c1"])
        self.assertEqual((self.lines(REPLY), self.lines(ANSWER)), ([REPLY_LINE], ["answer 0 m1 c1"]))

    def test_other_words_under_a_queued_client_id_are_refused(self) -> None:
        self.home.down = True
        self.say("First words.", client_id="c1")
        with self.assertRaisesRegex(ReplyError, "already names a different unsent reply"):
            self.say("Other words.", client_id="c1")
        self.assertEqual([item["body"] for item in self.queued(KIND_REPLY)], ["First words."])

    def test_other_targets_under_a_queued_client_id_are_refused(self) -> None:
        self.deliver(chat("m1"), chat("m2"))
        self.home.down = True
        self.say(to=("m1",), client_id="c1")
        with self.assertRaisesRegex(ReplyError, "already names a different unsent reply"):
            self.say(to=("m2",), client_id="c1")
        self.assertEqual([item["answers"] for item in self.queued(KIND_REPLY)], [["m1"]])

    def test_other_words_under_a_delivered_client_id_are_refused(self) -> None:
        self.offered(chat("m1"), chat("m2"))
        self.say(to=("m1",), client_id="c1")
        with self.assertRaisesRegex(SeatError, "client_id_conflict"):
            self.say("Other words.", to=("m2",), client_id="c1")
        with self.assertRaisesRegex(SeatError, "client_id_conflict"):
            self.say(to=("m2",), client_id="c1")
        self.assertEqual([item["body"] for item in self.home.sent], ["On it."])
        self.assertEqual((self.queued(), self.owed()), ([], ["m2"]))

    def test_a_refused_client_id_stays_visible_when_it_is_used_again(self) -> None:
        self.offered(chat("m1"), chat("m2"))
        self.queue_while_down("c1", ("m1",))
        self.home.refusing = {KIND_REPLY}
        self.flush()
        self.home.refusing = set()
        result = self.say("Answer two.", to=("m2",), client_id="c1")
        self.assertEqual((result.answers, result.flushed), (("m2",), True))
        self.assertEqual(self.lines(ANSWER), ["answer 0 m2 c1"])
        self.assertEqual(self.owed(), ["m1"])
        self.assertEqual([(item["id"], item["answers"]) for item in self.refused()], [("reply-c1", ["m1"])])

    def test_the_same_words_can_be_sent_again_after_a_refusal(self) -> None:
        self.offered(chat("m1"))
        self.home.refusing = {KIND_REPLY}
        with self.assertRaises(ReplyError):
            self.say(client_id="c1")
        self.home.refusing = set()
        result = self.say(client_id="c1")
        self.assertEqual((result.answers, result.flushed), (("m1",), True))
        self.assertEqual((self.lines(ANSWER), self.owed()), (["answer 0 m1 c1"], []))
        self.assertEqual(self.refused_ids(), ["reply-c1"])

    def test_client_ids_the_hosted_home_would_drop_are_refused(self) -> None:
        self.offered(chat("m1"))
        for client_id in ("c.1", "turn:1@bot-a", "c" * 81, "has space", "c\n1", "caf\u00e9", "c_1", "-c1"):
            with self.subTest(client_id=client_id), self.assertRaisesRegex(ReplyError, "client id must be 1 to 80"):
                self.say(client_id=client_id)
        self.assertEqual((self.queued(), self.home.sent, self.owed()), ([], [], ["m1"]))
        longest = "C-1-" + "c" * 76
        self.assertEqual(self.say(client_id=longest).answers, ("m1",))
        self.assertEqual((self.lines(ANSWER), self.owed()), ([f"answer 0 m1 {longest}"], []))


class CrashSafetyTest(ReplyCase):
    def arrange(self, to: tuple[str, ...] | None) -> ReplyRequest:
        self.offered(chat("m1"))
        return ReplyRequest(body="On it.", to=to, client_id="c1", attachments=(self.attachment("shot.png", PNG),))

    def write_points(self, to: tuple[str, ...] | None) -> list[str]:
        recorder = Recorder()
        request = self.arrange(to)
        self.use_fault(recorder)
        self.send(request)
        self.assertLessEqual(SETTLE_POINTS, set(recorder.seen))
        return recorder.seen

    def crash_everywhere(self, to: tuple[str, ...] | None) -> None:
        for index, point in enumerate(self.write_points(to)):
            with self.subTest(index=index, point=point):
                self.fresh_seat()
                request = self.arrange(to)
                self.use_fault(chaos.crash_at(index))
                with self.assertRaises(SimulatedCrash):
                    self.send(request)
                self.use_fault()
                if self.lines(ANSWER) or self.lines(REPLY):
                    self.assertEqual([item["id"] for item in self.home.sent], ["reply-c1"])
                self.assertEqual(self.names(self.seat.outbox), [])
                healed = self.send(request)
                self.assertEqual((healed.answers, healed.flushed), (("m1",), True))
                self.assertEqual((self.lines(REPLY), self.lines(ANSWER)), ([REPLY_LINE], ["answer 0 m1 c1"]))
                self.assertEqual((self.owed(), self.spool_ids(), self.queued()), ([], [], []))
                self.assertEqual({item["id"] for item in self.home.sent}, {"reply-c1"})
                self.assertEqual({data for _, data in self.home.media}, {PNG})
                self.assertEqual([name for name in self.leftovers() if name.endswith(media.BLOB_SUFFIX)], [])
                self.assertEqual((self.names(self.seat.outbox), self.refused()), ([], []))

    def test_a_crash_at_any_write_point_heals_when_the_reply_is_sent_again(self) -> None:
        self.crash_everywhere(None)

    def test_a_crash_at_any_write_point_heals_when_the_named_reply_is_sent_again(self) -> None:
        self.crash_everywhere(("m1",))

    def test_a_crash_at_any_write_point_heals_on_the_next_flush(self) -> None:
        for index, point in enumerate(self.write_points(None)):
            with self.subTest(index=index, point=point):
                self.fresh_seat()
                request = self.arrange(None)
                self.use_fault(chaos.crash_at(index))
                with self.assertRaises(SimulatedCrash):
                    self.send(request)
                self.use_fault()
                saved = bool(self.queued()) or bool(self.lines(ANSWER))
                self.flush()
                expected = (["answer 0 m1 c1"], []) if saved else ([], ["m1"])
                self.assertEqual((self.lines(ANSWER), self.owed()), expected)
                self.assertEqual(len(self.home.sent_kinds(KIND_REPLY)) > 0, saved)
                self.assertEqual((self.queued(), self.names(self.seat.outbox)), ([], []))
                self.assertEqual([name for name in self.leftovers() if name.endswith(media.BLOB_SUFFIX)], [])

    def test_the_queue_commit_precedes_the_send_and_the_send_precedes_the_journal(self) -> None:
        seen = self.write_points(None)
        order = [
            seen.index("publish:dir-fsynced"),
            seen.index("home:media:stored"),
            seen.index("home:send:applied"),
            seen.index("journal:reply:before"),
            seen.index("journal:answer:before"),
            seen.index("remove:before"),
        ]
        self.assertEqual(order, sorted(order))

    def test_a_crash_before_the_queue_commit_clears_no_debt(self) -> None:
        for point in ("publish:created", "publish:written", "publish:file-fsynced"):
            with self.subTest(point=point):
                self.fresh_seat()
                self.offered(chat("m1"))
                self.use_fault(CrashAt(point))
                with self.assertRaises(SimulatedCrash):
                    self.say(client_id="c1")
                self.use_fault()
                self.assertEqual((self.queued(), self.home.sent, self.lines(ANSWER)), ([], [], []))
                self.assertEqual(self.owed(), ["m1"])

    def test_a_crash_after_the_queue_commit_keeps_the_reply_and_the_debt(self) -> None:
        for point in ("publish:renamed", "publish:dir-fsynced"):
            with self.subTest(point=point):
                self.fresh_seat()
                self.offered(chat("m1"))
                self.use_fault(CrashAt(point))
                with self.assertRaises(SimulatedCrash):
                    self.say(client_id="c1")
                self.use_fault()
                self.assertEqual([item["id"] for item in self.queued()], ["reply-c1"])
                self.assertEqual((self.home.sent, self.lines(ANSWER), self.owed()), ([], [], ["m1"]))

    def test_a_crash_after_the_home_accepted_is_healed_without_a_second_answer(self) -> None:
        for point in ("home:send:applied", "journal:reply:before", "journal:answer:before", "remove:before"):
            with self.subTest(point=point):
                self.fresh_seat()
                self.offered(chat("m1"))
                self.use_fault(CrashAt(point))
                with self.assertRaises(SimulatedCrash):
                    self.say(client_id="c1")
                self.use_fault()
                self.assertEqual(len(self.home.sent), 1)
                self.assertEqual(self.flush().sent, ("reply-c1",))
                self.assertEqual((self.lines(REPLY), self.lines(ANSWER)), ([REPLY_LINE], ["answer 0 m1 c1"]))
                self.assertEqual((self.owed(), self.queued()), ([], []))


class EnvelopeTest(ReplyCase):
    def test_a_plain_reply_has_exactly_the_chat_reply_keys(self) -> None:
        self.offered(chat("m1"))
        self.say("On it.  \n", client_id="c1")
        self.assertEqual(
            self.home.sent,
            [
                {
                    "answers": ["m1"],
                    "at_unix": NOW,
                    "body": "On it.",
                    "client_id": "c1",
                    "format": "chat-reply/1",
                    "gen": 0,
                    "id": "reply-c1",
                    "kind": "reply",
                    "seat_id": SEAT,
                }
            ],
        )

    def test_the_queue_file_is_private_and_atomically_named(self) -> None:
        self.queue_while_down()
        names = self.names(self.seat.queue)
        self.assertEqual(len(names), 1)
        self.assertRegex(names[0], r"^\d+-\d+-[0-9a-f]{8}\.json$")
        self.assertEqual(stat.S_IMODE((self.seat.queue / names[0]).stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.seat.queue.stat().st_mode), 0o700)

    def test_the_refused_folder_is_private(self) -> None:
        self.home.refusing = {KIND_REPLY}
        with self.assertRaises(ReplyError):
            self.say(client_id="c1")
        kept = self.seat.refused / self.names(self.seat.refused)[0]
        self.assertEqual(stat.S_IMODE(self.seat.refused.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(kept.stat().st_mode), 0o600)

    def test_an_empty_or_malformed_reply_is_refused(self) -> None:
        with self.assertRaisesRegex(ReplyError, "words or an attachment"):
            self.say("  \n")
        with self.assertRaisesRegex(ReplyError, "well-formed text"):
            self.say("half a pair \ud83d")
        self.assertEqual((self.queued(), self.home.sent), ([], []))

    def test_a_reply_longer_than_the_home_takes_is_refused_before_it_is_saved(self) -> None:
        with self.assertRaisesRegex(ReplyError, f"at most {MAX_BODY_CHARS} characters"):
            self.say("x" * (MAX_BODY_CHARS + 1))
        with self.assertRaisesRegex(ReplyError, "larger than"):
            self.say("x" * MAX_ENVELOPE_BYTES)
        self.assertEqual((self.queued(), self.home.sent, self.leftovers()), ([], [], []))


class QuoteTest(ReplyCase):
    def quote(self, msg_id: str, passage: str | None = None) -> object:
        self.send(ReplyRequest(body="Yes, that one.", quote_id=msg_id, quote_text=passage))
        return self.home.sent_kinds(KIND_REPLY)[-1]["quote"]

    def test_a_whole_message_quote_carries_its_id_and_words(self) -> None:
        self.deliver(chat("m1", "Check the door file."))
        self.assertEqual(self.quote("m1"), {"id": "m1", "text": "Check the door file."})

    def test_a_passage_quote_carries_only_the_passage(self) -> None:
        self.deliver(chat("m1", "Please check the door file before lunch."))
        self.assertEqual(self.quote("m1", "door file"), {"id": "m1", "text": "door file"})

    def test_a_quote_never_enters_answers(self) -> None:
        self.deliver(chat("m1", "Check the door file."))
        self.quote("m1")
        self.assertEqual((self.home.sent[-1]["answers"], self.owed(), self.lines(ANSWER)), ([], ["m1"], []))

    def test_a_fleet_notice_cannot_be_quoted(self) -> None:
        self.offered(notice("n1", "Decision needed for a42"))
        with self.assertRaisesRegex(ReplyError, "n1 is a fleet notice"):
            self.quote("n1", "a42")
        self.assertEqual((self.queued(), self.home.sent), ([], []))

    def test_words_that_are_not_in_the_message_are_refused(self) -> None:
        self.deliver(chat("m1", "Check the door file."))
        for passage in ("window", "check the door", "Check the door file.."):
            with self.subTest(passage=passage), self.assertRaisesRegex(ReplyError, "not in m1"):
                self.quote("m1", passage)
        self.assertEqual((self.queued(), self.home.sent), ([], []))

    def test_a_collected_message_needs_the_quoted_words(self) -> None:
        for passage in (None, ""):
            with self.subTest(passage=passage), self.assertRaisesRegex(ReplyError, "--quote-text"):
                self.quote("m0", passage)
        self.assertEqual(self.quote("m0", "old words"), {"id": "m0", "text": "old words"})

    def test_blank_overlong_or_malformed_quoted_words_are_refused(self) -> None:
        self.deliver(chat("m1", "x" * (MAX_QUOTE_CHARS + 1) + "   "))
        passages = {"blank": "   ", "empty": "", "overlong": "x" * (MAX_QUOTE_CHARS + 1), "whole": None}
        for name, passage in passages.items():
            with self.subTest(name=name), self.assertRaisesRegex(ReplyError, f"1 to {MAX_QUOTE_CHARS} characters"):
                self.quote("m1", passage)
        with self.assertRaisesRegex(ReplyError, f"1 to {MAX_QUOTE_CHARS} characters"):
            self.quote("m0", "half a pair \ud83d")
        self.assertEqual((self.queued(), self.home.sent), ([], []))
        self.assertEqual(self.quote("m1", "x" * MAX_QUOTE_CHARS), {"id": "m1", "text": "x" * MAX_QUOTE_CHARS})


class AttachmentTest(ReplyCase):
    def attach(self, name: str, data: bytes, client_id: str | None = None) -> ReplyResult:
        request = ReplyRequest(body="See the file.", attachments=(self.attachment(name, data),), client_id=client_id)
        return self.send(request)

    def sent_files(self) -> object:
        return self.home.sent_kinds(KIND_REPLY)[-1]["attachments"]

    def test_each_kind_of_file_is_staged_with_its_digest_and_type(self) -> None:
        cases = {
            "shot.png": (PNG, "image/png", "image"),
            "run.webm": (WEBM, "video/webm", "video"),
            "run.mp4": (MP4, "video/mp4", "video"),
            "proof.html": (PAGE, "text/html", "html"),
            "notes.txt": (b"plain notes\n", "text/plain", "file"),
            "blob.bin9": (b"\x00\x01\x02", "application/octet-stream", "file"),
            "untyped": (PNG, "image/png", "image"),
        }
        self.home.down = True
        for name, (data, mime, kind) in cases.items():
            with self.subTest(name=name):
                self.attach(name, data)
                staged = {"bytes": len(data), "kind": kind, "mime": mime, "name": name, "sha256": sha256_hex(data)}
                self.assertEqual(self.queued(KIND_REPLY)[-1]["attachments"], [staged])
                self.assertEqual(media.blob_path(self.seat.queue, sha256_hex(data)).read_bytes(), data)

    def test_the_sent_reply_carries_what_the_home_stored(self) -> None:
        cleaned = PNG[:-8]
        self.home.store = lambda _name, _data: StoredMedia(sha256_hex(cleaned), "image/jpeg", len(cleaned))
        self.attach("shot.png", PNG)
        stored = {"mime": "image/jpeg", "name": "shot.png", "sha256": sha256_hex(cleaned), "size": len(cleaned)}
        self.assertEqual(self.sent_files(), [stored])
        self.assertEqual(self.home.media, [("shot.png", PNG)])
        self.assertNotEqual(sha256_hex(cleaned), sha256_hex(PNG))

    def test_every_attachment_is_stored_in_order_before_the_reply_is_sent(self) -> None:
        sources = (self.attachment("shot.png", PNG), self.attachment("notes.txt", b"plain notes\n"))
        self.send(ReplyRequest(body="See the files.", attachments=sources, client_id="c1"))
        self.assertEqual(self.home.calls, ["media:shot.png", "media:notes.txt", "send:reply-c1"])
        self.assertEqual(
            self.sent_files(),
            [
                {"mime": "image/png", "name": "shot.png", "sha256": sha256_hex(PNG), "size": len(PNG)},
                {"mime": "text/plain", "name": "notes.txt", "sha256": sha256_hex(b"plain notes\n"), "size": 12},
            ],
        )
        self.assertEqual(self.names(self.seat.queue), [])

    def test_the_bytes_wait_privately_in_the_queue_while_the_home_is_down(self) -> None:
        self.home.down = True
        source = self.attachment("shot.png", PNG)
        self.send(ReplyRequest(body="See the file.", attachments=(source,), client_id="c1"))
        source.unlink()
        blob = media.blob_path(self.seat.queue, sha256_hex(PNG))
        self.assertEqual(blob.read_bytes(), PNG)
        self.assertEqual(stat.S_IMODE(blob.stat().st_mode), 0o600)
        self.assertEqual(self.names(self.seat.outbox), [])
        self.home.down = False
        self.assertEqual(self.flush().sent, ("reply-c1",))
        self.assertEqual(self.home.media, [("shot.png", PNG)])
        self.assertEqual(self.names(self.seat.queue), [])

    def test_the_bytes_are_dropped_when_the_home_refuses_the_reply(self) -> None:
        self.offered(chat("m1"))
        self.home.refusing = {KIND_REPLY}
        with self.assertRaises(ReplyError):
            self.attach("shot.png", PNG, "c1")
        self.assertEqual((self.names(self.seat.queue), self.refused_ids()), ([], ["reply-c1"]))
        self.assertEqual((self.lines(ANSWER), self.owed()), ([], ["m1"]))

    def test_a_picture_the_home_refuses_refuses_the_reply(self) -> None:
        self.offered(chat("m1"))
        self.home.refusing = {"shot.png"}
        with self.assertRaisesRegex(ReplyError, "the home store refused this reply"):
            self.attach("shot.png", PNG, "c1")
        self.assertEqual((self.home.sent, self.lines(ANSWER), self.owed()), ([], [], ["m1"]))
        self.assertEqual((self.names(self.seat.queue), self.refused_ids()), ([], ["reply-c1"]))

    def test_a_file_the_home_sets_aside_keeps_the_reply_and_its_bytes_queued(self) -> None:
        self.offered(chat("m1"))
        self.home.deferring = {"shot.png"}
        result = self.attach("shot.png", PNG, "c1")
        self.assertEqual((result.flushed, self.home.sent, self.lines(ANSWER), self.owed()), (False, [], [], ["m1"]))
        self.assertEqual(self.leftovers(), [f"{sha256_hex(PNG)}.blob"])
        self.home.deferring = set()
        self.assertEqual(self.flush().sent, ("reply-c1",))
        self.assertEqual((self.leftovers(), self.owed()), ([], []))

    def test_a_home_that_goes_down_between_the_bytes_and_the_reply_keeps_both(self) -> None:
        self.offered(chat("m1"))
        self.home.failing = {KIND_REPLY}
        result = self.attach("shot.png", PNG, "c1")
        self.assertEqual((result.flushed, self.home.calls), (False, ["media:shot.png"]))
        self.assertEqual((self.lines(ANSWER), self.owed()), ([], ["m1"]))
        self.assertEqual(self.leftovers(), [f"{sha256_hex(PNG)}.blob"])
        self.home.failing = set()
        self.assertEqual(self.flush().sent, ("reply-c1",))
        self.assertEqual(self.home.calls, ["media:shot.png", "media:shot.png", "send:reply-c1"])

    def test_bytes_shared_by_two_replies_stay_until_the_last_one_is_sent(self) -> None:
        self.home.down = True
        self.attach("shot.png", PNG, "c1")
        self.attach("shot.png", PNG, "c2")
        self.home.down = False
        self.home.failing = {"reply-c2"}
        self.assertEqual(self.flush().sent, ("reply-c1",))
        self.assertEqual(self.leftovers(), [f"{sha256_hex(PNG)}.blob"])
        self.home.failing = set()
        self.assertEqual(self.flush().sent, ("reply-c2",))
        self.assertEqual(self.names(self.seat.queue), [])

    def test_content_that_contradicts_its_extension_is_refused(self) -> None:
        for name, data in (("shot.png", b"not a picture"), ("run.webm", PNG), ("proof.html", PNG), ("shot.JPG", PNG)):
            with self.subTest(name=name), self.assertRaisesRegex(ReplyError, "the content is"):
                self.attach(name, data)
        self.assertEqual((self.queued(), self.names(self.seat.queue), self.home.media), ([], [], []))

    def test_a_missing_empty_or_oversized_file_is_refused(self) -> None:
        with self.assertRaisesRegex(ReplyError, "cannot be read"):
            self.send(ReplyRequest(body="See the file.", attachments=(self.tmp / "absent.png",)))
        with self.assertRaisesRegex(ReplyError, "the file is empty"):
            self.attach("empty.txt", b"")
        with mock.patch.object(media, "MAX_BYTES", 16), self.assertRaisesRegex(ReplyError, "larger than 16 bytes"):
            self.attach("shot.png", PNG)
        self.assertEqual((self.queued(), self.names(self.seat.queue), self.home.media), ([], [], []))

    def test_a_folder_a_fifo_or_a_symlink_is_refused_without_blocking(self) -> None:
        fifo, link = self.tmp / "pipe.png", self.tmp / "link.png"
        os.mkfifo(fifo)
        link.symlink_to(self.attachment("shot.png", PNG))
        for source in (self.tmp, fifo, link):
            with self.subTest(source=source.name):
                request = ReplyRequest(body="See the file.", attachments=(source,))
                self.assertIn("not a regular file", promptly(lambda request=request: self.refusal(request)))
        self.assertEqual((self.queued(), self.names(self.seat.queue), self.home.media), ([], [], []))

    def test_an_attachment_alone_is_a_reply(self) -> None:
        self.send(ReplyRequest(body="", attachments=(self.attachment("shot.png", PNG),)))
        self.assertEqual(self.home.sent_kinds(KIND_REPLY)[0]["body"], "")
        self.assertEqual(self.home.media, [("shot.png", PNG)])

    def test_more_attachments_than_the_home_takes_are_refused(self) -> None:
        sources = tuple(
            self.attachment(f"note-{number}.txt", b"plain notes\n") for number in range(MAX_ATTACHMENTS + 1)
        )
        with self.assertRaisesRegex(ReplyError, f"at most {MAX_ATTACHMENTS} attachments"):
            self.send(ReplyRequest(body="See the files.", attachments=sources))
        self.assertEqual((self.queued(), self.names(self.seat.queue)), ([], []))
        self.send(ReplyRequest(body="See the files.", attachments=sources[:MAX_ATTACHMENTS]))
        self.assertEqual(len(self.home.media), MAX_ATTACHMENTS)

    def test_the_file_is_read_before_the_seat_lock_is_taken(self) -> None:
        source = self.attachment("shot.png", PNG)
        seat = WatchedSeat(self.seat.path, SEAT)
        real_open = os.open
        locked: list[bool] = []

        def spy(path: object, *args: object, **kwargs: object) -> int:
            if str(path) == str(source):
                locked.append(seat.locked)
            return real_open(path, *args, **kwargs)

        with mock.patch.object(os, "open", spy):
            reply(seat, self.journal, self.home, ReplyRequest(body="See the file.", attachments=(source,)), NOW)
        self.assertEqual(locked, [False])
        self.assertEqual(self.home.media, [("shot.png", PNG)])

    def test_a_refused_call_leaves_no_bytes_behind(self) -> None:
        self.deliver(notice("n1"))
        self.home.down = True
        self.say("First words.", client_id="c1")
        source = self.attachment("shot.png", PNG)
        refusals: dict[str, tuple[type[Exception], ReplyRequest]] = {
            "already names a different unsent reply": (
                ReplyError,
                ReplyRequest(body="Other words.", client_id="c1", attachments=(source,)),
            ),
            "larger than": (ReplyError, ReplyRequest(body="x" * MAX_ENVELOPE_BYTES, attachments=(source,))),
            "unknown_chat_id": (SeatError, ReplyRequest(body="See the file.", to=("m9",), attachments=(source,))),
            "fleet notice": (SeatError, ReplyRequest(body="See the file.", to=("n1",), attachments=(source,))),
            "--quote-text": (ReplyError, ReplyRequest(body="See the file.", quote_id="m0", attachments=(source,))),
            "unanswered Captain messages": (
                ReplyError,
                ReplyRequest(body="See the file.", require_target=True, attachments=(source,)),
            ),
        }
        for problem, (error, request) in refusals.items():
            with self.subTest(problem=problem), self.assertRaisesRegex(error, problem):
                self.send(request)
        self.assertEqual(self.leftovers(), [])
        self.assertEqual([item["body"] for item in self.queued()], ["First words."])

    def test_a_file_name_with_hidden_or_direction_changing_characters_is_refused(self) -> None:
        marks = (
            "\x1b",
            "\x7f",
            "\x85",
            "\x9f",
            "\u061c",
            "\u200b",
            "\u200e",
            "\u200f",
            "\u2028",
            "\u2029",
            "\u202a",
            "\u202e",
            "\u2066",
            "\u2069",
            "\ufeff",
            "\udcff",
        )
        for mark in marks:
            with self.subTest(mark=ascii(mark)), self.assertRaisesRegex(ReplyError, "plain file name"):
                self.attach(f"shot{mark}gnp.png", PNG)
        self.assertEqual((self.queued(), self.names(self.seat.queue), self.home.media), ([], [], []))

    def test_a_file_name_longer_than_the_home_takes_is_refused(self) -> None:
        with self.assertRaisesRegex(ReplyError, "plain file name"):
            self.attach("n" * (MAX_NAME_CHARS - 3) + ".txt", b"plain notes\n")
        with self.assertRaisesRegex(ReplyError, "plain file name"):
            self.attach("back\\slash.txt", b"plain notes\n")
        self.assertEqual((self.queued(), self.names(self.seat.queue)), ([], []))
        longest = "n" * (MAX_NAME_CHARS - 4) + ".txt"
        self.attach(longest, b"plain notes\n")
        self.assertEqual(self.home.media, [(longest, b"plain notes\n")])

    def test_flush_sweeps_temporary_files_left_by_a_crash(self) -> None:
        ended = subprocess.Popen([sys.executable, "-B", "-c", "pass"])
        ended.wait()
        queue_dir = self.seat.private_dir(self.seat.queue)
        orphan = queue_dir / f".tmp-1-{ended.pid}-0a0b0c0d"
        aged = queue_dir / f".tmp-2-{os.getpid()}-0a0b0c0d"
        live = queue_dir / f".tmp-3-{os.getpid()}-0a0b0c0d"
        for path in (orphan, aged, live):
            path.write_bytes(b"left behind")
        long_ago = time.time() - 2 * media.STALE_TEMPORARY_SECONDS
        os.utime(aged, (long_ago, long_ago))
        self.flush()
        self.assertEqual(self.names(self.seat.queue), [live.name])

    def test_flush_drops_bytes_no_queued_reply_names(self) -> None:
        self.home.down = True
        self.attach("shot.png", PNG, "c1")
        stray = media.blob_path(self.seat.queue, sha256_hex(WEBM))
        stray.write_bytes(WEBM)
        self.flush()
        self.assertEqual(self.leftovers(), [f"{sha256_hex(PNG)}.blob"])


class MermaidTest(unittest.TestCase):
    def test_a_valid_diagram_passes(self) -> None:
        self.assertEqual(mermaid_problems(DIAGRAM), [])
        self.assertEqual(mermaid_problems("~~~mermaid\nsequenceDiagram\n  A->>B: hi\n~~~"), [])
        self.assertEqual(mermaid_problems("```mermaid\n%% a note\ngraph TD; A-->B\n```"), [])
        self.assertEqual(mermaid_problems("> ```mermaid\n> flowchart TD\n>   A --> B\n> ```"), [])

    def test_broken_or_unsafe_diagrams_are_named(self) -> None:
        cases = {
            "No diagram here.": "no mermaid block",
            "```mermaid\nflowchart TD\n  A --> B\n": "not closed",
            "```mermaid\n\n```": "is empty",
            "```mermaid\nnot-a-diagram\n  A --> B\n```": "does not start with a diagram type",
            '```mermaid\nflowchart TD\n  click A "https://example.test"\n```': HANDLER,
            "```mermaid\nflowchart TD\n  A[<script>x</script>]\n```": HANDLER,
            "```mermaid\n%%{init: {'securityLevel': 'loose'}}%%\nflowchart TD\n  A --> B\n```": "directive",
        }
        for body, problem in cases.items():
            with self.subTest(problem=problem):
                self.assertRegex("; ".join(mermaid_problems(body)), problem)

    def test_every_block_is_checked_and_numbered(self) -> None:
        body = DIAGRAM + "\n```mermaid\nflowchart TD\n  click A callback\n```\n"
        self.assertEqual(mermaid_problems(body), [f"mermaid block 2 uses a {HANDLER}"])

    def test_fences_are_matched_the_way_markdown_matches_them(self) -> None:
        wrapped = "````markdown\n```mermaid\nnot-a-diagram\n```\n````\n\n```mermaid\nflowchart TD\n  A --> B\n```\n"
        self.assertEqual(mermaid_problems(wrapped), [])
        self.assertEqual(mermaid_problems("````mermaid\nflowchart TD\n  A --> B\n````"), [])
        self.assertEqual(mermaid_problems("```mermaid\nflowchart TD\n  A[Please click here] --> B\n```"), [])
        self.assertEqual(mermaid_problems("```mermaid``` is inline code."), ["the body has no mermaid block"])

    def test_ways_around_the_check_are_refused(self) -> None:
        cases = {
            "trailing info": ("```mermaid x\nflowchart TD\n  click A callback\n```", HANDLER),
            "braced info": ("```{mermaid}\nnot-a-diagram\n```", "does not start with a diagram type"),
            "upper case info": ("```Mermaid\nnot-a-diagram\n```", "does not start with a diagram type"),
            "other fence inside": ("~~~mermaid\nflowchart TD\n```\n  click A callback\n~~~", HANDLER),
            "short fence inside": ("````mermaid\nflowchart TD\n```\n  click A callback\n````", HANDLER),
            "directive after code": (
                "```mermaid\nflowchart TD\n  A --> B %%{init: {'securityLevel': 'loose'}}%%\n```",
                "directive",
            ),
            "tab after click": ("```mermaid\nflowchart TD\n  click\tA callback\n```", HANDLER),
            "click after a semicolon": ("```mermaid\nflowchart TD\n  A --> B; click A callback\n```", HANDLER),
            "callback statement": (
                '```mermaid\nclassDiagram\n  class Shape\n  callback Shape "run" "tip"\n```',
                HANDLER,
            ),
            "html entity link": (
                "```mermaid\nflowchart TD\n  A[\"<a href='javascript&#58;run()'>x</a>\"]\n```",
                HANDLER,
            ),
            "hex entity link": (
                "```mermaid\nflowchart TD\n  A[\"<a href='javascript&#x3A;run()'>x</a>\"]\n```",
                HANDLER,
            ),
            "mermaid entity link": (
                "```mermaid\nflowchart TD\n  A[\"<a href='javascript#58;run()'>x</a>\"]\n```",
                HANDLER,
            ),
            "split scheme": ("```mermaid\nflowchart TD\n  A[\"<a href='java&Tab;script:run()'>x</a>\"]\n```", HANDLER),
            "upper case scheme": ("```mermaid\nflowchart TD\n  A[\"<a href='JavaScript:run()'>x</a>\"]\n```", HANDLER),
        }
        for name, (body, problem) in cases.items():
            with self.subTest(name=name):
                self.assertRegex("; ".join(mermaid_problems(body)), problem)

    def test_a_block_inside_a_blockquote_is_checked(self) -> None:
        cases = {
            "quoted click": ("> ```mermaid\n> flowchart TD\n>   click A callback\n> ```", HANDLER),
            "tight quote": (">```mermaid\n>flowchart TD\n>click A callback\n>```", HANDLER),
            "nested quote": ("> > ```mermaid\n> > flowchart TD\n> >   A --> B; click A callback\n> > ```", HANDLER),
            "indented quote": ("   > ~~~mermaid\n   > flowchart TD\n   >   click A callback\n   > ~~~", HANDLER),
            "quoted directive": (
                "> ```mermaid\n> %%{init: {'securityLevel': 'loose'}}%%\n> flowchart TD\n>   A --> B\n> ```",
                "directive",
            ),
            "quoted script": ("> ```mermaid\n> flowchart TD\n>   A[<script>x</script>]\n> ```", HANDLER),
            "quoted and open": ("> ```mermaid\n> flowchart TD\n>   A --> B", "not closed"),
        }
        for name, (body, problem) in cases.items():
            with self.subTest(name=name):
                self.assertRegex("; ".join(mermaid_problems(body)), problem)

    def test_a_handler_in_any_letter_case_is_refused(self) -> None:
        for word in ("CLICK", "Click", "cLiCk", "CALLBACK", "CallBack"):
            for body in (
                f'```mermaid\nflowchart TD\n  {word} A "https://example.test"\n```',
                f"```mermaid\nflowchart TD\n  A --> B; {word} A run\n```",
                f"> ```mermaid\n> flowchart TD\n>   {word} A run\n> ```",
            ):
                with self.subTest(word=word, body=body):
                    self.assertEqual(mermaid_problems(body), [f"mermaid block 1 uses a {HANDLER}"])


class WaiterQueueTest(ReplyCase):
    def armed(self) -> Waiter:
        world = self.world
        world.home = self.home
        world.seat.bump_gen()
        world.seat.write_owner(Owner(world.runtime_pid, world.runtime_start, "agy"))
        self.addCleanup(world.release_waiters)
        waiter = world.waiter()
        self.assertIs(waiter.acquire(), Arm.ARMED)
        return waiter

    def test_a_receipt_the_home_sets_aside_never_holds_back_a_queued_reply(self) -> None:
        waiter = self.armed()
        self.offered(chat("m1"))
        self.queue_while_down("c1", to=("m1",))
        self.seat.publish_outbox(receipt_envelope(STATE_READ, "m9", SEAT, 1, NOW))
        self.home.deferring = {"receipt-read-m9"}
        waiter.pump_home(self.world.clock.now)
        self.assertEqual(self.home.calls, ["send:reply-c1"])
        self.assertEqual((self.queued(), self.owed(), self.lines(ANSWER)), ([], [], ["answer 1 m1 c1"]))
        self.assertEqual([item["id"] for item in self.outbox()], ["receipt-read-m9"])

    def test_the_bytes_of_a_reply_the_home_refuses_are_dropped_by_the_waiter(self) -> None:
        waiter = self.armed()
        self.offered(chat("m1"))
        self.home.down = True
        self.send(ReplyRequest(body="See the file.", client_id="c1", attachments=(self.attachment("shot.png", PNG),)))
        self.home.down = False
        self.home.refusing = {KIND_REPLY}
        waiter.pump_home(self.world.clock.now)
        self.assertEqual((self.names(self.seat.queue), self.refused_ids(), self.owed()), ([], ["reply-c1"], ["m1"]))


class ReplyCommandTest(ReplyCase):
    def test_a_reply_the_home_refuses_exits_two_and_prints_no_answer(self) -> None:
        self.offered(chat("m1"))
        self.home.refusing = {KIND_REPLY}
        ran = self.qd("reply", "--client-id", "c1", "On it.")
        self.assertEqual((ran.code, ran.out), (2, {}))
        self.assertIn("the home store refused this reply", ran.err)
        self.assertEqual(self.qd("owed").out, {"owed": ["m1"]})

    def test_a_reply_queued_while_the_home_is_down_exits_zero_and_says_so(self) -> None:
        self.offered(chat("m1"))
        self.home.down = True
        ran = self.qd("reply", "--client-id", "c1", "On it.")
        self.assertEqual((ran.code, ran.out), (0, {"answers": ["m1"], "client_id": "c1", "flushed": False}))
        self.assertEqual(self.qd("owed").out, {"owed": ["m1"]})
        self.home.down = False
        again = self.qd("reply", "--client-id", "c1", "On it.")
        self.assertEqual((again.code, again.out), (0, {"answers": ["m1"], "client_id": "c1", "flushed": True}))
        self.assertEqual(self.qd("owed").out, {"owed": []})

    def test_a_reused_client_id_with_other_words_exits_two(self) -> None:
        self.offered(chat("m1"))
        self.assertEqual(self.qd("reply", "--client-id", "c1", "On it.").code, 0)
        ran = self.qd("reply", "--client-id", "c1", "Other words.")
        self.assertEqual((ran.code, ran.out), (2, {}))
        self.assertIn("client_id_conflict", ran.err)
        self.assertEqual([item["body"] for item in self.home.sent], ["On it."])

    def test_the_mermaid_flag_refuses_an_unsafe_diagram_before_anything_is_saved(self) -> None:
        unsafe = "> ```mermaid\n> flowchart TD\n>   CLICK A callback\n> ```"
        ran = self.qd("reply", "--mermaid", "--client-id", "c1", unsafe)
        self.assertEqual((ran.code, ran.out), (2, {}))
        self.assertIn(HANDLER, ran.err)
        self.assertEqual((self.queued(), self.home.sent, self.lines()), ([], [], []))
        self.assertEqual(self.qd("reply", "--mermaid", "--client-id", "c2", DIAGRAM).code, 0)
        self.assertEqual(self.qd("reply", "--client-id", "c3", unsafe).code, 0)
        self.assertEqual([item["id"] for item in self.home.sent], ["reply-c2", "reply-c3"])

    def test_the_attach_and_quote_flags_reach_the_home(self) -> None:
        self.offered(chat("m1", "Check the door file."))
        source = self.attachment("shot.png", PNG)
        ran = self.qd(
            "reply", "--client-id", "c1", "--attach", str(source), "--quote", "m1", "--quote-text", "door", "ok"
        )
        self.assertEqual((ran.code, ran.out), (0, {"answers": ["m1"], "client_id": "c1", "flushed": True}))
        self.assertEqual(self.home.sent[0]["quote"], {"id": "m1", "text": "door"})
        self.assertEqual(
            self.home.sent[0]["attachments"],
            [{"mime": "image/png", "name": "shot.png", "sha256": sha256_hex(PNG), "size": len(PNG)}],
        )

    def test_an_attachment_with_no_home_that_takes_it_names_the_two_homes_that_do(self) -> None:
        self.offered(chat("m1"))
        source = self.attachment("shot.png", PNG)
        ran = self.qd_without_the_fake_home("reply", "--client-id", "c1", "--attach", str(source), "ok")
        self.assertEqual((ran.code, ran.out), (2, {}))
        self.assertIn("set QD_HOME_SOCK for the local home store or QD_HOME_URL for the hosted one", ran.err)
        self.assertNotIn("QD_HOME_DIR", ran.err)
        self.assertEqual((self.queued(), self.outbox(), self.owed()), ([], [], ["m1"]))

    def test_an_attachment_on_the_directory_home_says_that_home_is_picked_first(self) -> None:
        self.offered(chat("m1"))
        source = self.attachment("shot.png", PNG)
        bridge = str(self.bridge_dir())
        ran = self.qd_without_the_fake_home(
            "reply", "--home-dir", bridge, "--client-id", "c1", "--attach", str(source), "ok"
        )
        self.assertEqual((ran.code, ran.out), (2, {}))
        self.assertIn("QD_HOME_DIR or --home-dir picks the directory home store ahead of the others", ran.err)
        self.assertIn("drop it and set QD_HOME_SOCK for the local home store or QD_HOME_URL", ran.err)
        self.assertEqual((self.queued(), self.outbox(), self.owed()), ([], [], ["m1"]))


if __name__ == "__main__":
    unittest.main()
