import importlib
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
support: Any = importlib.import_module("v2_support")
v2_store: Any = support.v2_store
LEDGER = support.LEDGER
SIBLING = support.SIBLING
NOW = int(support.START)


class StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = support.Clock()
        self.root = support.folder(self)
        self.store, self.heard = support.open_store(self, self.clock, self.root)
        for machine_uid in ("m-1", "m-2"):
            support.enrol(self.store, machine_uid)

    def take(self, seq: int, machine: str = "m-1", nonce: str = "nonce-one", **more: Any) -> Any:
        return self.store.ingest_snapshot(machine, nonce, support.snapshot(seq, **more))

    def states(self) -> dict[str, str]:
        return {
            ledger["ledgerId"]: ledger["ledgerState"]
            for machine in self.store.fleets()["machines"]
            for ledger in machine["ledgers"]
        }


class ClaimedTwiceTests(StoreCase):
    def test_a_second_machine_at_any_seq_freezes_the_ledger_and_moves_nothing(
        self,
    ) -> None:
        for name, seq in (("lower", 3), ("equal", 5), ("higher", 9)):
            with self.subTest(name):
                self.setUp()
                self.take(5)
                taken = self.take(seq, machine="m-2", nonce="nonce-two")
                bound = self.store.binding(LEDGER)
                self.assertEqual((taken.outcome, taken.reason), ("claimed_twice", "second_machine"))
                self.assertEqual(
                    (bound.machine_uid, bound.epoch, bound.seq, bound.claimed_twice_by),
                    ("m-1", 3, 5, "m-2"),
                )
                self.assertEqual(self.states(), {LEDGER: "claimed_twice"})
                self.assertFalse(self.store.fleets()["queue"][0]["actionable"])
                self.assertEqual(taken.acknowledgement()["highestSeen"], {"epoch": 3, "seq": 5})

    def test_the_owner_cannot_clear_it_and_a_fence_of_the_other_machine_does(
        self,
    ) -> None:
        self.take(5)
        self.take(9, machine="m-2", nonce="nonce-two")
        still = self.take(6)
        self.assertEqual((still.outcome, still.reason), ("claimed_twice", "awaiting_fence"))
        self.assertEqual(self.store.binding(LEDGER).seq, 5)
        fenced = self.store.fence_machine("m-2")
        self.assertEqual((fenced["revokedCredentials"], fenced["releasedLedgers"]), (1, 1))
        self.assertEqual(self.store.ledger_status(LEDGER), "current")
        after = self.take(7)
        self.assertEqual((after.outcome, after.ledger_state), ("advance", "current"))

    def test_a_fenced_machine_can_no_longer_authenticate(self) -> None:
        bearer = support.enrol(self.store, "m-3")
        self.assertEqual(self.store.authenticate(bearer).machine_uid, "m-3")
        self.store.fence_machine("m-3")
        self.assertIsNone(self.store.authenticate(bearer))

    def test_the_ledger_stays_frozen_until_every_claimer_is_fenced(self) -> None:
        support.enrol(self.store, "m-3")
        self.take(5)
        self.take(9, machine="m-2", nonce="nonce-two")
        self.take(2, machine="m-3", nonce="nonce-three")
        first = self.store.fence_machine("m-2")
        self.assertEqual(first["releasedLedgers"], 0)
        self.assertEqual(self.store.binding(LEDGER).claimed_twice_by, "m-3")
        self.assertEqual(self.store.ledger_status(LEDGER), "claimed_twice")
        still = self.take(6)
        self.assertEqual((still.outcome, still.reason), ("claimed_twice", "awaiting_fence"))
        second = self.store.fence_machine("m-3")
        self.assertEqual(second["releasedLedgers"], 1)
        self.assertIsNone(self.store.binding(LEDGER).claimed_twice_by)
        self.assertEqual(self.store.ledger_status(LEDGER), "current")

    def test_an_unknown_format_from_another_machine_is_a_claim_at_the_real_position(
        self,
    ) -> None:
        self.take(5)
        strange = dict(support.snapshot(1), format="fleet/2")
        taken = self.store.ingest_snapshot("m-2", "nonce-two", strange)
        self.assertEqual((taken.outcome, taken.reason), ("claimed_twice", "unsupported_format"))
        self.assertEqual(taken.acknowledgement()["highestSeen"], {"epoch": 3, "seq": 5})
        self.assertEqual(self.store.binding(LEDGER).claimed_twice_by, "m-2")
        self.assertEqual(self.store.ledger_status(LEDGER), "claimed_twice")
        self.store.fence_machine("m-2")
        self.assertEqual(self.store.ledger_status(LEDGER), "current")

    def test_fencing_the_owner_hands_the_ledger_on_and_cannot_verify_its_open_commands(
        self,
    ) -> None:
        self.take(5)
        support.record(self.store, "card_resolve", "req-0001", support.resolve_payload(), NOW + 30)
        self.clock.now += 31
        self.assertEqual(len(self.store.expired_fences()), 1)
        self.take(5, machine="m-2", nonce="nonce-two")
        fenced = self.store.fence_machine("m-1")
        self.assertEqual((fenced["movedLedgers"], fenced["releasedLedgers"]), (1, 0))
        self.assertEqual(self.store.owner(LEDGER), "m-2")
        self.assertEqual(self.store.pending_commands(), [])
        held = self.store.receipt("req-0001")
        self.assertEqual((held.answer_state, held.detail), ("unverifiable", {"reason": "owner_fenced"}))
        self.assertIn(("answer", {"requestKey": "req-0001", "answerState": "unverifiable"}), self.heard)
        refreshed = self.take(5, machine="m-2", nonce="nonce-two")
        self.assertEqual(
            (refreshed.outcome, refreshed.fences, refreshed.ledger_state),
            ("refresh", (), "current"),
        )
        late = self.store.record_receipt("m-2", support.answer_receipt("req-0001", "voided"))
        self.assertEqual(late.answer_state, "voided")

    def test_a_fenced_owner_is_followed_by_the_earliest_claimer_and_the_rest_freeze(
        self,
    ) -> None:
        support.enrol(self.store, "m-3")
        self.take(5)
        self.take(5, machine="m-2", nonce="nonce-two")
        self.take(5, machine="m-3", nonce="nonce-three")
        self.store.fence_machine("m-1")
        bound = self.store.binding(LEDGER)
        self.assertEqual((bound.machine_uid, bound.claimed_twice_by), ("m-2", "m-3"))
        self.assertEqual(self.store.ledger_status(LEDGER), "claimed_twice")
        self.store.fence_machine("m-3")
        again = self.take(5, machine="m-2", nonce="nonce-two")
        self.assertEqual(again.ledger_state, "current")


class HistoryTests(StoreCase):
    def test_an_older_snapshot_in_the_same_session_is_only_late(self) -> None:
        self.take(5)
        late = self.take(4)
        self.assertEqual((late.outcome, late.ledger_state), ("late", "current"))
        self.assertEqual(self.store.binding(LEDGER).seq, 5)

    def test_a_rewind_on_a_new_session_is_a_sticky_mismatch(self) -> None:
        self.take(5)
        rewound = self.take(4, nonce="nonce-new")
        self.assertEqual((rewound.outcome, rewound.reason), ("mismatch", "history_rewound"))
        later = self.take(8, nonce="nonce-new")
        self.assertEqual((later.outcome, later.ledger_state), ("mismatch", "mismatch"))
        self.assertEqual(self.store.binding(LEDGER).seq, 5)
        self.assertFalse(self.store.fleets()["queue"][0]["actionable"])

    def test_only_an_assigned_epoch_clears_a_rewind(self) -> None:
        self.take(5)
        self.take(4, nonce="nonce-new")
        self.assertEqual(self.store.assign_epoch(LEDGER), 4)
        below = self.take(9, nonce="nonce-new")
        self.assertEqual(below.outcome, "mismatch")
        cleared = self.take(1, nonce="nonce-new", epoch=4)
        self.assertEqual(
            (cleared.outcome, cleared.reason, cleared.ledger_state),
            ("advance", "epoch_assigned", "current"),
        )
        bound = self.store.binding(LEDGER)
        self.assertEqual((bound.epoch, bound.seq, bound.mismatch_reason), (4, 1, None))

    def test_the_same_epoch_and_seq_with_another_digest_is_a_mismatch(self) -> None:
        self.take(5)
        same = self.take(5)
        self.assertEqual(same.outcome, "refresh")
        other = self.take(5, fleet="renamed")
        self.assertEqual((other.outcome, other.reason), ("mismatch", "digest_diverged"))
        self.assertEqual(self.states(), {LEDGER: "mismatch"})

    def test_an_unknown_format_is_a_mismatch_that_a_valid_snapshot_clears(self) -> None:
        self.take(5)
        strange = dict(support.snapshot(6), format="fleet/9")
        taken = self.store.ingest_snapshot("m-1", "nonce-one", strange)
        self.assertEqual((taken.outcome, taken.reason), ("mismatch", "unsupported_format"))
        self.assertEqual(self.store.ledger_status(LEDGER), "mismatch")
        self.assertEqual(self.take(6).ledger_state, "current")

    def test_a_wrong_digest_or_shape_is_refused_and_changes_nothing(self) -> None:
        self.take(5)
        bad = dict(support.snapshot(6), digest="0" * 64)
        extra = dict(support.snapshot(6), surprise=1)
        for document in (bad, extra):
            with self.assertRaises(v2_store.StoreRefusedError):
                self.store.ingest_snapshot("m-1", "nonce-one", document)
        with self.assertRaises(v2_store.StoreRefusedError):
            self.store.ingest_snapshot("m-1", "x", support.snapshot(6))
        self.assertEqual(self.store.binding(LEDGER).seq, 5)


class SiblingTests(StoreCase):
    def test_a_frozen_ledger_leaves_its_sibling_on_the_same_machine_current(
        self,
    ) -> None:
        self.take(5)
        self.take(5, ledger=SIBLING)
        self.take(4, nonce="nonce-new")
        self.assertEqual(self.states(), {LEDGER: "mismatch", SIBLING: "current"})
        queue = {entry["ledgerId"]: entry["actionable"] for entry in self.store.fleets()["queue"]}
        self.assertEqual(queue, {LEDGER: False, SIBLING: True})
        advanced = self.take(6, ledger=SIBLING, nonce="nonce-new")
        self.assertEqual((advanced.outcome, advanced.ledger_state), ("advance", "current"))

    def test_a_double_claim_on_one_ledger_leaves_the_other_alone(self) -> None:
        self.take(5)
        self.take(5, ledger=SIBLING)
        self.take(5, machine="m-2", nonce="nonce-two")
        self.assertEqual(self.states(), {LEDGER: "claimed_twice", SIBLING: "current"})

    def test_the_same_raw_card_id_in_two_ledgers_gives_two_cards(self) -> None:
        self.take(5)
        self.take(5, ledger=SIBLING)
        ids = sorted(card["id"] for card in self.store.fleets()["cards"])
        self.assertEqual(ids, [f"fleet:{LEDGER}:3:card-a42-3", f"fleet:{SIBLING}:3:card-a42-3"])


class LifecycleTests(StoreCase):
    def test_restarting_holds_until_its_grace_ends_and_then_is_down(self) -> None:
        taken = self.take(5, lifecycle="restarting", grace_until=NOW + 60)
        self.assertEqual(taken.ledger_state, "restarting")
        self.clock.now += 59
        self.assertEqual(self.store.ledger_status(LEDGER), "restarting")
        self.clock.now += 1
        self.assertEqual(self.store.ledger_status(LEDGER), "down")
        self.assertFalse(self.store.fleets()["queue"][0]["actionable"])

    def test_restarting_without_a_grace_and_paused_and_moved_are_down(self) -> None:
        self.assertEqual(self.take(5, lifecycle="restarting").ledger_state, "down")
        self.assertEqual(self.take(6, lifecycle="paused").ledger_state, "down")
        self.assertEqual(self.take(7, lifecycle="moved").ledger_state, "down")
        self.assertEqual(self.take(8).ledger_state, "current")

    def test_a_silent_machine_goes_stale_then_offline(self) -> None:
        self.take(5)
        self.store.heard("m-1")
        self.clock.now += v2_store.STALE_AFTER
        self.assertEqual(self.store.ledger_status(LEDGER), "stale")
        self.clock.now += v2_store.OFFLINE_AFTER
        self.assertEqual(self.store.ledger_status(LEDGER), "offline")

    def test_the_pure_rule_never_calls_a_frozen_ledger_current(self) -> None:
        for frozen in ({"claimed_twice": True}, {"mismatch": True}):
            facts = {
                "claimed_twice": False,
                "mismatch": False,
                "lifecycle": "running",
                "grace_until": None,
                "now": 10.0,
                "machine": "connected",
                "installed": True,
                "fences_pending": False,
            }
            self.assertEqual(v2_store.ledger_state(**facts), "current")
            facts.update(frozen)
            self.assertNotEqual(v2_store.ledger_state(**facts), "current")

    def test_a_machine_that_is_up_in_the_second_of_its_snapshot_is_current_at_once(self) -> None:
        self.store.stream_closed("m-1")
        self.clock.now += 60
        self.assertEqual(self.take(5, nonce="nonce-two").ledger_state, "syncing")
        self.store.stream_opened("m-1")
        self.assertEqual(self.store.ledger_status(LEDGER), "current")

    def test_a_stream_that_closes_in_the_first_second_of_its_session_is_offline_after_the_grace(self) -> None:
        closers = {"closed": lambda: self.store.stream_closed("m-1"), "restart": self.store.reset_streams}
        for seq, (name, close) in enumerate(closers.items(), start=5):
            with self.subTest(name):
                self.assertEqual(self.take(seq, nonce=f"nonce-{name}").ledger_state, "current")
                close()
                self.clock.now += v2_store.STREAM_GRACE
                self.assertEqual(self.store.ledger_status(LEDGER), "syncing")
                self.clock.now += 1
                self.assertEqual(self.store.ledger_status(LEDGER), "offline")
                self.store.stream_opened("m-1")

    def test_a_session_that_starts_in_the_second_the_last_stream_closed_has_45_seconds_to_connect(self) -> None:
        self.take(5)
        self.clock.now += 100
        self.store.stream_closed("m-1")
        self.assertEqual(self.take(6, nonce="nonce-two").ledger_state, "syncing")
        self.clock.now += v2_store.STALE_AFTER - 1
        self.assertEqual(self.store.ledger_status(LEDGER), "syncing")
        self.clock.now += 1
        self.assertEqual(self.store.ledger_status(LEDGER), "offline")


class WatchTests(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.take(5)
        self.store.watch_states()
        self.clock.now += 1
        self.heard.clear()

    def test_two_changes_inside_one_sweep_still_announce_the_last_one(self) -> None:
        self.store.stream_closed("m-1")
        self.assertEqual((self.states(), self.heard), ({LEDGER: "syncing"}, [("fleets", {})]))
        self.clock.now += v2_store.STREAM_GRACE + 1
        self.assertTrue(self.store.watch_states())
        self.assertEqual((self.states(), self.heard), ({LEDGER: "offline"}, [("fleets", {})] * 2))

    def test_a_sweep_says_nothing_while_the_state_is_the_one_last_announced(self) -> None:
        self.assertFalse(self.store.watch_states())
        self.store.stream_closed("m-1")
        self.heard.clear()
        for seconds in (0, 5, 5):
            self.clock.now += seconds
            self.assertFalse(self.store.watch_states())
        self.assertEqual(self.heard, [])
        self.clock.now += 1
        self.assertEqual([self.store.watch_states() for _ in range(3)], [True, False, False])
        self.assertEqual(self.heard, [("fleets", {})])

    def test_a_state_that_changes_and_changes_back_between_sweeps_is_announced_each_time(self) -> None:
        self.store.stream_closed("m-1")
        self.store.stream_opened("m-1")
        self.assertEqual((self.states(), self.heard), ({LEDGER: "current"}, [("fleets", {})] * 2))
        self.assertFalse(self.store.watch_states())


class ProjectionTests(StoreCase):
    def test_a_dropped_projection_keeps_receipts_and_preferences(self) -> None:
        self.take(5)
        support.record(self.store, "card_resolve", "req-0001", support.resolve_payload(), NOW + 30)
        self.store.record_receipt("m-1", support.answer_receipt("req-0001", "applied"))
        self.store.set_theme("dark")
        self.store.drop_projection()
        self.assertEqual(self.store.fleets()["cards"], [])
        self.assertEqual(self.states(), {LEDGER: "syncing"})
        self.assertEqual(self.store.theme()[0], "dark")
        self.assertEqual(self.store.receipt("req-0001").answer_state, "applied")

    def test_the_next_snapshot_repopulates_it_with_the_recorded_answer(self) -> None:
        self.take(5)
        support.record(self.store, "card_resolve", "req-0001", support.resolve_payload(), NOW + 30)
        self.store.record_receipt("m-1", support.answer_receipt("req-0001", "applied"))
        self.store.drop_projection()
        again = self.take(5)
        self.assertEqual((again.outcome, again.ledger_state), ("refresh", "current"))
        card = self.store.fleets()["cards"][0]
        self.assertEqual((card["answerState"], card["answer"]["requestKey"]), ("applied", "req-0001"))

    def test_a_projection_one_snapshot_behind_shows_syncing_until_it_catches_up(
        self,
    ) -> None:
        self.take(5)
        self.store.drop_projection()
        self.assertEqual(self.store.ledger_status(LEDGER), "syncing")
        self.assertEqual(self.store.binding(LEDGER).seq, 5)
        self.assertEqual(self.take(6).ledger_state, "current")
        self.assertEqual(len(self.store.fleets()["cards"]), 1)

    def test_both_files_survive_a_reopen(self) -> None:
        self.take(5)
        self.store.set_theme("light")
        self.store.close()
        store, _ = support.open_store(self, self.clock, self.root)
        store.stream_opened("m-1")
        self.assertEqual(store.theme()[0], "light")
        self.assertEqual(store.binding(LEDGER).seq, 5)
        self.assertEqual(len(store.fleets()["cards"]), 1)


class CommandTests(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.take(5)

    def test_an_unanswered_command_is_fenced_once_after_it_expires(self) -> None:
        support.record(self.store, "card_resolve", "req-0001", support.resolve_payload(), NOW + 30)
        self.assertEqual(self.store.expired_fences(), [])
        self.clock.now += 31
        ((machine, fence),) = self.store.expired_fences()
        self.assertEqual(
            (
                machine,
                fence["header"]["command_kind"],
                fence["payload"]["target_request_key"],
            ),
            ("m-1", "card_resolve_fence", "req-0001"),
        )
        self.assertEqual(self.store.expired_fences(), [])
        self.assertEqual(self.store.ledger_status(LEDGER), "syncing")

    def test_a_voided_fence_blocks_a_delayed_copy_of_the_command(self) -> None:
        support.record(self.store, "card_resolve", "req-0001", support.resolve_payload(), NOW + 30)
        self.clock.now += 31
        self.store.expired_fences()
        voided = self.store.record_receipt("m-1", support.answer_receipt("req-0001", "voided"))
        self.assertEqual(voided.answer_state, "voided")
        delayed = self.store.record_receipt("m-1", support.answer_receipt("req-0001", "applied"))
        self.assertEqual(delayed.answer_state, "voided")
        self.assertEqual(self.store.receipt("req-0001").answer_state, "voided")
        self.assertEqual(self.store.ledger_status(LEDGER), "current")
        self.assertIn(("answer", {"requestKey": "req-0001", "answerState": "voided"}), self.heard)

    def test_a_snapshot_reply_carries_the_fences_a_machine_still_owes(self) -> None:
        support.record(self.store, "card_resolve", "req-0001", support.resolve_payload(), NOW + 30)
        self.assertEqual(self.take(6).fences, ())
        reconnected = self.take(7, nonce="nonce-new")
        self.assertEqual(
            [fence["payload"]["target_request_key"] for fence in reconnected.fences],
            ["req-0001"],
        )
        self.clock.now += 30
        expired = self.take(8, nonce="nonce-new")
        self.assertEqual(len(expired.fences), 1)
        self.store.record_receipt("m-1", support.answer_receipt("req-0001", "voided"))
        self.assertEqual(self.take(9, nonce="nonce-new").fences, ())

    def test_a_proof_fetch_has_no_fence_and_settles_when_the_bytes_arrive(self) -> None:
        payload = {"ask_id": "a42", "proof_sha256": support.PROOF}
        _, fence = support.record(self.store, "fetch_proof", "req-0002", payload, NOW + 30)
        self.assertIsNone(fence)
        settled = self.store.put_blob(
            support.PROOF,
            "text/plain; charset=utf-8",
            20,
            f"fleet:{LEDGER}",
            "proof-file",
            request_key="req-0002",
        )
        self.assertEqual(
            (settled.answer_state, settled.detail),
            ("applied", {"available": True, "sha256": support.PROOF}),
        )
        self.clock.now += 31
        self.assertEqual(self.store.expired_fences(), [])
        self.assertEqual(self.store.ledger_status(LEDGER), "current")
        proof = self.store.fleets()["cards"][0]["proof"][0]
        self.assertTrue(proof["available"])

    def test_a_proof_fetch_that_never_arrives_expires_without_a_fence(self) -> None:
        payload = {"ask_id": "a42", "proof_sha256": support.PROOF}
        support.record(self.store, "fetch_proof", "req-0002", payload, NOW + 30)
        self.assertEqual(self.store.settle_fetches(NOW + 29), [])
        self.assertEqual(self.store.settle_fetches(NOW + 30), ["req-0002"])
        self.assertEqual(self.store.receipt("req-0002").answer_state, "expired")
        self.assertEqual(self.store.expired_fences(), [])

    def test_a_receipt_from_another_machine_or_for_no_command_is_refused(self) -> None:
        support.record(self.store, "card_resolve", "req-0001", support.resolve_payload(), NOW + 30)
        with self.assertRaises(v2_store.StoreRefusedError):
            self.store.record_receipt("m-2", support.answer_receipt("req-0001", "applied"))
        with self.assertRaises(v2_store.StoreRefusedError):
            self.store.record_receipt("m-1", support.answer_receipt("req-0404", "applied"))
        with self.assertRaises(v2_store.StoreRefusedError):
            self.store.record_receipt("m-1", support.answer_receipt("req-0001", "made_up"))
        self.assertIsNone(self.store.receipt("req-0001"))

    def command(self, key: str, option: str = "A") -> tuple[Any, bool]:
        primary, fence = support.command_signer().sign_pair(
            "card_resolve",
            machine_uid="m-1",
            ledger_id=LEDGER,
            epoch=3,
            request_key=key,
            expires_at_unix=NOW + 30,
            payload=support.resolve_payload(option),
        )
        return self.store.record_command(primary.envelope(), fence.envelope())

    def test_a_request_key_is_recorded_once_and_read_back_ever_after(self) -> None:
        first, recorded = self.command("req-0001")
        self.assertTrue(recorded)
        self.assertEqual(self.command("req-0001", "B"), (first, False))
        self.assertEqual(self.store.pending_commands(), [first])
        self.store.record_receipt("m-1", support.answer_receipt("req-0001", "applied"))
        self.assertEqual(self.command("req-0001"), (self.store.receipt("req-0001"), False))
        self.assertEqual(self.store.pending_commands(), [])

    def test_threads_racing_on_one_request_key_record_it_once(self) -> None:
        gate = threading.Barrier(8)

        def run(option: str) -> tuple[Any, bool]:
            gate.wait(5)
            return self.command("req-0001", option)

        with ThreadPoolExecutor(8) as pool:
            taken = list(pool.map(run, "ABABABAB"))
        self.assertEqual(sorted(recorded for _, recorded in taken), [False] * 7 + [True])
        self.assertEqual([held for held, _ in taken], self.store.pending_commands() * 8)


class GrantTests(StoreCase):
    def test_a_grant_is_per_realm(self) -> None:
        self.store.put_blob(support.PROOF, "text/plain; charset=utf-8", 20, "seat:bot-a", "proof-file")
        self.assertTrue(self.store.granted(support.PROOF, "seat:bot-a"))
        self.assertFalse(self.store.granted(support.PROOF, "seat:bot-b"))
        self.assertFalse(self.store.granted(support.PROOF, f"fleet:{LEDGER}"))
        self.assertTrue(self.store.granted(support.PROOF))
        self.assertFalse(self.store.granted(support.PAGE))


class MarkTests(StoreCase):
    def test_marks_only_move_forward(self) -> None:
        marks = v2_store.Marks()
        self.assertEqual(marks.state, "sent")
        read = v2_store.advance_marks(marks, "read", 20)
        self.assertEqual((read.delivered_at, read.read_at, read.state), (20, 20, "read"))
        later = v2_store.advance_marks(read, "delivered", 30)
        self.assertEqual(later, read)
        delivered = v2_store.advance_marks(marks, "delivered", 10)
        self.assertEqual((delivered.state, delivered.read_at), ("delivered", None))
        answered = v2_store.advance_marks(delivered, "answered", 40)
        self.assertEqual(
            (answered.delivered_at, answered.read_at, answered.answered_at),
            (10, 40, 40),
        )

    def test_receipts_are_kept_per_seat_and_message(self) -> None:
        self.store.record_chat_receipt("bot-a", "m1@example.test", "delivered", 10)
        self.store.record_chat_receipt("bot-a", "m1@example.test", "read", 20)
        self.store.record_chat_receipt("bot-a", "m1@example.test", "delivered", 30)
        self.store.advance_answers("bot-a", ["m2@example.test"], 40)
        marks = self.store.chat_marks("bot-a")
        self.assertEqual(
            (marks["m1@example.test"].delivered_at, marks["m1@example.test"].read_at),
            (10, 20),
        )
        self.assertEqual(marks["m2@example.test"].answered_at, 40)
        self.assertEqual(self.store.chat_marks("bot-b"), {})
        with self.assertRaises(v2_store.StoreRefusedError):
            self.store.record_chat_receipt("bot-a", "m1@example.test", "answered", 50)


class PreferenceTests(StoreCase):
    def test_the_theme_starts_at_system_and_keeps_only_the_three_values(self) -> None:
        self.assertEqual(self.store.theme(), ("system", None))
        self.assertEqual(self.store.set_theme("dark"), ("dark", NOW))
        self.assertEqual(self.store.theme(), ("dark", NOW))
        with self.assertRaises(v2_store.StoreRefusedError):
            self.store.set_theme("sepia")
        self.assertIn(("preferences", {"theme": "dark"}), self.heard)


class CredentialTests(StoreCase):
    def test_a_bearer_is_shown_once_and_only_its_digest_is_stored(self) -> None:
        identifier, bearer = self.store.mint_credential("plain", label="Bot A", seat_id="bot-a")
        self.assertTrue(bearer.startswith("qdb_"))
        found = self.store.authenticate(bearer)
        self.assertEqual(
            (found.credential_id, found.seat_id, found.realm),
            (identifier, "bot-a", "seat:bot-a"),
        )
        self.store.close()
        for name in ("state.db", "state.db-wal"):
            path = self.root / name
            if path.exists():
                self.assertNotIn(bearer.encode(), path.read_bytes())

    def test_a_revoked_or_unknown_bearer_does_not_authenticate(self) -> None:
        identifier, bearer = self.store.mint_credential("plain", label="Bot A", seat_id="bot-a")
        self.assertIsNone(self.store.authenticate(bearer + "x"))
        self.assertIsNone(self.store.authenticate("not-a-bearer"))
        self.assertTrue(self.store.revoke_credential(identifier))
        self.assertIsNone(self.store.authenticate(bearer))
        self.assertIsNone(self.store.enrolment("bot-a"))

    def test_a_credential_needs_the_subject_its_kind_names(self) -> None:
        for arguments in (
            {"kind": "plain", "machine_uid": "m-9"},
            {"kind": "machine", "seat_id": "bot-a"},
            {"kind": "root", "seat_id": "bot-a"},
            {"kind": "plain", "seat_id": "bot-a", "push_tier": "Z"},
        ):
            with self.subTest(arguments), self.assertRaises(v2_store.StoreRefusedError):
                self.store.mint_credential(label="x", **arguments)

    def test_the_enrolment_names_the_newest_tier_and_the_first_day(self) -> None:
        support.seat(self.store, "bot-a", "B")
        self.clock.now += 100
        support.seat(self.store, "bot-a", "A")
        self.assertEqual(self.store.enrolment("bot-a"), ("A", NOW))


class QueueTests(StoreCase):
    def test_the_queue_is_ordered_by_the_four_numbers_then_ask_then_ledger(
        self,
    ) -> None:
        entries = [
            {"sort": [1, 1, 0, 50], "askId": f"{SIBLING}:3:a9", "ledgerId": SIBLING},
            {"sort": [1, 1, 0, 50], "askId": f"{LEDGER}:3:a9", "ledgerId": LEDGER},
            {"sort": [1, 1, 0, 50], "askId": f"{SIBLING}:3:a10", "ledgerId": SIBLING},
            {"sort": [1, 1, -2, 90], "askId": f"{LEDGER}:3:a42", "ledgerId": LEDGER},
            {"sort": [0, 2, 0, 99], "askId": f"{LEDGER}:3:a8", "ledgerId": LEDGER},
            {"sort": [1, 1, 0, 50], "askId": None, "ledgerId": None, "cardId": "a95"},
        ]
        ordered = sorted(entries, key=v2_store.queue_key)
        names = [
            (entry["askId"] or entry["cardId"]).rsplit(":", 1)[-1] + "@" + str(entry["ledgerId"])[-1]
            for entry in ordered
        ]
        self.assertEqual(names, ["a8@1", "a42@1", "a10@2", "a9@1", "a9@2", "a95@e"])

    def test_seat_cards_join_the_fleet_cards_in_one_queue(self) -> None:
        self.take(5, asks=[support.ask("a42"), support.ask("a7", sort=(2, 1, 0, 10))])
        queue = self.store.fleets([("card-bot-b-7", 1_796_847_600)])["queue"]
        self.assertEqual(
            [(entry["kind"], entry["cardId"].rsplit(":", 1)[-1]) for entry in queue],
            [("fleet", "card-a42-3"), ("seat", "card-bot-b-7"), ("fleet", "card-a7-3")],
        )


class HandoverTests(StoreCase):
    def hand_over(self) -> None:
        self.take(5)
        support.record(self.store, "card_resolve", "req-0001", support.resolve_payload(), NOW + 30)
        self.take(5, machine="m-2", nonce="nonce-two")
        self.store.fence_machine("m-1")

    def said(self, state: str) -> bool:
        return ("answer", {"requestKey": "req-0001", "answerState": state}) in self.heard

    def test_a_command_sent_to_the_fenced_owner_is_never_called_voided_by_the_fence(self) -> None:
        self.hand_over()
        self.assertEqual(self.store.receipt("req-0001").answer_state, "unverifiable")
        self.assertEqual(self.store.fleets()["cards"][0]["answerState"], "unverifiable")
        self.assertFalse(self.said("voided"))
        with self.assertRaises(v2_store.StoreRefusedError):
            self.store.record_receipt("m-1", support.answer_receipt("req-0001", "voided"))
        self.assertEqual(self.store.receipt("req-0001").answer_state, "unverifiable")

    def test_a_voided_receipt_from_the_ledger_settles_it_as_voided_for_good(self) -> None:
        self.hand_over()
        self.take(5, machine="m-2", nonce="nonce-two")
        self.clock.now += 5
        wrong = support.answer_receipt("req-0001", "voided", ledger_id=SIBLING)
        self.assertEqual(self.store.record_receipt("m-2", wrong).answer_state, "unverifiable")
        tombstone = self.store.record_receipt("m-2", support.answer_receipt("req-0001", "voided"))
        self.assertEqual((tombstone.answer_state, tombstone.detail), ("voided", {}))
        self.assertTrue(self.said("voided"))
        card = self.store.fleets()["cards"][0]
        self.assertEqual((card["answerState"], card["answer"]["at"]), ("voided", NOW + 5))
        delayed = self.store.record_receipt("m-2", support.answer_receipt("req-0001", "applied"))
        self.assertEqual(delayed.answer_state, "voided")

    def test_a_receipt_the_new_owner_still_holds_replaces_cannot_verify(self) -> None:
        self.hand_over()
        kept = self.store.record_receipt("m-2", support.answer_receipt("req-0001", "applied"))
        self.assertEqual(kept.answer_state, "applied")
        again = self.store.record_receipt("m-2", support.answer_receipt("req-0001", "unverifiable"))
        self.assertEqual(again.answer_state, "applied")

    def test_a_fenced_owner_with_no_claimer_keeps_its_sent_command_unknown(self) -> None:
        self.take(5)
        support.record(self.store, "card_resolve", "req-0001", support.resolve_payload(), NOW + 30)
        self.store.fence_machine("m-1")
        self.assertIsNone(self.store.receipt("req-0001"))
        self.assertEqual([held.request_key for held in self.store.pending_commands()], ["req-0001"])
        self.assertEqual(self.store.fleets()["cards"][0]["answerState"], "unknown")
        self.assertFalse(self.said("voided") or self.said("unverifiable"))

    def test_a_handed_on_ledger_is_syncing_until_its_new_owner_sends_a_snapshot(self) -> None:
        self.take(5)
        self.take(5, machine="m-2", nonce="nonce-two")
        self.store.fence_machine("m-1")
        self.assertEqual(self.store.owner(LEDGER), "m-2")
        self.assertEqual(self.store.ledger_status(LEDGER), "syncing")
        fleets = self.store.fleets()
        ledger = fleets["machines"][1]["ledgers"][0]
        self.assertEqual((ledger["ledgerState"], ledger["actionableCount"]), ("syncing", 0))
        self.assertFalse(fleets["queue"][0]["actionable"])
        same = self.take(5, machine="m-2", nonce="nonce-two")
        self.assertEqual((same.outcome, same.ledger_state), ("refresh", "current"))
        ledger = self.store.fleets()["machines"][1]["ledgers"][0]
        self.assertEqual((ledger["ledgerState"], ledger["actionableCount"]), ("current", 1))

    def test_a_ledger_handed_back_waits_for_a_new_snapshot_from_its_first_owner(self) -> None:
        self.take(5)
        self.take(5, machine="m-2", nonce="nonce-two")
        self.store.fence_machine("m-1")
        support.enrol(self.store, "m-1")
        self.take(5)
        self.store.fence_machine("m-2")
        self.assertEqual(self.store.owner(LEDGER), "m-1")
        self.assertEqual(self.store.ledger_status(LEDGER), "syncing")
        self.assertEqual(self.take(5).ledger_state, "current")


class AnswerStateTests(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.take(5, asks=[support.ask("a42"), support.ask("a7", sort=(2, 1, 0, 10))])

    def send(self, key: str, ask_id: str = "a42") -> None:
        payload = dict(support.resolve_payload(), ask_id=ask_id, raw_card_id=f"card-{ask_id}-3")
        support.record(self.store, "card_resolve", key, payload, int(self.clock.now) + 30)

    def settle(self, key: str, state: str, ask_id: str = "a42", **detail: Any) -> None:
        self.send(key, ask_id)
        receipt = support.answer_receipt(key, state, ask_id=ask_id, raw_card_id=f"card-{ask_id}-3", detail=detail)
        self.store.record_receipt("m-1", receipt)

    def shown(self, ask_id: str = "a42") -> tuple[Any, bool, int]:
        fleets = self.store.fleets()
        card_id = f"fleet:{LEDGER}:3:card-{ask_id}-3"
        card = next(card for card in fleets["cards"] if card["id"] == card_id)
        queued = card_id in [entry["cardId"] for entry in fleets["queue"]]
        return card, queued, fleets["machines"][0]["ledgers"][0]["actionableCount"]

    def test_a_superseded_answer_does_not_follow_the_card_to_its_next_revision(self) -> None:
        self.settle("req-0001", "superseded", current_rev=4)
        card, queued, count = self.shown()
        self.assertEqual((card["rev"], card["answerState"], queued, count), (3, "superseded", True, 2))
        revised = dict(support.ask("a42"), card=dict(support.card("a42"), rev=4))
        self.take(6, asks=[revised, support.ask("a7", sort=(2, 1, 0, 10))])
        card, queued, count = self.shown()
        self.assertEqual(
            (card["rev"], card["answerState"], card["answer"], queued, count),
            (4, "pending", None, True, 2),
        )

    def test_an_answer_to_another_offer_of_the_same_revision_does_not_show(self) -> None:
        self.settle("req-0001", "voided")
        offer = "e" * 64
        revised = dict(support.ask("a42"), card=dict(support.card("a42"), offer_hash=offer))
        self.take(6, asks=[revised, support.ask("a7", sort=(2, 1, 0, 10))])
        card, queued, _ = self.shown()
        self.assertEqual((card["offerHash"], card["answerState"], queued), (offer, "pending", True))

    def test_an_open_card_stays_in_the_queue_until_an_answer_resolves_it(self) -> None:
        for number, state in enumerate(("voided", "unverifiable", "expired", "rejected", "superseded")):
            with self.subTest(state):
                self.clock.now += 1
                self.settle(f"req-10{number:02d}", state, "a7")
                card, queued, count = self.shown("a7")
                self.assertEqual((card["answerState"], queued, count), (state, True, 2))
        for number, state in enumerate(("applied", "already_resolved")):
            with self.subTest(state):
                self.setUp()
                self.settle(f"req-20{number:02d}", state, "a7")
                card, queued, count = self.shown("a7")
                self.assertEqual((card["answerState"], queued, count), (state, False, 1))

    def test_a_newer_retry_in_flight_is_not_hidden_by_an_older_receipt(self) -> None:
        self.settle("req-0001", "voided")
        self.clock.now += 10
        self.send("req-0002")
        card, queued, count = self.shown()
        self.assertEqual(
            (card["answerState"], card["answer"]["requestKey"], card["answer"]["at"], queued, count),
            ("unknown", "req-0002", NOW + 10, True, 2),
        )
        receipt = support.answer_receipt("req-0002", "applied")
        self.store.record_receipt("m-1", receipt)
        card, queued, count = self.shown()
        self.assertEqual(
            (card["answerState"], card["answer"]["requestKey"], queued, count),
            ("applied", "req-0002", False, 1),
        )

    def test_an_answer_that_resolved_the_card_is_not_hidden_by_a_later_attempt(self) -> None:
        self.settle("req-0001", "applied")
        self.clock.now += 10
        self.send("req-0002")
        self.clock.now += 10
        self.settle("req-0003", "voided")
        card, queued, count = self.shown()
        self.assertEqual(
            (card["answerState"], card["answer"]["requestKey"], queued, count),
            ("applied", "req-0001", False, 1),
        )


if __name__ == "__main__":
    unittest.main()
