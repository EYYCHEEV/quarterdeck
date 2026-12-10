import json
import os
import pathlib
import stat
import tempfile
import unittest
from collections.abc import Mapping

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

import support
from qd_cli.contracts import canonical_json, contract_problems, default_contracts_dir, validate_seat_notice
from qd_cli.envelope import KIND_CHAT, KIND_NOTICE, chat_envelope, notice_envelope, parse_envelope
from qd_cli.journal import ARITY, JournalState, parse_journal, parse_line
from qd_cli.reply import owed, reply
from qd_cli.seat_dir import Grace

MAX_EXAMPLES_ENV = "QD_HYPOTHESIS_MAX_EXAMPLES"
DEFAULT_MAX_EXAMPLES = 120


def max_examples(env: Mapping[str, str]) -> int:
    return int(env.get(MAX_EXAMPLES_ENV) or DEFAULT_MAX_EXAMPLES)


PROPERTY = settings(
    max_examples=max_examples(os.environ),
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
TOKENS = st.from_regex(r"[A-Za-z0-9][A-Za-z0-9._:@+=-]{0,15}", fullmatch=True)
TEXT = st.text(max_size=40)
UNSAFE_IDS = st.sampled_from(["", "has space", "new\nline", "-dash", ".dot", "x" * 129, "slash/y", "tab\tz", "é"])
NOTICES = st.builds(
    notice_envelope,
    msg_id=TOKENS,
    summary=TEXT,
    urgent=st.booleans(),
    created_at_unix=st.integers(min_value=0, max_value=2**40),
    fleet=TEXT,
    ask_id=st.one_of(st.none(), TEXT),
    event=TEXT,
    ledger_id=TEXT,
)
WRONG_TYPES = {
    "ask_id": st.one_of(st.integers(), st.booleans(), st.lists(st.integers(), max_size=1)),
    "created_at_unix": st.one_of(st.text(max_size=3), st.booleans(), st.floats(allow_nan=False), st.none()),
    "event": st.one_of(st.integers(), st.none(), st.booleans()),
    "fleet": st.one_of(st.integers(), st.none(), st.booleans()),
    "format": st.sampled_from(["seat-notice/2", "seat-chat/1", "", 1, None]),
    "id": st.one_of(UNSAFE_IDS, st.integers(), st.none()),
    "kind": st.sampled_from(["captain_chat", "system", "", 1, None]),
    "ledger_id": st.one_of(st.integers(), st.none(), st.booleans()),
    "summary": st.one_of(st.integers(), st.none(), st.booleans()),
    "urgent": st.sampled_from(["true", 0, 1, None]),
}
RECORDS = st.one_of(
    *[
        st.tuples(
            st.just(verb),
            st.integers(min_value=0, max_value=5),
            st.lists(TOKENS, min_size=arity - 1, max_size=arity - 1),
        )
        for verb, arity in ARITY.items()
    ]
)
GARBAGE = st.one_of(
    st.text(alphabet=st.characters(blacklist_characters="\n", blacklist_categories=("Cs",)), max_size=30),
    st.builds(
        lambda verb, rest: f"{verb} x {rest}",
        st.sampled_from(sorted(ARITY)),
        TEXT.map(lambda text: text.replace("\n", " ")),
    ),
    st.builds(lambda record: f"{record[0]} {record[1]} " + " ".join(record[2]) + " extra", RECORDS),
    st.builds(lambda record: f"{record[0]} {record[1]}", RECORDS),
).filter(lambda line: parse_line(line) is None)


def line_of(record: tuple[str, int, list[str]]) -> str:
    return " ".join((record[0], str(record[1]), *record[2]))


def state_of(records: list[tuple[str, int, list[str]]]) -> JournalState:
    state = JournalState()
    for verb, gen, args in records:
        state.apply(verb, gen, list(args))
    return state


class SeatNoticeProperties(unittest.TestCase):
    def test_the_golden_sample_is_a_valid_notice(self) -> None:
        data = (default_contracts_dir() / "seat-notice-1.json").read_bytes()
        self.assertEqual(validate_seat_notice(json.loads(data)), [])
        envelope = parse_envelope(data)
        assert envelope is not None
        self.assertEqual((envelope.id, envelope.kind, envelope.urgent), ("notice-main-a42-1", KIND_NOTICE, True))
        self.assertEqual((envelope.sender, envelope.text), ("sfleet:main", "Decision needed for a42"))

    @PROPERTY
    @given(NOTICES)
    def test_every_well_formed_notice_is_accepted_and_round_trips(self, notice: dict[str, object]) -> None:
        self.assertEqual(validate_seat_notice(notice), [])
        envelope = parse_envelope((canonical_json(notice) + "\n").encode("utf-8"))
        assert envelope is not None
        self.assertEqual(envelope.raw, notice)
        self.assertEqual((envelope.id, envelope.kind, envelope.urgent), (notice["id"], KIND_NOTICE, notice["urgent"]))

    @PROPERTY
    @given(NOTICES, st.data())
    def test_any_single_wrong_field_is_rejected(self, notice: dict[str, object], data: st.DataObject) -> None:
        key = data.draw(st.sampled_from(sorted(notice)))
        action = data.draw(st.sampled_from(["drop", "retype", "extra"]))
        broken = dict(notice)
        if action == "drop":
            del broken[key]
        elif action == "retype":
            broken[key] = data.draw(WRONG_TYPES[key])
        else:
            broken[data.draw(TOKENS.filter(lambda name: name not in notice))] = data.draw(TEXT)
        self.assertNotEqual(validate_seat_notice(broken), [], broken)
        self.assertIsNone(parse_envelope(json.dumps(broken).encode("utf-8")))

    @PROPERTY
    @given(st.one_of(st.none(), st.integers(), st.text(max_size=5), st.lists(st.integers(), max_size=2)))
    def test_a_non_object_is_rejected(self, value: object) -> None:
        self.assertNotEqual(validate_seat_notice(value), [])
        self.assertIsNone(parse_envelope(json.dumps(value).encode("utf-8")))


class SeatDirProperties(unittest.TestCase):
    def golden(self) -> dict[str, object]:
        value = json.loads((default_contracts_dir() / "seat-dir-1.json").read_text(encoding="utf-8"))
        assert isinstance(value, dict)
        return value

    def test_the_golden_sample_is_valid(self) -> None:
        self.assertEqual(contract_problems("seat-dir-1.json", self.golden()), [])

    @PROPERTY
    @given(st.data())
    def test_any_single_change_to_the_contract_is_rejected(self, data: st.DataObject) -> None:
        contract = self.golden()
        entries = dict(contract["entries"]) if isinstance(contract["entries"], dict) else {}
        action = data.draw(
            st.sampled_from(["drop_entry", "add_entry", "change_kind", "mode_dir", "mode_file", "format"])
        )
        if action == "drop_entry":
            del entries[data.draw(st.sampled_from(sorted(entries)))]
        elif action == "add_entry":
            entries[data.draw(TOKENS.filter(lambda name: name not in entries))] = "file"
        elif action == "change_kind":
            name = data.draw(st.sampled_from(sorted(entries)))
            entries[name] = data.draw(
                st.sampled_from(["file", "dir", "lock", "socket"]).filter(lambda kind: kind != entries[name])
            )
        elif action == "format":
            contract["format"] = data.draw(st.sampled_from(["seat-dir/2", "", "seat-notice/1"]))
        else:
            contract[action] = data.draw(st.sampled_from(["0755", "0644", "0777", "700", 448]))
        contract["entries"] = entries
        self.assertNotEqual(contract_problems("seat-dir-1.json", contract), [])

    @PROPERTY
    @given(
        st.lists(
            st.sampled_from(["gen", "owner", "grace", "beat", "arm_failed", "journal", "lock", "spool", "outbox"]),
            max_size=12,
        )
    )
    def test_any_sequence_of_seat_operations_stays_inside_the_contract(self, operations: list[str]) -> None:
        contract = self.golden()
        entries = contract["entries"]
        assert isinstance(entries, dict)
        with tempfile.TemporaryDirectory(prefix="qd-prop-") as tmp:
            world = support.World(pathlib.Path(tmp))
            seat = world.seat
            for number, operation in enumerate(operations):
                if operation == "gen":
                    seat.bump_gen()
                elif operation == "owner":
                    world.session_start()
                elif operation == "grace":
                    seat.write_grace(Grace(until_unix=number, reason="restart"))
                elif operation == "beat":
                    seat.touch_beat()
                elif operation == "arm_failed":
                    seat.write_arm_failed(number, seat.read_gen())
                elif operation == "journal":
                    world.journal.append("read", seat.read_gen(), f"m-{number}")
                elif operation == "lock":
                    os.close(seat.try_lock() or -1)
                elif operation == "spool":
                    world.chat(f"m-{number}")
                else:
                    seat.publish_outbox(chat_envelope(f"m-{number}", "captain", "x", 1))
            for entry in seat.path.iterdir():
                mode = entry.lstat().st_mode
                kind = "dir" if stat.S_ISDIR(mode) else "lock" if entry.name == "waiter.lock" else "file"
                self.assertEqual(entries.get(entry.name), kind, entry.name)
                expected = contract["mode_dir"] if kind == "dir" else contract["mode_file"]
                self.assertEqual(f"{stat.S_IMODE(mode):04o}", expected, entry.name)
            for folder in (seat.spool, seat.outbox):
                for entry in folder.iterdir():
                    self.assertEqual(stat.S_IMODE(entry.lstat().st_mode), 0o600)
                    self.assertFalse(entry.name.startswith("."))


class SpoolProperties(unittest.TestCase):
    @PROPERTY
    @given(
        st.lists(st.tuples(st.sampled_from(["a", "b", "c", "d", "e"]), TEXT, st.booleans()), max_size=14),
        st.lists(
            st.tuples(st.sampled_from([".tmp-1-2-x", ".hidden.json", "note.txt", "9-9-bad.json"]), TEXT), max_size=4
        ),
    )
    def test_readers_see_each_id_once_in_publish_order(
        self, messages: list[tuple[str, str, bool]], junk: list[tuple[str, str]]
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="qd-prop-") as tmp:
            world = support.World(pathlib.Path(tmp))
            for name, text in junk:
                (world.seat.spool / name).write_text(text, encoding="utf-8")
            for msg_id, text, as_chat in messages:
                if as_chat:
                    world.chat(msg_id, text)
                else:
                    world.notice(msg_id, summary=text)
            view = world.seat.list_spool()
            first: dict[str, tuple[str, str]] = {}
            for msg_id, text, as_chat in messages:
                first.setdefault(msg_id, (KIND_CHAT if as_chat else KIND_NOTICE, text))
            seen = [(item.envelope.id, (item.envelope.kind, item.envelope.text)) for item in view.items]
            self.assertEqual(seen, list(first.items()))
            self.assertEqual(len(view.shadowed), len(messages) - len(first))
            self.assertEqual(view.invalid, sum(1 for name in {name for name, _ in junk} if name == "9-9-bad.json"))
            for item in (*view.items, *view.shadowed):
                data = item.path.read_bytes()
                self.assertEqual(data, (canonical_json(json.loads(data)) + "\n").encode("utf-8"))

    @PROPERTY
    @given(st.integers(min_value=0, max_value=9), TEXT, st.integers(min_value=1, max_value=3))
    def test_a_crash_at_any_boundary_never_shows_a_partial_or_duplicate_message(
        self, crash_index: int, text: str, retries: int
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="qd-prop-") as tmp:
            world = support.World(pathlib.Path(tmp))
            count = 0

            def fault(name: str) -> None:
                nonlocal count
                count += 1
                if count - 1 == crash_index:
                    raise support.SimulatedCrash(name)

            world.reopen(fault)
            for _ in range(retries):
                try:
                    world.chat("m-1", text)
                except support.SimulatedCrash:
                    view = world.seat.list_spool()
                    self.assertIn([item.envelope.text for item in view.items], ([], [text]))
            world.reopen()
            world.chat("m-1", text)
            view = world.seat.list_spool()
            self.assertEqual([(item.envelope.id, item.envelope.text) for item in view.items], [("m-1", text)])
            self.assertEqual(view.invalid, 0)


class JournalProperties(unittest.TestCase):
    @PROPERTY
    @given(st.lists(st.one_of(RECORDS, GARBAGE), max_size=30))
    def test_garbage_between_records_changes_nothing(self, rows: list[object]) -> None:
        records = [row for row in rows if isinstance(row, tuple)]
        lines = [line_of(row) if isinstance(row, tuple) else str(row) for row in rows]
        data = "".join(line + "\n" for line in lines).encode("utf-8", errors="replace")
        self.assertEqual(parse_journal(data), state_of(records))

    @PROPERTY
    @given(st.lists(RECORDS, max_size=20), st.data())
    def test_a_torn_tail_never_counts_and_the_next_append_survives_it(
        self, records: list[tuple[str, int, list[str]]], data: st.DataObject
    ) -> None:
        whole = "".join(line_of(record) + "\n" for record in records).encode("utf-8")
        cut = data.draw(st.integers(min_value=0, max_value=len(whole)))
        complete = whole[:cut].count(b"\n")
        self.assertEqual(parse_journal(whole[:cut]), state_of(records[:complete]))
        added = data.draw(RECORDS)
        with tempfile.TemporaryDirectory(prefix="qd-prop-") as tmp:
            world = support.World(pathlib.Path(tmp))
            world.journal.path.write_bytes(whole[:cut])
            world.journal.append(added[0], added[1], *added[2])
            self.assertEqual(world.journal.load(), state_of([*records[:complete], added]))

    @PROPERTY
    @given(st.lists(RECORDS, max_size=12), st.lists(RECORDS, max_size=12), st.randoms(use_true_random=False))
    def test_facts_do_not_depend_on_how_two_writers_interleave(
        self,
        first: list[tuple[str, int, list[str]]],
        second: list[tuple[str, int, list[str]]],
        rng: object,
    ) -> None:
        assert hasattr(rng, "random")
        left, right = list(first), list(second)
        merged = []
        while left or right:
            source = left if left and (not right or rng.random() < 0.5) else right
            merged.append(source.pop(0))
        with tempfile.TemporaryDirectory(prefix="qd-prop-") as tmp:
            world = support.World(pathlib.Path(tmp))
            for verb, gen, args in merged:
                world.journal.append(verb, gen, *args)
            state = world.journal.load()
        plain = state_of([*first, *second])
        self.assertEqual(state.read, plain.read)
        self.assertEqual(state.done, plain.done)
        self.assertEqual(state.answered, plain.answered)
        self.assertEqual(state.completed, plain.completed)
        self.assertEqual(state.failed, plain.failed)
        self.assertEqual(state.fenced, plain.fenced)
        self.assertEqual(sorted(state.offers, key=repr), sorted(plain.offers, key=repr))


class ExampleBudgetProperties(unittest.TestCase):
    def test_the_example_budget_is_120_unless_the_environment_names_another(self) -> None:
        self.assertEqual(max_examples({}), 120)
        self.assertEqual(max_examples({MAX_EXAMPLES_ENV: ""}), 120)
        self.assertEqual(max_examples({MAX_EXAMPLES_ENV: "7"}), 7)
        self.assertEqual(PROPERTY.max_examples, max_examples(os.environ))


class AnswersProperties(unittest.TestCase):
    @PROPERTY
    @given(
        st.lists(st.integers(min_value=0, max_value=2), max_size=4),
        st.integers(min_value=0, max_value=2),
        st.integers(min_value=0, max_value=2),
        st.integers(min_value=0, max_value=2),
        st.data(),
    )
    def test_answers_are_filled_in_only_for_exactly_one_offered_unanswered_chat(
        self, invocations: list[int], notices: int, stale: int, answered: int, data: st.DataObject
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="qd-prop-") as tmp:
            world = support.World(pathlib.Path(tmp))
            world.session_start()
            journal = world.journal
            for number in range(stale):
                world.chat(f"old-{number}")
                journal.append("offer", 0, "t0-1", "t0-1-i0", f"old-{number}")
            for number in range(stale):
                world.chat(f"closed-{number}")
                journal.append("turn_open", 1, "t1-1")
                journal.append("offer", 1, "t1-1", "t1-1-i0", f"closed-{number}")
                journal.append("turn_close", 1, "t1-1")
            journal.append("turn_open", 1, "t1-9")
            offered = []
            for inv, inv_number in enumerate(invocations):
                msg_id = f"m-{inv}"
                world.chat(msg_id)
                journal.append("offer", 1, "t1-9", f"t1-9-i{inv_number}", msg_id)
                offered.append(msg_id)
            for number in range(notices):
                world.notice(f"n-{number}")
                journal.append("offer", 1, "t1-9", "t1-9-i0", f"n-{number}")
            for msg_id in offered[:answered]:
                journal.append("answer", 1, msg_id, "c-earlier")
            candidates = offered[answered:]
            before = owed(world.seat, journal)
            to = data.draw(
                st.one_of(st.none(), st.lists(st.sampled_from(before), unique=True) if before else st.just([]))
            )
            result = reply(world.seat, journal, world.home, "ok", to, "c-new", 1)
            inferred = candidates if len(candidates) == 1 else []
            expected = inferred if to is None else to
            self.assertEqual(list(result.answers), expected)
            self.assertEqual(list(result.candidates), candidates)
            self.assertEqual(world.home.replies["c-new"]["answers"], expected)
            self.assertEqual(owed(world.seat, journal), [msg_id for msg_id in before if msg_id not in expected])
            self.assertFalse(set(result.answers) & {f"n-{number}" for number in range(notices)})
            if to is None:
                self.assertFalse(set(result.answers) & set(before) - set(offered))
