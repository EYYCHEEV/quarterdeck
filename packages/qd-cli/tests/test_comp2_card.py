import dataclasses
import json
import pathlib
import sys
import unittest

sys.path[:0] = [str(pathlib.Path(__file__).resolve().parent), str(pathlib.Path(__file__).resolve().parents[1])]

from comp2_support import NOW, SEAT, CrashAt, PassAt, SeatCase, SimulatedCrash, chat

from qd_cli.card_cmd import CATEGORIES, MAX_NUMBER, CardError, CardRequest, CardResult, create_card
from qd_cli.journal import Journal
from qd_cli.seat_dir import SeatDir
from qd_cli.sendq import FlushResult, flush
from qd_cli.wire import KIND_CARD

TITLE = "Ship the door fix today?"
ABOUT = "The service that opens the shop door for deliveries."
CONTEXT = "The fix is ready.\nNothing else waits on it."
PICK_WHY = "The fix passed every test and the change is small."
OPTIONS = ("Ship it now", "Hold it for review", "Drop the fix")
SAMPLE = CardRequest(
    title=TITLE,
    options=OPTIONS,
    pick="A",
    pick_why=PICK_WHY,
    project="Door service",
    about=ABOUT,
    context=CONTEXT,
    categories=("try-it",),
    client_id="c1",
    number=7,
)
SAMPLE_CARD = {
    "about": ABOUT,
    "category": ["try-it"],
    "context": CONTEXT,
    "door": "two-way",
    "id": "bot-a-7",
    "lane": SEAT,
    "options": [
        {"label": "A. Ship it now", "pick": True},
        {"label": "B. Hold it for review", "pick": False},
        {"label": "C. Drop the fix", "pick": False},
    ],
    "pick_why": PICK_WHY,
    "project": "Door service",
    "title": TITLE,
}
HIDDEN = "hidden, control or direction-changing characters"
GUARDED = "looks like an address or a key"
INTERNAL = "reads like an internal name"
ONE_LINE = "must be one non-empty line"
MARKS = ("\r", "\x1b", "\x7f", "\x85", "\u061c", "\u200b", "\u200e", "\u2028", "\u2029", "\u202e", "\u2066", "\ufeff")
COMMAND = (
    "--title",
    TITLE,
    "--project",
    "Door service",
    "--about",
    ABOUT,
    "--context",
    CONTEXT,
    "--option",
    "Ship it now",
    "--option",
    "Hold it for review",
    "--pick",
    "A",
    "--pick-why",
    PICK_WHY,
    "--category",
    "try-it",
    "--number",
    "7",
    "--client-id",
    "c1",
)


class CardCase(SeatCase):
    def ask(self, **changes: object) -> CardResult:
        return create_card(self.seat, self.journal, self.home, dataclasses.replace(SAMPLE, **changes), NOW)

    def refusal(self, **changes: object) -> str:
        try:
            self.ask(**changes)
        except CardError as error:
            return str(error)
        return ""

    def sent_card(self) -> dict[str, object]:
        card = self.home.sent_kinds(KIND_CARD)[-1]["card"]
        assert isinstance(card, dict)
        return card

    def labels(self) -> list[str]:
        options = self.sent_card()["options"]
        assert isinstance(options, list)
        return [option["label"] for option in options]

    def flush(self) -> FlushResult:
        return flush(self.seat, self.journal, self.home)

    def nothing_left(self) -> None:
        self.assertEqual(
            (self.home.sent, self.queued(), self.refused(), self.names(self.seat.outbox)), ([], [], [], [])
        )


class CardShapeTest(CardCase):
    def test_a_card_reaches_the_home_in_the_whole_card_1_shape(self) -> None:
        result = self.ask()
        self.assertEqual((result.card_id, result.flushed), ("bot-a-7", True))
        self.assertEqual(
            self.home.sent,
            [
                {
                    "at_unix": NOW,
                    "card": SAMPLE_CARD,
                    "format": "card/1",
                    "gen": 0,
                    "id": "card-bot-a-7",
                    "kind": "card",
                    "seat_id": SEAT,
                }
            ],
        )

    def test_the_words_ride_along_as_the_note(self) -> None:
        note = "The fix passed **99 of 99** tests.\n\n```\nbefore  ->  after\n```\n\n"
        self.ask(note=note)
        self.assertEqual(self.sent_card(), {**SAMPLE_CARD, "note": note.rstrip()})
        self.ask(note="  \n", number=8)
        self.assertNotIn("note", self.sent_card())

    def test_the_lane_is_the_seat_unless_one_is_named(self) -> None:
        self.ask(lane=" Launch ")
        self.assertEqual(self.sent_card()["lane"], "Launch")
        self.ask(lane="  ", number=8)
        self.assertEqual(self.sent_card()["lane"], SEAT)

    def test_a_card_names_everything_the_captains_card_list_files_it_under(self) -> None:
        self.ask()
        filed_under = [self.sent_card().get(field) for field in ("id", "project", "lane", "title")]
        self.assertEqual(filed_under, ["bot-a-7", "Door service", SEAT, TITLE])

    def test_two_to_four_options_are_lettered_in_order_with_exactly_one_pick(self) -> None:
        for count, pick in ((2, "B"), (3, "C"), (4, "D")):
            with self.subTest(count=count):
                self.ask(options=tuple(f"Take path {'abcd'[n]}" for n in range(count)), pick=pick, number=count)
                self.assertEqual([label[:3] for label in self.labels()], [f"{letter}. " for letter in "ABCD"[:count]])
                options = self.sent_card()["options"]
                assert isinstance(options, list)
                self.assertEqual([option["pick"] for option in options], [letter == pick for letter in "ABCD"[:count]])

    def test_option_words_are_folded_onto_one_line(self) -> None:
        self.ask(options=("  Ship   it\n now ", "Hold\tit"))
        self.assertEqual(self.labels(), ["A. Ship it now", "B. Hold it"])

    def test_the_outer_spaces_of_each_field_are_dropped(self) -> None:
        self.ask(
            title=f"  {TITLE}\n",
            about=f" {ABOUT} ",
            context=f"\n{CONTEXT}\n",
            pick_why=f" {PICK_WHY}\n",
            project=" Door service ",
        )
        self.assertEqual(self.sent_card(), SAMPLE_CARD)

    def test_the_door_and_the_categories_are_carried(self) -> None:
        self.ask(door="one-way", categories=("high-risk", "your-hands"))
        card = self.sent_card()
        self.assertEqual((card["door"], card["category"]), ("one-way", ["high-risk", "your-hands"]))

    def test_the_card_records_the_session_it_was_asked_in(self) -> None:
        self.seat.bump_gen()
        self.ask()
        self.assertEqual(self.home.sent[0]["gen"], 1)

    def test_a_card_never_touches_chat_debt_or_the_journal(self) -> None:
        self.offered(chat("m1"))
        before = self.lines()
        self.ask()
        self.assertEqual((self.owed(), self.spool_ids(), self.lines()), (["m1"], ["m1"], before))
        self.assertEqual(self.names(self.seat.outbox), [])


class CardIdTest(CardCase):
    def other_seat(self, seat_id: str) -> tuple[SeatDir, Journal]:
        seat = SeatDir(self.tmp / "seats" / seat_id, seat_id)
        seat.init()
        return seat, Journal(seat.journal_path)

    def test_the_id_is_the_seat_name_and_the_chosen_number(self) -> None:
        for number in (1, 42, MAX_NUMBER):
            with self.subTest(number=number):
                self.assertEqual(self.ask(number=number).card_id, f"bot-a-{number}")
                self.assertEqual(self.home.sent[-1]["id"], f"card-bot-a-{number}")
                self.assertEqual(self.sent_card()["id"], f"bot-a-{number}")

    def test_without_a_number_the_client_id_fixes_the_id(self) -> None:
        self.home.down = True
        first, again, other = self.ask(number=None), self.ask(number=None), self.ask(number=None, client_id="c2")
        self.assertRegex(first.card_id, r"^bot-a-[1-9][0-9]{0,8}$")
        self.assertRegex(other.card_id, r"^bot-a-[1-9][0-9]{0,8}$")
        self.assertEqual(first.card_id, again.card_id)
        self.assertNotEqual(first.card_id, other.card_id)
        self.assertEqual([item["id"] for item in self.queued()], [f"card-{first.card_id}", f"card-{other.card_id}"])

    def test_without_a_client_id_each_card_gets_its_own_id(self) -> None:
        first, second = self.ask(number=None, client_id=None), self.ask(number=None, client_id=None)
        self.assertNotEqual(first.card_id, second.card_id)
        self.assertEqual(len(self.home.sent), 2)

    def test_the_id_starts_with_the_name_of_the_seat_that_asks(self) -> None:
        seat, journal = self.other_seat("bot-b")
        made = create_card(seat, journal, self.home, dataclasses.replace(SAMPLE, number=None), NOW)
        self.assertRegex(made.card_id, r"^bot-b-[1-9][0-9]{0,8}$")
        self.assertEqual((self.home.sent[0]["seat_id"], self.sent_card()["id"]), ("bot-b", made.card_id))

    def test_a_number_out_of_range_is_refused(self) -> None:
        for number in (0, -1, MAX_NUMBER + 1):
            with self.subTest(number=number):
                self.assertIn(f"the card number must be 1 to {MAX_NUMBER}", self.refusal(number=number))
        self.nothing_left()

    def test_an_id_longer_than_the_card_checker_takes_is_refused(self) -> None:
        seat, journal = self.other_seat("bot-" + "a" * 24)
        with self.assertRaisesRegex(CardError, "longer than 32 characters; pass a smaller --number"):
            create_card(seat, journal, self.home, dataclasses.replace(SAMPLE, number=MAX_NUMBER), NOW)
        self.assertEqual(self.home.sent, [])
        self.assertEqual(create_card(seat, journal, self.home, SAMPLE, NOW).card_id, "bot-" + "a" * 24 + "-7")

    def test_a_seat_that_is_not_named_like_a_bot_cannot_ask(self) -> None:
        for seat_id in ("seat_bot-a", "Bot-a", "9bot", "bot.a", "b" * 33):
            with self.subTest(seat_id=seat_id):
                seat, journal = self.other_seat(seat_id)
                with self.assertRaisesRegex(CardError, "a seat id that is a bot name"):
                    create_card(seat, journal, self.home, SAMPLE, NOW)
                self.assertEqual((self.home.sent, self.names(seat.queue)), ([], []))

    def test_client_ids_the_hosted_home_would_drop_are_refused(self) -> None:
        for client_id in ("c.1", "turn:1@bot-a", "c" * 81, "has space", "c_1", "-c1"):
            with self.subTest(client_id=client_id):
                self.assertIn("the client id must be 1 to 80", self.refusal(client_id=client_id))
        self.nothing_left()


class CardRuleTest(CardCase):
    def test_a_card_needs_two_to_four_options_and_a_pick_among_them(self) -> None:
        cases: dict[str, tuple[dict[str, object], str]] = {
            "no options": ({"options": ()}, "a card needs 2 to 4 options"),
            "one option": ({"options": ("Ship it now",)}, "a card needs 2 to 4 options"),
            "five options": ({"options": ("One", "Two", "Three", "Four", "Five")}, "a card needs 2 to 4 options"),
            "pick beyond the options": ({"pick": "D"}, "the pick must be the letter of one of the options"),
            "lower case pick": ({"pick": "a"}, "the pick must be the letter of one of the options"),
            "pick by words": ({"pick": "Ship it now"}, "the pick must be the letter of one of the options"),
            "no pick": ({"pick": ""}, "the pick must be the letter of one of the options"),
            "two letters": ({"pick": "AB"}, "the pick must be the letter of one of the options"),
            "empty option": ({"options": ("Ship it now", "  ")}, "each option needs one line"),
            "long option": ({"options": ("Ship it now", "x" * 118)}, "each option needs one line of at most 120"),
        }
        for name, (changes, problem) in cases.items():
            with self.subTest(name=name):
                self.assertIn(problem, self.refusal(**changes))
        self.nothing_left()
        self.ask(options=("Ship it now", "x" * 117))
        self.assertEqual(len(self.labels()[1]), 120)

    def test_the_category_and_the_door_come_from_the_fixed_lists(self) -> None:
        cases: dict[str, tuple[dict[str, object], str]] = {
            "no category": ({"categories": ()}, "the category must be one or two different values"),
            "unknown category": ({"categories": ("urgent",)}, "the category must be one or two different values"),
            "repeated category": ({"categories": ("try-it", "try-it")}, "the category must be one or two different"),
            "three categories": ({"categories": CATEGORIES[:3]}, "the category must be one or two different values"),
            "unknown door": ({"door": "revolving"}, "the door must be one of two-way, one-way"),
            "underscore door": ({"door": "one_way"}, "the door must be one of two-way, one-way"),
        }
        for name, (changes, problem) in cases.items():
            with self.subTest(name=name):
                self.assertIn(problem, self.refusal(**changes))
        self.nothing_left()
        for number, category in enumerate(CATEGORIES, 1):
            self.ask(categories=(category,), number=number)
        self.assertEqual(len(self.home.sent), len(CATEGORIES))

    def test_each_line_field_must_be_one_line_within_its_length(self) -> None:
        cases: dict[str, tuple[dict[str, object], str]] = {
            "empty title": ({"title": "  "}, f"the title {ONE_LINE}"),
            "two-line title": ({"title": "Ship the fix\ntoday?"}, f"the title {ONE_LINE}"),
            "long title": ({"title": "x" * 71}, "the title is longer than 70 characters"),
            "wide title": ({"title": "\U0001f600" * 36}, "the title is longer than 70 characters"),
            "empty project": ({"project": ""}, f"the project {ONE_LINE}"),
            "two-line project": ({"project": "Door\nservice"}, f"the project {ONE_LINE}"),
            "two-line lane": ({"lane": "Launch\nReview"}, f"the lane {ONE_LINE}"),
            "empty about": ({"about": " "}, f"the about {ONE_LINE}"),
            "two-line about": ({"about": "The door.\nThe shop."}, f"the about {ONE_LINE}"),
            "long about": ({"about": "x" * 201}, "the about line is longer than 200 characters"),
            "empty context": ({"context": " \n "}, "the context must be 1 to 3 lines"),
            "four-line context": ({"context": "One.\nTwo.\nThree.\nFour."}, "the context must be 1 to 3 lines"),
            "no reason": ({"pick_why": " "}, "the pick needs a reason of at most 300 characters"),
            "long reason": ({"pick_why": "x" * 301}, "the pick needs a reason of at most 300 characters"),
        }
        for name, (changes, problem) in cases.items():
            with self.subTest(name=name):
                self.assertIn(problem, self.refusal(**changes))
        self.nothing_left()
        self.ask(
            title="x" * 70,
            about="x" * 200,
            pick_why="x" * 300,
            context="One.\n\nTwo.\n\nThree.",
        )
        self.ask(title="\U0001f600" * 35, number=8)
        self.assertEqual(len(self.home.sent), 2)

    def test_every_problem_is_named_at_once(self) -> None:
        problems = self.refusal(title="", options=("Only one",), categories=(), door="revolving")
        for part in (
            f"the title {ONE_LINE}",
            "a card needs 2 to 4 options",
            "the category must be",
            "the door must be",
        ):
            self.assertIn(part, problems)

    def test_hidden_or_direction_changing_characters_never_reach_the_captain(self) -> None:
        for mark in MARKS:
            for field in ("title", "project", "lane", "about", "context", "pick_why", "note"):
                with self.subTest(mark=ascii(mark), field=field):
                    self.assertNotEqual(self.refusal(**{field: f"Ship the{mark}door fix"}), "")
            with self.subTest(mark=ascii(mark), field="options"):
                self.fresh_seat()
                if not self.refusal(options=(f"Ship{mark}it now", "Hold it")):
                    self.assertNotIn(mark, json.dumps(self.home.sent, ensure_ascii=False))

    def test_escape_and_direction_marks_in_the_title_or_an_option_are_refused(self) -> None:
        for mark in ("\x1b", "\u202e", "\u200e", "\u2066", "\ufeff", "\u200b"):
            with self.subTest(mark=ascii(mark)):
                self.assertIn(HIDDEN, self.refusal(title=f"Ship the{mark}door fix"))
                self.assertIn(HIDDEN, self.refusal(options=(f"Ship{mark}it now", "Hold it")))
        for mark in ("\r", "\u2028", "\u2029", "\x85"):
            with self.subTest(mark=ascii(mark)):
                self.assertNotEqual(self.refusal(title=f"Ship the{mark}door fix"), "")
        self.nothing_left()

    def test_line_breaks_and_tabs_are_allowed_where_text_runs_over_lines(self) -> None:
        self.ask(context="One.\n\tTwo.", pick_why="First reason.\nSecond reason.", note="Step one.\n\tStep two.")
        self.assertEqual(self.sent_card()["note"], "Step one.\n\tStep two.")


class CardCheckerTest(CardCase):
    def test_text_that_looks_like_an_address_or_a_key_is_refused_anywhere(self) -> None:
        samples = {
            "ipv4": "192.0.2.1",
            "ipv6": "2001:db8::1",
            "key block": "-" * 5 + "BEGIN",
            "secret key": "sk" + "-" + "a1b2",
            "forge token": "gh" + "p_" + "a1b2",
            "forge pat": "github" + "_pat_" + "a1",
            "chat token": "xox" + "b-" + "a1",
            "cloud key": "AK" + "IA" + "A1" * 8,
            "maps key": "AI" + "za" + "a1" * 15,
            "signed token": "ey" + "J" + "a" * 8 + "." + "b" * 8,
            "long hex": "ab12" * 8,
            "encoded run": "Zq7" * 14,
        }
        for name, sample in samples.items():
            for field in ("title", "project", "lane", "about", "context", "pick_why", "note"):
                with self.subTest(name=name, field=field):
                    self.assertIn(GUARDED, self.refusal(**{field: f"Use {sample} here"}))
            with self.subTest(name=name, field="options"):
                self.assertIn(GUARDED, self.refusal(options=("Ship it now", f"Use {sample} here")))
        self.nothing_left()

    def test_plain_numbers_and_colons_are_not_mistaken_for_addresses(self) -> None:
        self.ask(context="Step 1.2.3 is done :: two of 10.5 left.", note="Ratio 3:4, version 1.2.3, see std::move.")
        self.assertEqual(len(self.home.sent), 1)

    def test_the_face_takes_no_long_dash_hash_or_clock_time(self) -> None:
        dash = "the card face holds a long dash"
        hashed = "12 or more hex characters"
        clock = "typed clock time"
        cases: dict[str, tuple[dict[str, object], str]] = {
            "em dash in the title": ({"title": "Ship the fix \u2014 today?"}, dash),
            "en dash in the about": ({"about": "Doors 1\u20134 of the shop."}, dash),
            "dash in the context": ({"context": "Ready \u2014 nothing waits."}, dash),
            "dash in the reason": ({"pick_why": "Small \u2014 and tested."}, dash),
            "dash in an option": ({"options": ("Ship it now", "Hold \u2014 for review")}, dash),
            "hash in the title": ({"title": "Ship build abcdef012345 today?"}, hashed),
            "hash in an option": ({"options": ("Ship it now", "Ship ABCDEF012345")}, hashed),
            "hash in the context": ({"context": "Built from 0123456789ab."}, hashed),
            "time in the title": ({"title": "Ship the fix at 10:30?"}, clock),
            "time in the about": ({"about": "The door opens at 9:05 PM."}, clock),
        }
        for name, (changes, problem) in cases.items():
            with self.subTest(name=name):
                self.assertIn(problem, self.refusal(**changes))
        self.nothing_left()

    def test_the_note_and_the_context_may_say_what_the_face_may_not(self) -> None:
        self.ask(
            note="Built from 0123456789ab \u2014 see run 7 at 10:30.",
            context="It ran at 10:30 today.",
            pick_why="It ran at 10:30 today.",
        )
        self.assertEqual(self.sent_card()["note"], "Built from 0123456789ab \u2014 see run 7 at 10:30.")

    def test_internal_names_are_refused_in_the_title_and_the_options(self) -> None:
        names = (
            "FC-11484",
            "rc4-runner",
            "W0",
            "qdd-lead",
            "fleet-1.json",
            "card_resolve",
            "~/fleet/hq",
            "/srv/door/run",
        )
        for name in names:
            with self.subTest(name=name):
                self.assertIn(INTERNAL, self.refusal(title=f"Ship {name} today?"))
                self.assertIn(INTERNAL, self.refusal(options=("Ship it now", f"Ask {name} first")))
        self.nothing_left()
        self.ask(about="Owned by qdd-lead, tracked as FC-11484.", context="See card_resolve.", note="Run W0 again.")
        self.assertEqual(len(self.home.sent), 1)

    def test_a_picture_in_the_note_fits_a_phone(self) -> None:
        wide = "```\n" + "#" * 61 + "\n```"
        self.assertIn("a picture in the note is wider than 60 columns", self.refusal(note=wide))
        self.nothing_left()
        self.ask(note="```\n" + "#" * 60 + "\n```\n\n" + "word " * 20)
        self.assertEqual(len(self.home.sent), 1)

    def test_a_card_larger_than_the_checker_takes_is_refused(self) -> None:
        self.assertIn("the card is larger than 65536 bytes", self.refusal(note="word " * 14000))
        self.nothing_left()
        self.ask(note="word " * 12000)
        self.assertEqual(len(self.home.sent), 1)


class CardDeliveryTest(CardCase):
    def test_a_card_asked_while_the_home_is_down_waits_and_is_sent_later(self) -> None:
        self.home.down = True
        result = self.ask()
        self.assertEqual((result.card_id, result.flushed), ("bot-a-7", False))
        self.assertEqual(([item["id"] for item in self.queued()], self.names(self.seat.outbox)), (["card-bot-a-7"], []))
        self.home.down = False
        self.assertEqual(self.flush().sent, ("card-bot-a-7",))
        self.assertEqual((self.sent_card(), self.queued()), (SAMPLE_CARD, []))

    def test_asking_the_same_card_again_saves_one_card(self) -> None:
        self.home.down = True
        first = self.ask()
        again = create_card(self.seat, self.journal, self.home, SAMPLE, NOW + 5)
        self.assertEqual((first.card_id, again.card_id, again.flushed), ("bot-a-7", "bot-a-7", False))
        self.assertEqual(len(self.names(self.seat.queue)), 1)
        self.assertEqual(self.queued()[0]["at_unix"], NOW)

    def test_one_card_id_cannot_name_two_different_unsent_cards(self) -> None:
        self.home.down = True
        self.ask()
        for name, changes in {
            "other option": {"options": ("Ship it now", "Never ship it")},
            "other pick": {"pick": "B"},
            "other client": {"client_id": "c2", "title": "Hold the door fix today?"},
            "other note": {"note": "One more thing."},
        }.items():
            with self.subTest(name=name):
                self.assertIn("card bot-a-7 already names a different unsent card", self.refusal(**changes))
        self.assertEqual([item["card"] for item in self.queued()], [SAMPLE_CARD])

    def test_a_card_the_home_refuses_fails_loudly_and_is_set_aside(self) -> None:
        self.home.refusing = {KIND_CARD}
        with self.assertRaisesRegex(CardError, r"the home store refused this card .*kept under refused/"):
            self.ask()
        self.assertEqual((self.home.sent, self.queued(), self.refused_ids()), ([], [], ["card-bot-a-7"]))
        self.home.refusing = set()
        again = self.flush()
        self.assertEqual((again.sent, again.pending, self.home.sent), ((), 0, []))

    def test_a_card_another_pass_refused_first_fails_loudly(self) -> None:
        self.home.refusing = {KIND_CARD}
        self.use_fault(PassAt("publish:dir-fsynced", self.flush))
        with self.assertRaisesRegex(
            CardError, r"the home store refused this card \(on an earlier delivery pass\).*kept under refused/"
        ):
            self.ask()
        self.assertEqual((self.home.sent, self.queued(), self.refused_ids()), ([], [], ["card-bot-a-7"]))

    def test_a_card_another_pass_delivered_first_is_reported_as_sent(self) -> None:
        self.use_fault(PassAt("publish:dir-fsynced", self.flush))
        result = self.ask()
        self.assertEqual((result.card_id, result.flushed), ("bot-a-7", True))
        self.assertEqual((self.sent_card(), self.queued(), self.refused()), (SAMPLE_CARD, [], []))

    def test_a_card_refused_after_it_was_queued_is_reported_by_the_flush(self) -> None:
        self.home.down = True
        self.ask()
        self.home.down = False
        self.home.refusing = {KIND_CARD}
        refused = self.flush()
        self.assertEqual((refused.refused, refused.pending), (("card-bot-a-7",), 0))
        self.assertEqual(refused.refusal("card-bot-a-7"), "the home store refused the item")
        self.assertEqual((self.queued(), self.refused_ids()), ([], ["card-bot-a-7"]))

    def test_a_card_the_home_sets_aside_for_now_waits_and_is_sent_later(self) -> None:
        self.home.deferring = {KIND_CARD}
        result = self.ask()
        self.assertEqual((result.flushed, self.home.sent, self.refused()), (False, [], []))
        self.assertEqual([item["id"] for item in self.queued()], ["card-bot-a-7"])
        self.home.deferring = set()
        self.assertEqual(self.flush().sent, ("card-bot-a-7",))

    def test_a_refused_card_never_blocks_the_card_behind_it(self) -> None:
        self.home.down = True
        self.ask()
        self.ask(number=8, client_id="c2")
        self.home.down = False
        self.home.refusing = {"card-bot-a-7"}
        mixed = self.flush()
        self.assertEqual((mixed.sent, mixed.refused, mixed.pending), (("card-bot-a-8",), ("card-bot-a-7",), 0))

    def test_a_crash_at_any_write_point_heals_when_the_card_is_asked_again(self) -> None:
        points = (
            "publish:created",
            "publish:written",
            "publish:file-fsynced",
            "publish:renamed",
            "publish:dir-fsynced",
            "home:send:before",
            "home:send:applied",
            "remove:before",
            "remove:unlinked",
        )
        for point in points:
            with self.subTest(point=point):
                self.fresh_seat()
                self.use_fault(CrashAt(point))
                with self.assertRaises(SimulatedCrash):
                    self.ask()
                self.use_fault()
                self.assertLessEqual(len(self.queued()), 1)
                self.assertEqual(self.ask().card_id, "bot-a-7")
                self.assertEqual({item["id"] for item in self.home.sent}, {"card-bot-a-7"})
                self.assertEqual([item["card"] for item in self.home.sent], [SAMPLE_CARD] * len(self.home.sent))
                self.assertEqual((self.queued(), self.refused(), self.names(self.seat.outbox)), ([], [], []))
                self.assertEqual(self.lines(), [])


class CardCommandTest(CardCase):
    def test_a_card_the_home_accepts_exits_zero_with_its_id(self) -> None:
        ran = self.qd("card", *COMMAND, "--lane", "Launch", "The fix passed 99 of 99 tests.")
        self.assertEqual((ran.code, ran.out), (0, {"card_id": "bot-a-7", "flushed": True}))
        self.assertEqual(
            self.sent_card(),
            {
                **SAMPLE_CARD,
                "lane": "Launch",
                "note": "The fix passed 99 of 99 tests.",
                "options": SAMPLE_CARD["options"][:2],
            },
        )

    def test_a_card_the_home_refuses_exits_two_and_prints_no_id(self) -> None:
        self.home.refusing = {KIND_CARD}
        ran = self.qd("card", *COMMAND)
        self.assertEqual((ran.code, ran.out), (2, {}))
        self.assertIn("the home store refused this card", ran.err)
        self.assertEqual(self.refused_ids(), ["card-bot-a-7"])

    def test_a_card_that_waits_exits_zero_and_says_it_was_not_sent(self) -> None:
        for name in ("down", "deferring"):
            with self.subTest(name=name):
                self.fresh_seat()
                self.home.down = name == "down"
                self.home.deferring = {KIND_CARD} if name == "deferring" else set()
                ran = self.qd("card", *COMMAND)
                self.assertEqual((ran.code, ran.out), (0, {"card_id": "bot-a-7", "flushed": False}))
                self.assertEqual([item["id"] for item in self.queued()], ["card-bot-a-7"])

    def test_a_card_that_breaks_a_rule_exits_two_and_saves_nothing(self) -> None:
        broken = [word.replace(TITLE, "Ship the door fix \u202etoday?") for word in COMMAND]
        ran = self.qd("card", *broken)
        self.assertEqual((ran.code, ran.out), (2, {}))
        self.assertIn(HIDDEN, ran.err)
        self.nothing_left()

    def test_a_card_without_a_home_that_takes_it_exits_two_and_queues_nothing(self) -> None:
        bridge = self.bridge_dir()
        for home in ((), ("--home-dir", str(bridge))):
            with self.subTest(home=home):
                ran = self.qd_without_the_fake_home("card", *home, *COMMAND)
                self.assertEqual((ran.code, ran.out), (2, {}))
                self.assertIn("qd card needs a home store that takes it", ran.err)
        self.assertEqual((self.queued(), self.names(self.seat.outbox), self.names(bridge / "from-seat")), ([], [], []))


if __name__ == "__main__":
    unittest.main()
