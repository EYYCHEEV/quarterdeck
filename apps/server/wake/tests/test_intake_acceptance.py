from support import seed_queue
import concurrent.futures
import json
from unittest.mock import patch

from verify.service import Verifier as Intake
from outbox import Outbox, flush_reports
from support import KEY, NOW, SafeTest


class IntakeAcceptance(SafeTest):
    def make(self, bots=("bot-a",)):
        return Intake(seed_queue(self.directory / "queue.sqlite"), KEY, {bot + "@example.invalid": bot for bot in bots}, clock=self.clock)

    def deliver(self, intake, events):
        return intake.receive(*self.signed(events))

    def test_bad_signature_never_reaches_json_parser(self):
        intake = self.make()
        with patch("verify.service.json_object", side_effect=AssertionError("must not parse")):
            self.assertEqual(intake.receive(b"not-json", "x" * 44), 401)

    def test_signature_covers_exact_raw_bytes(self):
        intake = self.make()
        raw, signature = self.signed([self.event()])
        self.assertEqual(intake.receive(raw + b" ", signature), 401)
        self.assertEqual(intake.receive(raw, signature), 204)

    def test_mixed_batch_discards_old_duplicate_wrong_type_and_unknown_bot(self):
        intake = self.make()
        duplicate = self.event()
        self.assertEqual(self.deliver(intake, [duplicate]), 204)
        wake = intake.take()
        intake.finish(wake, "ok")
        events = [duplicate, self.event("old", offset=-901), self.event("future", offset=901), self.event("sent", event_type="message-ingest.jmap-append"), self.event("unknown", bot="unknown"), self.event("new")]
        self.assertEqual(self.deliver(intake, events), 204)
        self.now[0] += 120
        wake = intake.take()
        self.assertEqual(wake.bot, "bot-a")
        intake.finish(wake, "ok")
        self.assertIsNone(intake.take())

    def test_replayed_request_is_ignored_after_completion_and_restart(self):
        intake = self.make()
        payload = self.signed([self.event()])
        self.assertEqual(intake.receive(*payload), 204)
        intake.finish(intake.take(), "ok")
        restarted = self.make()
        self.now[0] += 120
        self.assertEqual(restarted.receive(*payload), 204)
        self.assertIsNone(restarted.take())

    def test_byte_and_event_caps_and_exact_envelope(self):
        intake = self.make()
        self.assertEqual(intake.receive(b"x" * 65537, ""), 413)
        self.assertEqual(self.deliver(intake, [self.event(str(index)) for index in range(101)]), 413)
        for raw in (b'{"events":[],"extra":1}', b'{"events":{},"other":[]}', b'{"events":[],"events":[]}', b'[]'):
            with self.subTest(raw=raw):
                self.assertEqual(intake.receive(*self.signed([], raw)), 400)

    def test_only_rfc3339_created_at_is_accepted(self):
        intake = self.make()
        for value in ("2027-01-15", "2027-01-15 08:00:00+00:00", "2027-01-15T08:00:00", "20270115T080000Z"):
            event = self.event()
            event["createdAt"] = value
            with self.subTest(value=value):
                self.assertEqual(self.deliver(intake, [event]), 400)

    def test_recipient_array_fans_out_only_to_known_configured_bots(self):
        intake = self.make(("bot-a", "bot-b"))
        event = self.event(to=["bot-a@example.invalid", "bot-b@example.invalid", "unknown@example.invalid"])
        self.assertEqual(self.deliver(intake, [event]), 204)
        self.assertEqual({intake.take().bot, intake.take().bot}, {"bot-a", "bot-b"})

    def test_no_mail_fields_survive_queue_logs_errors_or_reports(self):
        intake = self.make()
        self.deliver(intake, [self.event(messageId="placeholder-private-message-id", accountId="placeholder-private-account")])
        wake = intake.take()
        self.assertNotIn("placeholder-private", repr(wake.as_dict()))
        intake.finish(wake, "ok")
        self.assertEqual(intake.reports(), [])
        self.assertNotIn(b"placeholder-private", (self.directory / "queue.sqlite").read_bytes())

    def test_two_concurrent_intakes_serialize_attempts(self):
        intake = self.make()
        other = self.make()
        self.deliver(intake, [self.event()])
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda item: item.take(), (intake, other)))
        self.assertEqual(sum(value is not None for value in results), 1)

    def test_new_mail_while_inflight_survives_success_without_overlap(self):
        intake = self.make()
        self.deliver(intake, [self.event()])
        first = intake.take()
        self.deliver(intake, [self.event("second")])
        self.assertIsNone(intake.take())
        intake.finish(first, "ok")
        self.assertIsNone(intake.take())
        self.now[0] += 120
        second = intake.take()
        self.assertIsNotNone(second)
        self.assertNotEqual(first.id, second.id)

    def test_retry_schedule_stable_id_and_restart_mid_retry(self):
        intake = self.make()
        self.deliver(intake, [self.event()])
        first = intake.take()
        for interval in (120, 360, 960):
            intake.finish(first, "timeout")
            intake = self.make()
            self.now[0] += interval - 1
            self.assertIsNone(intake.take())
            self.now[0] += 1
            retry = intake.take()
            self.assertEqual(retry.id, first.id)
            self.assertEqual(retry.at, first.at)
            first = retry
        intake.finish(first, "timeout")
        self.now[0] += 3600
        self.assertIsNone(intake.take())

    def test_crash_after_reserving_an_attempt_waits_before_retry(self):
        intake = self.make()
        self.deliver(intake, [self.event()])
        first = intake.take()
        restarted = self.make()
        self.assertIsNone(restarted.take())
        self.now[0] += 120
        self.assertEqual(restarted.take().id, first.id)

    def test_bot_cap_persists_across_restart(self):
        intake = self.make()
        for index in range(30):
            self.now[0] = NOW + index * 120
            self.deliver(intake, [self.event(str(index))])
            wake = intake.take()
            self.assertIsNotNone(wake)
            intake.finish(wake, "ok")
        self.now[0] = NOW + 3599
        restarted = self.make()
        self.deliver(restarted, [self.event("extra")])
        self.assertIsNone(restarted.take())
        self.now[0] = NOW + 3600
        self.assertIsNotNone(restarted.take())

    def test_corrupt_queue_blocks_for_hour_then_reopens(self):
        (self.directory / "queue.sqlite").write_bytes(b"placeholder-corrupt-state")
        intake = self.make()
        self.deliver(intake, [self.event()])
        self.now[0] += 119
        self.assertIsNone(intake.take())
        self.now[0] = NOW + 3599
        self.assertIsNone(intake.take())
        restarted = self.make()
        self.now[0] += 1
        self.assertIsNotNone(restarted.take())

    def test_account_limit_counts_all_bots_and_retries(self):
        bots = tuple("bot-" + str(index) for index in range(6))
        intake = self.make(bots)
        attempts = 0
        for slot in range(30):
            self.now[0] = NOW + slot * 120
            self.deliver(intake, [self.event(str(slot) + bot, bot=bot) for bot in bots])
            while (wake := intake.take()) is not None:
                attempts += 1
                intake.finish(wake, "ok")
        self.assertEqual(attempts, 150)

    def fail_batch(self, intake, identity):
        self.deliver(intake, [self.event(identity)])
        wake = intake.take()
        self.assertIsNotNone(wake)
        for interval in (120, 360, 960):
            intake.finish(wake, "5xx")
            self.now[0] += interval
            wake = intake.take()
            self.assertIsNotNone(wake)
        intake.finish(wake, "5xx")
        self.now[0] += 120

    def test_three_failed_batches_notice_once_then_hourly_probe_and_recovery(self):
        intake = self.make()
        for index in range(3):
            self.fail_batch(intake, str(index))
        reports = intake.reports()
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["class"], "5xx")
        self.now[0] += 3480
        probe = intake.take()
        self.assertIsNotNone(probe)
        intake.finish(probe, "timeout")
        self.now[0] += 120
        self.assertIsNone(intake.take())
        self.now[0] += 3480
        recovery = intake.take()
        intake.finish(recovery, "ok")
        self.assertEqual([item["recovered"] for item in intake.reports()], [False, True])
        (self.directory / "tmp").mkdir()
        (self.directory / "new").mkdir()
        flush_reports(intake, Outbox(self.directory))
        actual = sorted(json.loads(path.read_bytes())["class"] for path in (self.directory / "new").iterdir())
        self.assertEqual(actual, ["failing", "recovered"])
        self.assertEqual(intake.reports(), [])
