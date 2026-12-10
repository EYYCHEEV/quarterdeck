import contextlib
import json
import math
import os
import pathlib
import random
import shutil
import tempfile
import unittest
from collections.abc import Iterable, Iterator, Mapping

from comp2_uplink_support import KEY_ID, LEDGER_A, MACHINE, Signer
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from qd_cli.contracts import canonical_json
from qd_cli.envelope import (
    KIND_CHAT,
    KIND_RECEIPT,
    KIND_REPLY,
    STATE_DELIVERED,
    STATE_READ,
    chat_envelope,
    notice_envelope,
    reply_envelope,
)
from qd_cli.fsutil import sha256_hex
from qd_cli.home import HomeDeferredError, HomeRefusedError, HomeStoreError, StoredMedia
from qd_cli.journal import ANSWER, REPLY, Journal
from qd_cli.receipts import ReceiptError, ack, inbox
from qd_cli.reply import flush_reads, mark_read, owed
from qd_cli.reply_cmd import ReplyError, ReplyRequest, reply
from qd_cli.seat_dir import FaultHook, SeatDir, SeatError, no_fault
from qd_cli.sendq import flush, read_queue
from qd_cli.uplink import CARD_RESOLVE, CommandRejectedError, KeyRing, canonical_bytes, snapshot_digest, verify_command
from qd_cli.wire import KIND_MAIL_ACK

MAX_EXAMPLES_ENV = "QD_HYPOTHESIS_MAX_EXAMPLES"
DEFAULT_MAX_EXAMPLES = 120
SIGNED_MAX_EXAMPLES = 20
SEAT = "bot-a"
EPOCH = 1_796_847_000
NOW = EPOCH + 60
LEDGER = "00000000-0000-4000-8000-000000000001"
ACCEPT, REFUSE, DEFER, DOWN = "accept", "refuse", "defer", "down"
VERDICTS = (ACCEPT, REFUSE, DEFER, DOWN)
CHATS = tuple(f"m{number}" for number in range(5))
MAILS = ("mail-0", "<id-1@example.test>", "M2", "thread:3")
FAULT_POINTS = (
    "publish:created",
    "publish:written",
    "publish:file-fsynced",
    "publish:renamed",
    "publish:dir-fsynced",
    "journal:reply:before",
    "journal:reply:written",
    "journal:reply:fsynced",
    "journal:answer:before",
    "journal:answer:written",
    "journal:answer:fsynced",
    "remove:before",
    "remove:unlinked",
    "home:before",
    "home:accepted",
)
LEFTOVERS = {
    ".tmp-1-2-torn": b'{"id":"reply-c9","kind":"rep',
    "1-1-torn.json": b'{"answers":["m0"],"id":"reply-c9","kind":"rep',
    "2-2-list.json": b"[]\n",
    "3-3-empty.json": b"",
    "4-4-binary.json": b"\xff\xfe\x00",
    "5-5-note.txt": b"not a queue item\n",
}


def max_examples(env: Mapping[str, str]) -> int:
    return int(env.get(MAX_EXAMPLES_ENV) or DEFAULT_MAX_EXAMPLES)


PROPERTY = settings(
    max_examples=max_examples(os.environ),
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
SIGNED = settings(PROPERTY, max_examples=min(SIGNED_MAX_EXAMPLES, max_examples(os.environ)))
JSON_VALUES = st.recursive(
    st.none() | st.booleans() | st.integers(min_value=-(2**53), max_value=2**53) | st.text(max_size=8),
    lambda children: st.lists(children, max_size=4) | st.dictionaries(st.text(max_size=6), children, max_size=4),
    max_leaves=12,
)
JSON_OBJECTS = st.dictionaries(st.text(max_size=6).filter(lambda key: key != "digest"), JSON_VALUES, max_size=5)
SCRIPTS = st.lists(st.sampled_from(VERDICTS), min_size=1, max_size=4)
TARGETS = st.lists(st.integers(min_value=0, max_value=len(CHATS) - 1), min_size=1, max_size=3, unique=True)
PICKS = st.lists(st.integers(min_value=0, max_value=7), max_size=4)
READ_STEPS = st.lists(
    st.tuples(st.sampled_from(["read", "bump", "pull-a", "pull-b", "pull-c", DOWN, ACCEPT]), PICKS), max_size=10
)
ACK_STEPS = st.lists(st.tuples(st.integers(min_value=0, max_value=len(MAILS) - 1), SCRIPTS), max_size=10)
ANSWER_STEPS = st.lists(
    st.one_of(
        st.tuples(st.just("reply"), st.integers(min_value=0, max_value=3), TARGETS, SCRIPTS),
        st.tuples(st.sampled_from(["flush", "pull"]), st.just(0), st.just([]), SCRIPTS),
    ),
    max_size=12,
)
CRASHES = st.one_of(st.none(), st.tuples(st.sampled_from(FAULT_POINTS), st.integers(min_value=0, max_value=3)))
CRASH_STEPS = st.lists(
    st.tuples(
        st.sampled_from(["reply", "reply", "flush", "pull", "read"]),
        st.integers(min_value=0, max_value=5),
        st.sampled_from(VERDICTS),
        CRASHES,
    ),
    max_size=12,
)
PLANS = st.lists(
    st.lists(st.integers(min_value=0, max_value=len(CHATS) - 1), min_size=1, max_size=2, unique=True),
    min_size=6,
    max_size=6,
)


class SimulatedCrash(BaseException):
    pass


class CrashAt:
    def __init__(self, point: str, skip: int) -> None:
        self.point = point
        self.skip = skip

    def __call__(self, name: str) -> None:
        if name != self.point:
            return
        if self.skip == 0:
            raise SimulatedCrash(name)
        self.skip -= 1


class ScriptedHome:
    def __init__(self, inbound: Iterable[dict[str, object]] = ()) -> None:
        self.accepted: list[dict[str, object]] = []
        self.inbound = list(inbound)
        self.script: list[str] = []
        self.mood = ACCEPT
        self.fault: FaultHook = no_fault

    def plan(self, verdicts: Iterable[str]) -> None:
        self.script = list(verdicts)

    def fetch(self) -> list[dict[str, object]]:
        if (self.script[0] if self.script else self.mood) == DOWN:
            raise HomeStoreError("the home store is down")
        return [dict(item) for item in self.inbound]

    def send(self, item: Mapping[str, object]) -> None:
        if self.script:
            self.mood = self.script.pop(0)
        if self.mood == DOWN:
            raise HomeStoreError("the home store is down")
        self.fault("home:before")
        if item.get("id") not in self.accepted_ids():
            if self.mood == REFUSE:
                raise HomeRefusedError("bad_request")
            if self.mood == DEFER:
                raise HomeDeferredError("not_addressed")
            self.accepted.append(json.loads(canonical_json(dict(item))))
        self.fault("home:accepted")

    def put_media(self, _name: str, path: pathlib.Path, /) -> StoredMedia:
        data = path.read_bytes()
        return StoredMedia(sha256_hex(data), "application/octet-stream", len(data))

    def accepted_ids(self) -> set[object]:
        return {item["id"] for item in self.accepted}

    def of_kind(self, kind: str) -> list[dict[str, object]]:
        return [item for item in self.accepted if item["kind"] == kind]

    def reply_clients(self) -> set[str]:
        return {str(item["client_id"]) for item in self.of_kind(KIND_REPLY)}

    def answer_pairs(self) -> set[tuple[str, str]]:
        pairs = set()
        for item in self.of_kind(KIND_REPLY):
            answers = item["answers"]
            assert isinstance(answers, list)
            pairs.update((str(msg_id), str(item["client_id"])) for msg_id in answers)
        return pairs


@contextlib.contextmanager
def seat_folder() -> Iterator[pathlib.Path]:
    directory = pathlib.Path(tempfile.mkdtemp(prefix="qd2-prop-"))
    try:
        yield directory / "seats" / SEAT
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def open_seat(path: pathlib.Path, fault: FaultHook = no_fault) -> tuple[SeatDir, Journal]:
    seat = SeatDir(path, SEAT, fault)
    seat.init()
    return seat, Journal(seat.journal_path, fault)


def chats(ids: Iterable[str] = CHATS) -> list[dict[str, object]]:
    return [chat_envelope(msg_id, "captain", f"Question {msg_id}?", EPOCH) for msg_id in ids]


def seat_with_chats(path: pathlib.Path, ids: Iterable[str] = CHATS) -> tuple[SeatDir, Journal]:
    seat, journal = open_seat(path)
    for envelope in chats(ids):
        seat.publish_spool(envelope)
    return seat, journal


def journal_text(seat: SeatDir) -> str:
    try:
        return seat.journal_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def journal_rows(seat: SeatDir, verb: str) -> list[tuple[str, ...]]:
    rows = (line.split(" ") for line in journal_text(seat).splitlines())
    return [tuple(parts[2:]) for parts in rows if parts[0] == verb]


def answer_rows(seat: SeatDir) -> list[tuple[str, str]]:
    return [(row[0], row[1]) for row in journal_rows(seat, ANSWER)]


def replied_clients(seat: SeatDir) -> set[str]:
    return {row[0] for row in journal_rows(seat, REPLY)}


def unanswered(rows: Iterable[tuple[str, str]]) -> list[str]:
    answered = {msg_id for msg_id, _ in rows}
    return [msg_id for msg_id in CHATS if msg_id not in answered]


def queued_ids(seat: SeatDir) -> list[str]:
    return [item.item_id for item in read_queue(seat)[0]]


def refused_ids(seat: SeatDir) -> set[str]:
    try:
        names = os.listdir(seat.refused)
    except FileNotFoundError:
        return set()
    return {str(json.loads((seat.refused / name).read_text(encoding="utf-8"))["id"]) for name in names}


def spooled_chats(seat: SeatDir) -> list[str]:
    return [item.envelope.id for item in seat.list_spool().items if item.envelope.kind == KIND_CHAT]


def request_from(client: int, picks: Iterable[int]) -> ReplyRequest:
    return ReplyRequest(body=f"Answer from c{client}.", to=tuple(CHATS[pick] for pick in picks), client_id=f"c{client}")


def reordered(value: object, chooser: random.Random) -> object:
    if isinstance(value, dict):
        names = list(value)
        chooser.shuffle(names)
        return {name: reordered(value[name], chooser) for name in names}
    if isinstance(value, list):
        return [reordered(item, chooser) for item in value]
    return value


class ExampleBudgetProperties(unittest.TestCase):
    def test_the_example_budget_is_120_unless_the_environment_names_another(self) -> None:
        self.assertEqual(max_examples({}), 120)
        self.assertEqual(max_examples({MAX_EXAMPLES_ENV: ""}), 120)
        self.assertEqual(max_examples({MAX_EXAMPLES_ENV: "7"}), 7)
        self.assertEqual(PROPERTY.max_examples, max_examples(os.environ))
        self.assertEqual(SIGNED.max_examples, min(20, max_examples(os.environ)))


class ReceiptProperties(unittest.TestCase):
    @PROPERTY
    @given(count=st.integers(min_value=1, max_value=6), notices=st.integers(min_value=0, max_value=2), steps=READ_STEPS)
    def test_repeated_pulls_and_reads_never_double_queue_a_receipt_or_clear_what_is_owed(
        self, count: int, notices: int, steps: list[tuple[str, list[int]]]
    ) -> None:
        with seat_folder() as path:
            ids = [f"m{number}" for number in range(count)]
            notice_ids = [f"n{number}" for number in range(notices)]
            seat, journal = seat_with_chats(path, ids)
            home = ScriptedHome(chats(ids))
            for msg_id in notice_ids:
                seat.publish_spool(
                    notice_envelope(msg_id, "Decision needed", True, EPOCH, "main", "a42", "hold", LEDGER)
                )
            named: set[str] = set()
            before: set[str] = set()
            for action, picks in steps:
                if action in (DOWN, ACCEPT):
                    home.mood = action
                elif action == "bump":
                    seat.bump_gen()
                elif action == "read":
                    chosen = [ids[pick % count] for pick in picks]
                    self.assertEqual(mark_read(seat, journal, chosen, NOW), [])
                    flush_reads(seat, journal, home, chosen)
                    named.update(chosen)
                else:
                    listed = inbox(seat, journal, home, action[-1].upper(), NOW)
                    self.assertEqual([entry.msg_id for entry in listed.entries], [*ids, *notice_ids])
                    self.assertEqual({entry.msg_id for entry in listed.entries if entry.read}, named)
                    self.assertLessEqual(set(listed.delivered), set(ids) - named)
                    self.assertEqual(listed.delivered if action == "pull-a" else (), ())
                now_read = {msg_id for _, msg_id in journal.load().read}
                self.assertLessEqual(before, now_read)
                self.assertEqual(now_read, named)
                before = now_read
                waiting = seat.list_outbox()
                self.assertEqual(waiting.shadowed, ())
                self.assertEqual(len({item.envelope.id for item in waiting.items}), len(waiting.items))
                self.assertEqual((owed(seat, journal), spooled_chats(seat)), (ids, ids))
                for receipt in home.of_kind(KIND_RECEIPT):
                    self.assertIn(receipt["msg_id"], ids)
                    self.assertIn(receipt["state"], (STATE_DELIVERED, STATE_READ))
                    self.assertEqual(receipt["seat_id"], SEAT)
            home.mood = ACCEPT
            for _ in range(2):
                inbox(seat, journal, home, "B", NOW)
            receipts = home.of_kind(KIND_RECEIPT)
            self.assertEqual(seat.list_outbox().items, ())
            self.assertEqual({item["msg_id"] for item in receipts if item["state"] == STATE_READ}, named)
            delivered = {item["msg_id"] for item in receipts if item["state"] == STATE_DELIVERED}
            self.assertLessEqual(set(ids) - named, delivered)
            self.assertEqual(home.of_kind(KIND_REPLY), [])
            self.assertEqual((owed(seat, journal), journal_rows(seat, ANSWER)), (ids, []))

    @PROPERTY
    @given(steps=ACK_STEPS)
    def test_a_mail_acknowledgement_keeps_one_stable_id_and_never_vanishes(
        self, steps: list[tuple[int, list[str]]]
    ) -> None:
        with seat_folder() as path:
            seat, journal = seat_with_chats(path, ["m0"])
            home = ScriptedHome()
            told: dict[str, str] = {}
            asked: set[str] = set()
            for pick, script in steps:
                mail_id = MAILS[pick]
                home.plan(script)
                asked.add(mail_id)
                try:
                    ack_id = ack(seat, journal, home, mail_id, NOW)
                except ReceiptError:
                    self.assertNotEqual(refused_ids(seat), set())
                else:
                    self.assertEqual(told.setdefault(mail_id, ack_id), ack_id)
                items, copies = read_queue(seat)
                self.assertEqual(copies, [])
                known = {(str(item["mail_id"]), str(item["id"])) for item in home.of_kind(KIND_MAIL_ACK)}
                known |= {(str(item.raw["mail_id"]), item.item_id) for item in items}
                self.assertEqual(len({ack_id for _, ack_id in known}), len(known))
                self.assertEqual(len({mail for mail, _ in known}), len(known))
                self.assertLessEqual({mail for mail, _ in known}, asked)
                self.assertLessEqual(set(told.values()), {ack_id for _, ack_id in known} | refused_ids(seat))
                self.assertEqual((journal.size(), spooled_chats(seat)), (0, ["m0"]))
            home.plan([ACCEPT])
            flush(seat, journal, home)
            self.assertEqual(read_queue(seat), ([], []))
            taken = {str(item["id"]) for item in home.of_kind(KIND_MAIL_ACK)}
            self.assertLessEqual(set(told.values()), taken | refused_ids(seat))
            self.assertEqual(len(set(told.values())), len(told))


class AnswerProperties(unittest.TestCase):
    def check(self, seat: SeatDir, journal: Journal, home: ScriptedHome) -> None:
        rows = answer_rows(seat)
        self.assertEqual(len(rows), len(set(rows)))
        self.assertEqual(set(rows), home.answer_pairs())
        self.assertEqual(replied_clients(seat), home.reply_clients())
        waiting = unanswered(home.answer_pairs())
        self.assertEqual((owed(seat, journal), spooled_chats(seat)), (waiting, waiting))
        items, copies = read_queue(seat)
        self.assertEqual(copies, [])
        self.assertEqual(len({item.item_id for item in items}), len(items))

    @PROPERTY
    @given(steps=ANSWER_STEPS)
    def test_an_answer_is_journaled_only_for_a_reply_the_home_store_accepted(
        self, steps: list[tuple[str, int, list[int], list[str]]]
    ) -> None:
        with seat_folder() as path:
            seat, journal = seat_with_chats(path)
            home = ScriptedHome(chats())
            for action, client, picks, script in steps:
                home.plan(script)
                item_id = f"reply-c{client}"
                if action == "reply":
                    try:
                        made = reply(seat, journal, home, request_from(client, picks), NOW)
                    except ReplyError as refusal:
                        if "refused" in str(refusal):
                            self.assertIn(item_id, refused_ids(seat))
                    except SeatError:
                        self.assertIn(item_id, home.accepted_ids())
                    else:
                        self.assertIn(item_id, home.accepted_ids() if made.flushed else set(queued_ids(seat)))
                elif action == "flush":
                    result = flush(seat, journal, home)
                    self.assertLessEqual(set(result.sent), home.accepted_ids())
                    self.assertLessEqual(set(result.refused), refused_ids(seat))
                    self.assertFalse(set(result.sent) & set(queued_ids(seat)))
                else:
                    inbox(seat, journal, home, "B", NOW)
                self.check(seat, journal, home)
            home.plan([ACCEPT])
            flush(seat, journal, home)
            self.assertEqual(read_queue(seat), ([], []))
            self.check(seat, journal, home)

    @PROPERTY
    @given(
        targets=TARGETS, verdict=st.sampled_from((REFUSE, DEFER, DOWN)), repeats=st.integers(min_value=1, max_value=3)
    )
    def test_a_reply_the_home_store_never_takes_never_clears_a_message(
        self, targets: list[int], verdict: str, repeats: int
    ) -> None:
        with seat_folder() as path:
            seat, journal = seat_with_chats(path)
            home = ScriptedHome()
            home.mood = verdict
            flagged = set() if verdict == REFUSE else {CHATS[pick] for pick in targets}
            for _ in range(repeats):
                if verdict == REFUSE:
                    with self.assertRaises(ReplyError):
                        reply(seat, journal, home, request_from(1, targets), NOW)
                else:
                    self.assertFalse(reply(seat, journal, home, request_from(1, targets), NOW).flushed)
                listed = inbox(seat, journal, home, "A", NOW)
                self.assertEqual([entry.msg_id for entry in listed.entries], list(CHATS))
                self.assertEqual({entry.msg_id for entry in listed.entries if entry.reply_queued}, flagged)
                flush(seat, journal, home)
                self.assertEqual((owed(seat, journal), spooled_chats(seat)), (list(CHATS), list(CHATS)))
                self.assertEqual((journal_text(seat), home.accepted), ("", []))
            self.assertEqual(queued_ids(seat), [] if verdict == REFUSE else ["reply-c1"])
            self.assertEqual(refused_ids(seat), {"reply-c1"} if verdict == REFUSE else set())

    @PROPERTY
    @given(first=TARGETS, second=TARGETS, later=st.sampled_from((ACCEPT, DEFER, DOWN)))
    def test_a_client_id_reused_after_a_refusal_answers_only_what_the_accepted_reply_names(
        self, first: list[int], second: list[int], later: str
    ) -> None:
        with seat_folder() as path:
            seat, journal = seat_with_chats(path)
            home = ScriptedHome()
            home.mood = REFUSE
            with self.assertRaises(ReplyError):
                reply(seat, journal, home, request_from(1, first), NOW)
            home.mood = later
            reply(seat, journal, home, request_from(1, second), NOW)
            self.assertEqual(refused_ids(seat), {"reply-c1"})
            home.mood = ACCEPT
            flush(seat, journal, home)
            named = [CHATS[pick] for pick in second]
            self.assertEqual(answer_rows(seat), [(msg_id, "c1") for msg_id in named])
            self.assertEqual(owed(seat, journal), [msg_id for msg_id in CHATS if msg_id not in named])
            self.assertEqual([item["answers"] for item in home.of_kind(KIND_REPLY)], [named])


class CanonicalJsonProperties(unittest.TestCase):
    @PROPERTY
    @given(value=JSON_VALUES, seed=st.integers(min_value=0, max_value=2**32))
    def test_canonical_json_ignores_key_order_and_round_trips(self, value: object, seed: int) -> None:
        shuffled = reordered(value, random.Random(seed))
        encoded = canonical_json(value)
        self.assertEqual(encoded, canonical_json(shuffled))
        self.assertEqual(json.loads(encoded), value)
        self.assertEqual(canonical_json(json.loads(encoded)), encoded)
        self.assertEqual(canonical_bytes(shuffled), encoded.encode("utf-8"))
        self.assertNotIn("\n", encoded)

    @PROPERTY
    @given(value=JSON_VALUES, bad=st.sampled_from([math.nan, math.inf, -math.inf]), name=st.text(max_size=6))
    def test_a_number_no_json_has_is_never_encoded(self, value: object, bad: float, name: str) -> None:
        document = {name: [value, {"deep": bad}]}
        with self.assertRaises(ValueError):
            canonical_json(document)
        self.assertIsNone(canonical_bytes(document))
        self.assertIsNone(snapshot_digest(document))

    @PROPERTY
    @given(
        document=JSON_OBJECTS,
        stale=st.text(max_size=8),
        extra=JSON_VALUES,
        seed=st.integers(min_value=0, max_value=2**32),
    )
    def test_the_snapshot_digest_covers_everything_except_the_digest_key(
        self, document: dict[str, object], stale: str, extra: object, seed: int
    ) -> None:
        expected = sha256_hex(canonical_json(document).encode("utf-8"))
        shuffled = reordered(document, random.Random(seed))
        assert isinstance(shuffled, dict)
        self.assertEqual(snapshot_digest(document), expected)
        self.assertEqual(snapshot_digest({**document, "digest": stale}), expected)
        self.assertEqual(snapshot_digest({"digest": stale, **shuffled}), expected)
        self.assertNotEqual(snapshot_digest({**document, "\x00added": extra}), expected)

    @SIGNED
    @given(
        option=st.text(max_size=4),
        rev=st.integers(min_value=0, max_value=2**31),
        note=st.binary(max_size=16),
        seed=st.integers(min_value=0, max_value=2**32),
    )
    def test_a_signed_payload_verifies_in_any_key_order_and_fails_once_changed(
        self, option: str, rev: int, note: bytes, seed: int
    ) -> None:
        with seat_folder() as path:
            keys_dir = path.parent / "keys"
            signer = Signer()
            signer.pin(keys_dir)
            payload: dict[str, object] = {
                "ask_id": "a42",
                "note_sha256": sha256_hex(note),
                "offer_hash": sha256_hex(b"offer"),
                "option_key": option,
                "raw_card_id": "card-a42-3",
                "rev": rev,
            }
            command = signer.command(CARD_RESOLVE, payload, "rk-1")
            shuffled = reordered(command, random.Random(seed))
            verified = verify_command(shuffled, KeyRing(keys_dir), MACHINE)
            self.assertEqual(
                (verified.payload, verified.ledger_id, verified.header["key_id"]), (payload, LEDGER_A, KEY_ID)
            )
            for changed in ({**payload, "rev": rev + 1}, {**payload, "option_key": option + "x"}):
                with self.assertRaises(CommandRejectedError):
                    verify_command({**command, "payload": changed}, KeyRing(keys_dir), MACHINE)


class CrashRecoveryProperties(unittest.TestCase):
    def visible_queue_files(self, seat: SeatDir) -> list[str]:
        try:
            names = os.listdir(seat.queue)
        except FileNotFoundError:
            return []
        return [name for name in names if not name.startswith(".") and name.endswith(".json")]

    @PROPERTY
    @given(plans=PLANS, steps=CRASH_STEPS)
    def test_no_crash_loses_a_queued_reply_or_journals_one_the_home_store_never_took(
        self, plans: list[list[int]], steps: list[tuple[str, int, str, tuple[str, int] | None]]
    ) -> None:
        with seat_folder() as path:
            seat, journal = seat_with_chats(path)
            home = ScriptedHome(chats())
            promised: set[str] = set()
            for action, client, verdict, crash in steps:
                fault: FaultHook = no_fault if crash is None else CrashAt(*crash)
                seat, journal = open_seat(path, fault)
                home.fault = fault
                home.plan([verdict])
                with contextlib.suppress(SimulatedCrash, ReplyError, SeatError):
                    if action == "reply":
                        reply(seat, journal, home, request_from(client, plans[client]), NOW)
                        promised.add(f"reply-c{client}")
                    elif action == "flush":
                        flush(seat, journal, home)
                    elif action == "pull":
                        inbox(seat, journal, home, "B", NOW)
                    else:
                        wanted = [CHATS[pick] for pick in plans[client]]
                        mark_read(seat, journal, [msg_id for msg_id in wanted if msg_id in spooled_chats(seat)], NOW)
                home.fault = no_fault
                seat, journal = open_seat(path)
                rows = answer_rows(seat)
                self.assertEqual(len(rows), len(set(rows)))
                self.assertLessEqual(set(rows), home.answer_pairs())
                self.assertLessEqual(replied_clients(seat), home.reply_clients())
                items, copies = read_queue(seat)
                self.assertEqual(copies, [])
                self.assertEqual(len(items), len(self.visible_queue_files(seat)))
                self.assertLessEqual(
                    promised, {item.item_id for item in items} | home.accepted_ids() | refused_ids(seat)
                )
                self.assertEqual(owed(seat, journal), unanswered(rows))
                self.assertLessEqual(set(unanswered(rows)), set(spooled_chats(seat)))
            home.plan([ACCEPT])
            flush(seat, journal, home)
            rows = answer_rows(seat)
            self.assertEqual(len(rows), len(set(rows)))
            self.assertEqual(set(rows), home.answer_pairs())
            self.assertEqual(replied_clients(seat), home.reply_clients())
            self.assertEqual(read_queue(seat), ([], []))
            self.assertLessEqual(promised, home.accepted_ids() | refused_ids(seat))
            self.assertEqual((owed(seat, journal), spooled_chats(seat)), (unanswered(rows), unanswered(rows)))
            self.assertEqual(set(journal.load().answered), {msg_id for msg_id, _ in rows})
            settled = (journal_text(seat), len(home.accepted))
            flush(seat, journal, home)
            inbox(seat, journal, home, "A", NOW)
            self.assertEqual((journal_text(seat), len(home.accepted)), settled)

    @PROPERTY
    @given(
        leftovers=st.sets(st.sampled_from(sorted(LEFTOVERS))),
        foreign=st.booleans(),
        stranger=st.booleans(),
        targets=TARGETS,
        verdict=st.sampled_from((ACCEPT, DOWN, DEFER)),
    )
    def test_what_a_crash_leaves_in_the_queue_is_never_sent_and_never_blocks_a_real_reply(
        self, leftovers: set[str], foreign: bool, stranger: bool, targets: list[int], verdict: str
    ) -> None:
        with seat_folder() as path:
            seat, journal = seat_with_chats(path)
            home = ScriptedHome()
            queue = seat.private_dir(seat.queue)
            for name in leftovers:
                (queue / name).write_bytes(LEFTOVERS[name])
            if foreign:
                other = reply_envelope("Not mine.", "c7", ["m0"], "bot-b", 0, EPOCH)
                (queue / "6-6-foreign.json").write_text(canonical_json(other) + "\n", encoding="utf-8")
            if stranger:
                unknown = {**reply_envelope("Not a kind.", "c8", ["m1"], SEAT, 0, EPOCH), "kind": "receipt"}
                (queue / "7-7-kind.json").write_text(canonical_json(unknown) + "\n", encoding="utf-8")
            home.mood = verdict
            named = [CHATS[pick] for pick in targets]
            made = reply(seat, journal, home, request_from(1, targets), NOW)
            self.assertEqual(made.flushed, verdict == ACCEPT)
            home.mood = ACCEPT
            result = flush(seat, journal, home)
            self.assertEqual([item["id"] for item in home.accepted], ["reply-c1"])
            self.assertEqual(result.sent, () if verdict == ACCEPT else ("reply-c1",))
            self.assertEqual((result.refused, result.pending, result.reachable), ((), 0, True))
            self.assertEqual(answer_rows(seat), [(msg_id, "c1") for msg_id in named])
            self.assertEqual(owed(seat, journal), [msg_id for msg_id in CHATS if msg_id not in named])
            self.assertEqual(refused_ids(seat), set())


if __name__ == "__main__":
    unittest.main()
