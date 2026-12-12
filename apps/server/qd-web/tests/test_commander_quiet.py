import ast
import io
import json
import os
import sys
import tempfile
import time
import tokenize
import unittest
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import Any, TypeVar
from unittest import mock

import lane_paths

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PKG = lane_paths.PKG
sys.path[:0] = [str(PKG), str(ROOT), str(HERE)]

import cards
import live
import server
from r3_helpers import R3Env, R3Mail
from test_cards import FixtureChecker
from test_chat_server import ACCOUNT, BASE_TIME, FILES, STEWARD, Checker, Gate, answer, clean, request, stamp
from test_qd_web_budget import Clock, Stalwart, Wiring

SAMPLES = Path(os.environ.get("QD_SAMPLES") or ROOT.parent / "golive" / "chat-v2-samples")
HOUR = 3600.0
INVALID = "Captain runtime configuration is invalid"
SENT = datetime.fromisoformat("2026-11-30T14:00:00+00:00").timestamp()


class Wall:
    def __init__(self, now: float = BASE_TIME) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class MailGate:
    def __init__(self) -> None:
        self.changed = True
        self.ran = 0

    def run(self, refresh: Callable[[], dict[str, Any]]) -> dict[str, Any] | None:
        self.ran += 1
        return refresh() if self.changed else None

    def token(self) -> str:
        return "one"


class OnceState:
    def __init__(self) -> None:
        self.ran = 0

    def run(self, refresh: Callable[[], dict[str, Any]]) -> dict[str, Any] | None:
        self.ran += 1
        return refresh() if self.ran == 1 else None

    def token(self) -> str:
        return "t"


def mid(name: str) -> str:
    return f"{name}@qd.invalid"


class QuietEnv(R3Env):
    wall: Wall


EnvT = TypeVar("EnvT", bound=R3Env)


def build(case: unittest.TestCase, commanders: Iterable[str] = ("bot-b",), **options: object) -> QuietEnv:
    wall = Wall()
    env = QuietEnv(case, options={"commanders": commanders, "clock": wall, **options})
    env.wall = wall
    return env


def talk(env: EnvT, *script: tuple[str, str, int, *tuple[str, ...]], bot: str = "bot-b") -> EnvT:
    for kind, name, minute, *rest in script:
        if kind == "c":
            env.mail.captain_says(bot, f"text {name}", minute, identifier=mid(name))
        elif kind == "b":
            env.mail.bot_says(bot, f"text {name}", minute, identifier=mid(name))
        else:
            env.mail.note(bot, mid(rest[0]), minute, identifier=mid(name))
    env.refresh()
    return env


def quiet(env: R3Env, bot: str = "bot-b") -> dict[str, str] | None:
    found: dict[str, str] | None = env.row(bot).get("quiet")
    return found


def event(sender: str, at: str) -> dict[str, str]:
    return {"id": at, "from": sender, "text": "", "at": at}


def watch(env: QuietEnv, gate: MailGate) -> live.LiveUpdates:
    return live.LiveUpdates(env.service, gate, clock=env.wall, due=env.service.quiet_due)


class QuietRuleTests(unittest.TestCase):
    def test_a_thread_with_no_captain_message_is_never_quiet(self) -> None:
        env = talk(build(self), ("b", "b1", 0))
        env.wall.now = BASE_TIME + 10 * HOUR
        self.assertIsNone(quiet(env))
        empty = build(self)
        empty.refresh()
        empty.wall.now = BASE_TIME + 10 * HOUR
        self.assertIsNone(quiet(empty))

    def test_3599_seconds_after_the_captain_message_is_not_quiet(self) -> None:
        env = talk(build(self), ("c", "c1", 0))
        env.wall.now = BASE_TIME + 3599
        self.assertIsNone(quiet(env))

    def test_3600_seconds_after_the_captain_message_is_quiet_since_that_message(self) -> None:
        env = talk(build(self), ("c", "c1", 0))
        env.wall.now = BASE_TIME + 3600
        self.assertEqual(quiet(env), {"since": stamp(0)})
        env.wall.now = BASE_TIME + 2 * HOUR
        self.assertEqual(quiet(env), {"since": stamp(0)})

    def test_a_bot_chat_message_after_the_captain_message_ends_the_wait(self) -> None:
        env = talk(build(self), ("c", "c1", 0), ("b", "b1", 10))
        env.wall.now = BASE_TIME + 2 * HOUR
        self.assertIsNone(quiet(env))

    def test_a_bot_message_from_before_the_captain_message_does_not_end_the_wait(self) -> None:
        env = talk(build(self), ("b", "b1", 0), ("c", "c1", 5))
        env.wall.now = BASE_TIME + 300 + 3599
        self.assertIsNone(quiet(env))
        env.wall.now = BASE_TIME + 300 + 3600
        self.assertEqual(quiet(env), {"since": stamp(5)})

    def test_a_seen_note_alone_does_not_end_the_wait(self) -> None:
        env = talk(build(self), ("c", "c1", 0), ("n", "n1", 10, "c1"))
        env.wall.now = BASE_TIME + 3600
        self.assertEqual(quiet(env), {"since": stamp(0)})
        self.assertEqual(env.row("bot-b")["last"], mid("c1"))

    def test_two_captain_messages_run_the_hour_from_the_oldest(self) -> None:
        env = talk(build(self), ("c", "c1", 0), ("c", "c2", 40))
        env.wall.now = BASE_TIME + 3599
        self.assertIsNone(quiet(env))
        env.wall.now = BASE_TIME + 3600
        self.assertEqual(quiet(env), {"since": stamp(0)})

    def test_a_captain_message_after_a_bot_reply_starts_the_hour_again(self) -> None:
        env = talk(build(self), ("c", "c1", 0), ("b", "b1", 10), ("c", "c2", 20))
        env.wall.now = BASE_TIME + 1200 + 3599
        self.assertIsNone(quiet(env))
        env.wall.now = BASE_TIME + 1200 + 3600
        self.assertEqual(quiet(env), {"since": stamp(20)})

    def test_a_bot_that_is_not_a_commander_never_gets_the_field(self) -> None:
        env = build(self)
        talk(env, ("c", "c1", 0))
        talk(env, ("c", "c2", 0), bot="bot-c")
        env.wall.now = BASE_TIME + 2 * HOUR
        self.assertEqual(quiet(env), {"since": stamp(0)})
        self.assertNotIn("quiet", env.row("bot-c"))

    def test_an_empty_commanders_list_turns_the_rule_off(self) -> None:
        env = talk(build(self, commanders=()), ("c", "c1", 0))
        env.wall.now = BASE_TIME + 2 * HOUR
        self.assertNotIn("quiet", env.row("bot-b"))
        self.assertIsNone(env.service.quiet_due())

    def test_missing_commanders_turn_the_rule_off(self) -> None:
        wall = Wall()
        env = talk(R3Env(self, options={"clock": wall}), ("c", "c1", 0))
        wall.now = BASE_TIME + 2 * HOUR
        self.assertNotIn("quiet", env.row("bot-b"))
        self.assertIsNone(env.service.quiet_due())

    def test_an_id_that_is_not_in_the_chat_set_is_not_an_error_and_gets_no_row(self) -> None:
        env = talk(build(self, commanders=("bot-b", "bot-zz")), ("c", "c1", 0))
        env.wall.now = BASE_TIME + HOUR
        self.assertEqual(quiet(env), {"since": stamp(0)})
        self.assertNotIn("bot-zz", [row["bot"]["id"] for row in env.rows()])
        self.assertIsNone(env.service.quiet_due())

    def test_the_field_holds_only_since_and_the_row_keeps_its_other_keys(self) -> None:
        env = talk(build(self), ("c", "c1", 0))
        env.wall.now = BASE_TIME + HOUR
        row = env.row("bot-b")
        self.assertEqual(set(row), {"bot", "preview", "at", "last", "unread", "rev", "quiet"})
        self.assertEqual(set(row["quiet"]), {"since"})
        self.assertEqual(row["at"], stamp(0))

    def test_a_restart_recomputes_the_field_from_mail(self) -> None:
        env = talk(build(self), ("c", "c1", 0))
        env.wall.now = BASE_TIME + HOUR
        self.assertEqual(quiet(env), {"since": stamp(0)})
        env.rewire()
        self.assertIsNone(quiet(env))
        env.refresh()
        self.assertEqual(quiet(env), {"since": stamp(0)})

    def test_the_service_reads_only_the_injected_clock(self) -> None:
        env = talk(build(self), ("c", "c1", 0))
        env.wall.now = BASE_TIME + HOUR
        with mock.patch.object(time, "time", side_effect=AssertionError("the wall clock was read")):
            rows = env.service.chat_rows()
            due = env.service.quiet_due()
            thread = env.service.chat_thread("bot-b")
        self.assertEqual(next(row for row in rows if row["bot"]["id"] == "bot-b")["quiet"], {"since": stamp(0)})
        self.assertIsNone(due)
        self.assertEqual(thread["messages"][0]["id"], mid("c1"))


class QuietFunctionTests(unittest.TestCase):
    def test_no_events_or_no_captain_event_give_none(self) -> None:
        self.assertIsNone(cards.quiet_since([], BASE_TIME + 10 * HOUR))
        self.assertIsNone(cards.quiet_since([event("bot", stamp(0))], BASE_TIME + 10 * HOUR))

    def test_the_boundary_is_3600_seconds_and_the_answer_is_the_message_time(self) -> None:
        events = [event("account", stamp(0))]
        self.assertIsNone(cards.quiet_since(events, BASE_TIME + 3599))
        self.assertEqual(cards.quiet_since(events, BASE_TIME + 3600), stamp(0))

    def test_the_oldest_message_after_the_last_bot_message_is_the_start(self) -> None:
        events = [
            event("account", stamp(0)),
            event("bot", stamp(1)),
            event("account", stamp(2)),
            event("account", stamp(3)),
        ]
        self.assertEqual(cards.quiet_since(events, BASE_TIME + 2 * HOUR), stamp(2))

    def test_the_function_never_reads_the_clock(self) -> None:
        events = [event("account", stamp(0))]
        with mock.patch.object(time, "time", side_effect=AssertionError("the wall clock was read")):
            self.assertEqual(cards.quiet_since(events, BASE_TIME + HOUR), stamp(0))
            self.assertIsNone(cards.next_quiet_due([events], BASE_TIME + 2 * HOUR))

    def test_the_next_due_time_is_the_earliest_future_start_plus_an_hour(self) -> None:
        threads = [
            [event("account", stamp(10))],
            [event("account", stamp(5))],
            [event("account", stamp(1)), event("bot", stamp(2))],
            [],
        ]
        self.assertEqual(cards.next_quiet_due(threads, BASE_TIME), BASE_TIME + 300 + HOUR)
        self.assertEqual(cards.next_quiet_due(threads, BASE_TIME + 300 + HOUR), BASE_TIME + 600 + HOUR)
        self.assertIsNone(cards.next_quiet_due(threads, BASE_TIME + 600 + HOUR))
        self.assertIsNone(cards.next_quiet_due([], BASE_TIME))


class QuietDueTests(unittest.TestCase):
    def test_the_service_gives_the_earliest_due_time_of_the_waiting_commanders(self) -> None:
        env = build(self, commanders=("bot-b", "bot-c"))
        talk(env, ("c", "c1", 10), bot="bot-b")
        talk(env, ("c", "c2", 5), bot="bot-c")
        self.assertEqual(env.service.quiet_due(), BASE_TIME + 300 + HOUR)
        env.wall.now = BASE_TIME + 300 + HOUR
        self.assertEqual(env.service.quiet_due(), BASE_TIME + 600 + HOUR)
        env.wall.now = BASE_TIME + 600 + HOUR
        self.assertIsNone(env.service.quiet_due())

    def test_an_answered_thread_and_a_non_commander_have_no_due_time(self) -> None:
        env = build(self)
        talk(env, ("c", "c1", 0), ("b", "b1", 5))
        talk(env, ("c", "c2", 0), bot="bot-c")
        self.assertIsNone(env.service.quiet_due())

    def test_nothing_read_yet_gives_no_due_time(self) -> None:
        self.assertIsNone(build(self).service.quiet_due())


class QuietRevTests(unittest.TestCase):
    def rev(self, env: R3Env, bot: str = "bot-b") -> object:
        row = env.row(bot)
        self.assertEqual(env.thread(bot)["rev"], row["rev"])
        return row["rev"]

    def test_the_rev_changes_when_the_field_appears_with_no_new_mail(self) -> None:
        env = talk(build(self), ("c", "c1", 0))
        env.wall.now = BASE_TIME + 3599
        before = self.rev(env)
        env.wall.now = BASE_TIME + 3600
        after = self.rev(env)
        self.assertNotEqual(before, after)
        env.wall.now = BASE_TIME + 3601
        self.assertEqual(self.rev(env), after)

    def test_the_rev_changes_when_the_field_clears(self) -> None:
        env = talk(build(self), ("c", "c1", 0))
        env.wall.now = BASE_TIME + HOUR
        held = self.rev(env)
        env.mail.bot_says("bot-b", "here", 61, identifier=mid("b1"))
        env.refresh()
        self.assertIsNone(quiet(env))
        self.assertNotEqual(self.rev(env), held)

    def test_a_row_without_the_field_keeps_the_rev_it_had_before_the_rule(self) -> None:
        plain = talk(R3Env(self), ("c", "c1", 0))
        other = talk(build(self, commanders=("bot-c",)), ("c", "c1", 0))
        other.wall.now = BASE_TIME + 2 * HOUR
        self.assertEqual(self.rev(other), self.rev(plain))
        early = talk(build(self), ("c", "c1", 0))
        early.wall.now = BASE_TIME + 3599
        self.assertEqual(self.rev(early), self.rev(plain))


class QuietLiveTests(unittest.TestCase):
    def test_the_field_appears_with_no_new_mail_once_the_due_time_passes(self) -> None:
        env = talk(build(self), ("c", "c1", 0))
        gate = MailGate()
        updates = watch(env, gate)
        with mock.patch.object(env.service, "refresh", wraps=env.service.refresh) as refresh:
            env.wall.now = BASE_TIME + 600
            self.assertTrue(updates.check_once())
            reads = env.mail.reads
            gate.changed = False
            env.wall.now = BASE_TIME + 3599
            self.assertFalse(updates.check_once())
            self.assertEqual(updates.version, 1)
            env.wall.now = BASE_TIME + 3600
            self.assertTrue(updates.check_once())
            self.assertEqual(updates.version, 2)
            self.assertEqual(env.mail.reads, reads)
            self.assertEqual(refresh.call_count, 1)
            self.assertFalse(updates.check_once())
            self.assertEqual(updates.version, 2)
        self.assertIn(f'"quiet":{{"since":"{stamp(0)}"}}'.encode(), updates._encoded)
        stream = updates.events(after=1)
        self.assertEqual(next(stream), 'id: 2\nevent: refresh\ndata: {"cards":true,"chats":true,"mail":true}\n\n')

    def test_the_gate_still_runs_on_every_tick(self) -> None:
        env = talk(build(self), ("c", "c1", 0))
        gate = MailGate()
        updates = watch(env, gate)
        env.wall.now = BASE_TIME + 600
        updates.check_once()
        gate.changed = False
        env.wall.now = BASE_TIME + 3600
        updates.check_once()
        updates.check_once()
        self.assertEqual(gate.ran, 3)

    def test_a_reply_before_the_hour_leaves_the_timed_rebuild_with_nothing_to_publish(self) -> None:
        env = talk(build(self), ("c", "c1", 0))
        gate = MailGate()
        updates = watch(env, gate)
        env.wall.now = BASE_TIME + 600
        self.assertTrue(updates.check_once())
        env.mail.bot_says("bot-b", "here", 30, identifier=mid("b1"))
        env.wall.now = BASE_TIME + 1800
        self.assertTrue(updates.check_once())
        self.assertEqual(updates.version, 2)
        gate.changed = False
        env.wall.now = BASE_TIME + 2 * HOUR
        self.assertFalse(updates.check_once())
        self.assertEqual(updates.version, 2)
        self.assertNotIn(b"quiet", updates._encoded)

    def test_a_new_captain_message_moves_the_due_time_only_when_it_starts_a_new_wait(self) -> None:
        env = talk(build(self), ("c", "c1", 0))
        gate = MailGate()
        updates = watch(env, gate)
        env.wall.now = BASE_TIME + 600
        updates.check_once()
        env.mail.captain_says("bot-b", "again", 30, identifier=mid("c2"))
        env.wall.now = BASE_TIME + 1800
        updates.check_once()
        gate.changed = False
        env.wall.now = BASE_TIME + 3600
        self.assertTrue(updates.check_once())
        self.assertIn(f'"quiet":{{"since":"{stamp(0)}"}}'.encode(), updates._encoded)

    def test_two_commanders_publish_at_their_own_due_times(self) -> None:
        env = build(self, commanders=("bot-b", "bot-c"))
        talk(env, ("c", "c1", 0), bot="bot-b")
        talk(env, ("c", "c2", 10), bot="bot-c")
        gate = MailGate()
        updates = watch(env, gate)
        env.wall.now = BASE_TIME + 100
        updates.check_once()
        gate.changed = False
        env.wall.now = BASE_TIME + 3600
        self.assertTrue(updates.check_once())
        self.assertFalse(updates.check_once())
        env.wall.now = BASE_TIME + 600 + 3599
        self.assertFalse(updates.check_once())
        env.wall.now = BASE_TIME + 600 + 3600
        self.assertTrue(updates.check_once())
        self.assertEqual(updates.version, 3)
        self.assertFalse(updates.check_once())

    def test_without_a_due_source_a_skipped_tick_publishes_nothing(self) -> None:
        env = talk(build(self), ("c", "c1", 0))
        gate = MailGate()
        updates = live.LiveUpdates(env.service, gate, clock=env.wall)
        env.wall.now = BASE_TIME + 600
        updates.check_once()
        gate.changed = False
        env.wall.now = BASE_TIME + 2 * HOUR
        self.assertFalse(updates.check_once())
        self.assertEqual(updates.version, 1)


class TimedRebuildSpendTests(Wiring, unittest.TestCase):
    def setUp(self) -> None:
        self.build()
        sent = Stalwart.mail("s9", ACCOUNT, "bot-a")
        sent["subject"] = "CHAT: bot-a"
        sent["receivedAt"] = "2026-11-30T14:00:00Z"
        body = {"qd": "chat/1", "bot": "bot-a", "text": "Are you there?", "fresh": False}
        sent["bodyValues"] = {"1": {"value": json.dumps(body, separators=(",", ":"))}}
        self.stalwart.sent = [sent]
        self.wall = Clock()
        self.wall.now = SENT + 600
        self.service = cards.CardService(self.mailbox, FixtureChecker(), commanders=("bot-a",), clock=self.wall)
        self.updates = live.LiveUpdates(self.service, self.gate, clock=self.wall, due=self.service.quiet_due)
        self.stalwart.calls.clear()

    def tick(self, seconds: float) -> tuple[bool, int]:
        self.clock.now += seconds
        self.wall.now += seconds
        before = len(self.stalwart.calls)
        changed = self.updates.check_once()
        return changed, len(self.stalwart.calls) - before

    def test_the_rebuild_at_the_due_time_costs_the_one_state_read_and_nothing_else(self) -> None:
        changed, calls = self.tick(5.0)
        self.assertTrue(changed)
        self.assertGreater(calls, 1)
        self.assertNotIn("quiet", self.service.chat_rows()[0])
        self.assertEqual(self.tick(5.0), (False, 1))
        self.clock.now += 5.0
        self.wall.now = SENT + 3600
        spent = self.budget.spent
        before = len(self.stalwart.calls)
        self.assertTrue(self.updates.check_once())
        self.assertEqual(len(self.stalwart.calls) - before, 1)
        self.assertEqual(self.budget.spent - spent, 1)
        self.assertEqual(self.service.chat_rows()[0]["quiet"], {"since": "2026-11-30T09:00:00-05:00"})


class QuietConfigTests(unittest.TestCase):
    def config(self, **extra: object) -> Path:
        root = Path(tempfile.mkdtemp(prefix="qd-config-"))
        self.addCleanup(clean, root)
        document = {
            "format": 1,
            "bindPort": 8080,
            "jmapSessionUrl": "https://jmap.invalid/session",
            "keyPath": "/k",
            "keyReadbackPath": "/r",
            "registryPath": "/g",
            "authSocket": "/a",
        }
        document.update(extra)
        path = root / "runtime.json"
        path.write_text(json.dumps(document))
        return path

    def test_the_key_is_optional_and_empty_by_default(self) -> None:
        self.assertEqual(server.load_runtime_config(self.config()).commanders, ())

    def test_a_list_of_ids_is_read_as_a_tuple(self) -> None:
        good = ["bot-a", "a" + "b" * 31, "stronkbot-lead"]
        self.assertEqual(server.load_runtime_config(self.config(commanders=good)).commanders, tuple(good))
        self.assertEqual(server.load_runtime_config(self.config(commanders=[])).commanders, ())

    def test_every_bad_value_refuses_the_whole_config_with_the_fixed_words(self) -> None:
        bad = [
            "bot-a",
            None,
            5,
            {"bot-a": 1},
            True,
            [None],
            [5],
            [True],
            [""],
            ["Bot-A"],
            ["bot_a"],
            ["1bot"],
            ["a" * 33],
            ["bot-a\n"],
            ["bot a"],
            ["bot-a", None],
            [["bot-a"]],
            [{"id": "bot-a"}],
        ]
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(RuntimeError) as caught:
                    server.load_runtime_config(self.config(commanders=value))
                self.assertEqual(str(caught.exception), INVALID)

    def test_the_runtime_config_keeps_its_old_positional_shape(self) -> None:
        config = server.RuntimeConfig(
            8080, "https://jmap.invalid/session", "/k", "/r", "/g", "/a", "/site", None, (("bot-a", "x"),)
        )
        self.assertEqual(config.commanders, ())

    def test_the_service_refuses_a_bad_list(self) -> None:
        for value in (["Bot-A"], ["bot_a"], [""], [5], "bot-a", 5, None, {"bot-a": 1}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                R3Env(self, options={"commanders": value})

    def test_assemble_gives_the_service_the_commanders_the_clock_and_the_due_time(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="qd-assemble-"))
        self.addCleanup(clean, root)
        site = root / "site"
        site.mkdir()
        for name, data in FILES.items():
            (site / name).write_bytes(data)
        mail = R3Mail()
        mail.captain_says(STEWARD, "Are you there?", 0, identifier=mid("c1"))
        wall = Wall(BASE_TIME + 600)
        config = server.RuntimeConfig(
            8080, "https://jmap.invalid/session", "/k", "/r", "/g", "/a", str(site), None, (), (STEWARD,)
        )
        app, updates = server.assemble(
            config, mailbox=mail, checker=Checker(), gate=Gate(), state=OnceState(), clock=wall
        )

        def steward_row() -> dict[str, Any]:
            rows: list[dict[str, Any]]
            status, rows = answer(app.handle(request("GET", "/captain/api/chats")))
            self.assertEqual(status, 200)
            return next(row for row in rows if row["bot"]["id"] == STEWARD)

        self.assertTrue(updates.check_once())
        self.assertNotIn("quiet", steward_row())
        wall.now = BASE_TIME + 3600
        self.assertTrue(updates.check_once())
        self.assertEqual(mail.reads, 1)
        self.assertEqual(steward_row()["quiet"], {"since": stamp(0)})


class QuietSampleTests(unittest.TestCase):
    def setUp(self) -> None:
        if not SAMPLES.is_dir():
            self.skipTest("samples folder is not beside this folder")
        self.rows = json.loads((SAMPLES / "rows.json").read_text())

    def test_one_sample_row_carries_the_field_and_the_others_do_not(self) -> None:
        marked = [row for row in self.rows if "quiet" in row]
        self.assertEqual(len(marked), 1)
        self.assertEqual(set(marked[0]["quiet"]), {"since"})
        self.assertIsInstance(marked[0]["quiet"]["since"], str)

    def test_a_built_quiet_row_has_the_keys_of_the_sample_row(self) -> None:
        env = talk(build(self), ("c", "c1", 0))
        env.wall.now = BASE_TIME + HOUR
        sample = next(row for row in self.rows if "quiet" in row)
        self.assertEqual(set(env.row("bot-b")), set(sample))


class NoCommentsTests(unittest.TestCase):
    def test_this_file_and_the_helper_have_no_comments_or_docstrings(self) -> None:
        for name in ("test_commander_quiet.py", "r3_helpers.py"):
            with self.subTest(name=name):
                source = (HERE / name).read_text(encoding="utf-8")
                comments = [
                    token
                    for token in tokenize.generate_tokens(io.StringIO(source).readline)
                    if token.type == tokenize.COMMENT
                ]
                self.assertEqual(comments, [])
                tree = ast.parse(source)
                docs = [
                    node
                    for node in ast.walk(tree)
                    if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                    and ast.get_docstring(node) is not None
                ]
                self.assertEqual(docs, [])


if __name__ == "__main__":
    unittest.main()
