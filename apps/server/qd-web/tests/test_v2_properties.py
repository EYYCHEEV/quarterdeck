import importlib
import importlib.util
import itertools
import sys
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
support: Any = importlib.import_module("v2_support")
v2_store: Any = support.v2_store
AVAILABLE = importlib.util.find_spec("hypothesis") is not None
RANK = {"sent": 0, "delivered": 1, "read": 2}
PRECEDENCE = (
    "claimed_twice",
    "mismatch",
    "down",
    "restarting",
    "offline",
    "stale",
    "syncing",
    "current",
)


def strategies() -> Any:
    return importlib.import_module("hypothesis.strategies")


def check(strategy: Any, body: Callable[[Any], None], examples: int = 200) -> None:
    hypothesis: Any = importlib.import_module("hypothesis")
    settings = hypothesis.settings(max_examples=examples, deadline=None, database=None)
    settings(hypothesis.given(strategy)(body))()


@unittest.skipUnless(AVAILABLE, "hypothesis is not installed")
class PropertyTests(unittest.TestCase):
    def test_receipt_marks_never_move_back(self) -> None:
        st = strategies()
        steps = st.lists(
            st.tuples(
                st.sampled_from(("delivered", "read", "answered")),
                st.integers(min_value=0, max_value=10_000),
            ),
            max_size=12,
        )

        def body(sequence: list[tuple[str, int]]) -> None:
            marks = v2_store.Marks()
            for state, at in sequence:
                after = v2_store.advance_marks(marks, state, at)
                for name in ("delivered_at", "read_at", "answered_at"):
                    before = getattr(marks, name)
                    if before is not None:
                        self.assertEqual(getattr(after, name), before)
                self.assertGreaterEqual(RANK[after.state], RANK[marks.state])
                if after.read_at is not None:
                    self.assertIsNotNone(after.delivered_at)
                    self.assertLessEqual(after.delivered_at, after.read_at)
                if after.answered_at is not None:
                    self.assertIsNotNone(after.read_at)
                marks = after

        check(steps, body)

    def test_a_frozen_ledger_is_never_current_and_the_precedence_holds(self) -> None:
        st = strategies()
        facts = st.fixed_dictionaries(
            {
                "claimed_twice": st.booleans(),
                "mismatch": st.booleans(),
                "lifecycle": st.sampled_from((None, "running", "paused", "restarting", "down", "moved")),
                "grace_until": st.one_of(st.none(), st.integers(0, 200)),
                "now": st.floats(min_value=0, max_value=200, allow_nan=False),
                "machine": st.sampled_from(v2_store.MACHINE_STATES),
                "installed": st.booleans(),
                "fences_pending": st.booleans(),
            }
        )

        def body(given: dict[str, Any]) -> None:
            state = v2_store.ledger_state(**given)
            self.assertIn(state, PRECEDENCE)
            if given["claimed_twice"]:
                self.assertEqual(state, "claimed_twice")
            elif given["mismatch"]:
                self.assertEqual(state, "mismatch")
            if state == "current":
                self.assertEqual(
                    (
                        given["lifecycle"],
                        given["machine"],
                        given["installed"],
                        given["fences_pending"],
                    ),
                    ("running", "connected", True, False),
                )
            if given["lifecycle"] == "restarting" and state == "restarting":
                self.assertLess(given["now"], given["grace_until"])
            worse = dict(given, claimed_twice=True)
            self.assertLessEqual(
                PRECEDENCE.index(v2_store.ledger_state(**worse)),
                PRECEDENCE.index(state),
            )

        check(facts, body)

    def test_a_machine_is_connected_only_with_an_open_stream_and_recent_word(
        self,
    ) -> None:
        st = strategies()
        moment = st.one_of(st.none(), st.integers(0, 1000))
        facts = st.tuples(st.integers(0, 1000), moment, st.booleans(), moment, moment)

        def body(given: tuple[int, int | None, bool, int | None, int | None]) -> None:
            now, heard, stream_open, closed, session = given
            state = v2_store.machine_state(now, heard, stream_open, closed, session)
            self.assertIn(state, v2_store.MACHINE_STATES)
            if state == "connected":
                self.assertTrue(stream_open)
                self.assertIsNotNone(heard)
                self.assertLess(now - (heard or 0), v2_store.STALE_AFTER)
            if heard is None:
                self.assertEqual(state, "offline")

        check(facts, body)

    def test_the_highest_seen_position_never_moves_back(self) -> None:
        st = strategies()
        step = st.tuples(
            st.sampled_from(("m-1", "m-2")),
            st.sampled_from(("nonce-one", "nonce-two")),
            st.integers(1, 3),
            st.integers(0, 6),
            st.sampled_from(("main", "other")),
        )

        def body(sequence: list[tuple[str, str, int, int, str]]) -> None:
            binding = None
            for machine, nonce, epoch, seq, fleet in sequence:
                digest = v2_store.snapshot_digest({"fleet": fleet, "seq": seq})
                decision = v2_store.ingest_decision(binding, machine, nonce, epoch, seq, digest)
                if binding is None:
                    self.assertEqual(decision.outcome, "bind")
                    binding = v2_store.Binding(support.LEDGER, machine, epoch, seq, digest, None, None, nonce)
                    continue
                if machine != binding.machine_uid:
                    self.assertEqual(decision.outcome, "claimed_twice")
                    binding = v2_store.Binding(
                        binding.ledger_id,
                        binding.machine_uid,
                        binding.epoch,
                        binding.seq,
                        binding.digest,
                        machine,
                        binding.mismatch_reason,
                        binding.session_nonce,
                    )
                    continue
                frozen = binding.claimed_twice_by is not None or binding.mismatch_reason is not None
                if frozen:
                    self.assertIn(decision.outcome, ("claimed_twice", "mismatch"))
                    continue
                if decision.outcome == "advance":
                    self.assertGreater((epoch, seq), (binding.epoch, binding.seq))
                    binding = v2_store.Binding(
                        binding.ledger_id,
                        machine,
                        epoch,
                        seq,
                        digest,
                        None,
                        None,
                        nonce,
                    )
                elif decision.outcome == "refresh":
                    self.assertEqual(
                        (epoch, seq, digest),
                        (binding.epoch, binding.seq, binding.digest),
                    )
                elif decision.outcome == "late":
                    self.assertLess((epoch, seq), (binding.epoch, binding.seq))
                    self.assertEqual(nonce, binding.session_nonce)
                else:
                    self.assertEqual(decision.outcome, "mismatch")
                    binding = v2_store.Binding(
                        binding.ledger_id,
                        binding.machine_uid,
                        binding.epoch,
                        binding.seq,
                        binding.digest,
                        None,
                        decision.reason,
                        binding.session_nonce,
                    )

        check(st.lists(step, max_size=14), body)

    def test_the_store_never_calls_a_doubly_claimed_ledger_current(self) -> None:
        st = strategies()
        step = st.tuples(
            st.sampled_from(("m-1", "m-2")),
            st.sampled_from(("nonce-one", "nonce-two")),
            st.integers(1, 8),
        )

        def body(sequence: list[tuple[str, str, int]]) -> None:
            clock = support.Clock()
            store, _ = support.open_store(self, clock)
            for machine in ("m-1", "m-2"):
                support.enrol(store, machine)
            owner = None
            highest = (0, 0)
            claimed = False
            for machine, nonce, seq in sequence:
                store.ingest_snapshot(machine, nonce, support.snapshot(seq))
                bound = store.binding(support.LEDGER)
                owner = owner or machine
                claimed = claimed or machine != owner
                self.assertEqual(bound.machine_uid, owner)
                self.assertGreaterEqual((bound.epoch, bound.seq), highest)
                highest = (bound.epoch, bound.seq)
                status = store.ledger_status(support.LEDGER)
                if claimed:
                    self.assertEqual(status, "claimed_twice")
                    self.assertFalse(store.fleets()["queue"][0]["actionable"])
            store.close()

        check(st.lists(step, min_size=1, max_size=8), body, examples=25)

    def test_after_a_sweep_the_last_fleets_event_showed_the_state_the_ledger_is_in(self) -> None:
        st = strategies()
        step = st.one_of(st.sampled_from(("open", "close", "snapshot", "sweep")), st.integers(1, 60))

        def body(sequence: list[str | int]) -> None:
            clock = support.Clock()
            store, _ = support.open_store(self, clock)
            support.enrol(store, "m-1")
            shown: list[str] = []

            def notify(kind: str, _data: dict[str, Any]) -> None:
                if kind == "fleets":
                    shown.append(store.ledger_status(support.LEDGER))

            store.set_notify(notify)
            for seq, turn in enumerate(["snapshot", *sequence, "sweep"], start=1):
                if turn == "open":
                    store.stream_opened("m-1")
                elif turn == "close":
                    store.stream_closed("m-1")
                elif turn == "snapshot":
                    store.ingest_snapshot("m-1", "nonce-one", support.snapshot(seq))
                elif turn == "sweep":
                    events = len(shown) + store.watch_states()
                    self.assertEqual((shown[-1], len(shown)), (store.ledger_status(support.LEDGER), events))
                    self.assertFalse(store.watch_states())
                else:
                    clock.now += int(turn)
            store.close()

        check(st.lists(step, max_size=12), body, examples=60)

    def test_a_close_and_a_new_session_inside_one_second_are_judged_in_the_order_they_came(self) -> None:
        st = strategies()
        step = st.sampled_from(("open", "close", "nonce-one", "nonce-two"))

        def body(sequence: list[str]) -> None:
            clock = support.Clock()
            store, _ = support.open_store(self, clock)
            support.enrol(store, "m-1")
            streams, session, starting = 1, "", False
            for seq, turn in enumerate(sequence, start=1):
                if turn == "open":
                    store.stream_opened("m-1")
                    streams += 1
                elif turn == "close":
                    store.stream_closed("m-1")
                    streams, starting = max(streams - 1, 0), False
                else:
                    store.ingest_snapshot("m-1", turn, support.snapshot(seq))
                    session, starting = turn, starting or turn != session
            clock.now += v2_store.STREAM_GRACE + 1
            expected = "connected" if streams else "syncing" if starting else "offline"
            self.assertEqual(store.fleets()["machines"][0]["machineState"], expected)
            store.close()

        check(st.lists(step, max_size=8), body, examples=60)

    def test_the_queue_order_does_not_depend_on_the_arrival_order(self) -> None:
        st = strategies()
        number = st.integers(-3, 3)
        entry = st.fixed_dictionaries(
            {
                "sort": st.lists(number, min_size=4, max_size=4),
                "askId": st.sampled_from(("a1", "a2", "a10", "A1")).map(lambda name: f"{support.LEDGER}:3:{name}"),
                "ledgerId": st.sampled_from((support.LEDGER, support.SIBLING)),
            }
        )

        def body(given: tuple[list[dict[str, Any]], Any]) -> None:
            entries, random = given
            ordered = sorted(entries, key=v2_store.queue_key)
            shuffled = list(entries)
            random.shuffle(shuffled)
            again = sorted(shuffled, key=v2_store.queue_key)
            self.assertEqual(
                [v2_store.queue_key(item) for item in ordered],
                [v2_store.queue_key(item) for item in again],
            )
            for left, right in itertools.pairwise(ordered):
                self.assertLessEqual(
                    (left["sort"], left["askId"].rsplit(":", 1)[-1], left["ledgerId"]),
                    (
                        right["sort"],
                        right["askId"].rsplit(":", 1)[-1],
                        right["ledgerId"],
                    ),
                )

        check(st.tuples(st.lists(entry, max_size=10), st.randoms()), body)

    def test_a_snapshot_digest_ignores_key_order_and_sees_every_change(self) -> None:
        st = strategies()
        value = st.one_of(st.integers(), st.text(max_size=8), st.booleans(), st.none())
        document = st.dictionaries(st.text(min_size=1, max_size=6), value, max_size=6)

        def body(given: dict[str, Any]) -> None:
            flipped = dict(reversed(list(given.items())))
            digest = v2_store.snapshot_digest(given)
            self.assertEqual(digest, v2_store.snapshot_digest(flipped))
            self.assertEqual(digest, v2_store.snapshot_digest(dict(given, digest="anything")))
            changed = dict(given, added_field_for_the_test=1)
            self.assertNotEqual(digest, v2_store.snapshot_digest(changed))

        check(document, body)

    def test_a_range_is_always_inside_the_blob(self) -> None:
        st = strategies()
        rules = support.media_rules
        edge = st.one_of(st.just(""), st.integers(0, 400).map(str))
        given = st.tuples(st.integers(1, 300), edge, edge)

        def body(case: tuple[int, str, str]) -> None:
            size, first, last = case
            try:
                span = rules.parse_range(f"bytes={first}-{last}", size)
            except rules.RangeRefusedError:
                return
            if span is None:
                self.assertEqual((first, last), ("", ""))
                return
            self.assertTrue(0 <= span.start <= span.end < size)
            self.assertEqual(span.length, span.end - span.start + 1)
            if first:
                self.assertEqual(span.start, int(first))
            else:
                self.assertEqual(span.end, size - 1)

        check(given, body)

    def test_a_signed_command_verifies_and_any_change_breaks_it(self) -> None:
        st = strategies()
        signer = support.signer
        public = signer.public_key(support.SEED)
        name = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=1, max_size=12)
        given = st.tuples(name, st.integers(0, 99), st.integers(0, 9), name)

        def body(case: tuple[str, int, int, str]) -> None:
            option, rev, epoch, other = case
            payload = dict(support.resolve_payload(option), rev=rev)
            primary, fence = support.command_signer().sign_pair(
                "card_resolve",
                machine_uid="m-1",
                ledger_id=support.LEDGER,
                epoch=epoch,
                request_key="req-0001",
                expires_at_unix=1_800_000_030,
                payload=payload,
            )
            envelope = primary.envelope()
            self.assertTrue(signer.verify_command(public, envelope))
            self.assertTrue(signer.verify_command(public, fence.envelope()))
            if other != option:
                envelope["payload"] = dict(payload, option_key=other)
                self.assertFalse(signer.verify_command(public, envelope))
                envelope["header"] = dict(
                    envelope["header"],
                    payload_sha256=signer.payload_digest(envelope["payload"]),
                )
                self.assertFalse(signer.verify_command(public, envelope))

        check(given, body, examples=12)


if __name__ == "__main__":
    unittest.main()
