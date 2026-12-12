import ast
import contextlib
import io
import json
import sys
import tokenize
import unittest
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest import mock

import lane_paths

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PKG = lane_paths.PKG
sys.path[:0] = [str(PKG), str(ROOT), str(HERE)]

import cards
import test_commander_quiet as rule_tests

HOUR = 3600.0
ChatParse = Callable[[cards.CardService, cards.MailMessage, str], tuple[dict[str, Any], dict[str, Any]] | None]
Patch = Callable[[], contextlib.AbstractContextManager[object]]
RULE_CASES = (
    rule_tests.QuietRuleTests,
    rule_tests.QuietFunctionTests,
    rule_tests.QuietRevTests,
    rule_tests.QuietDueTests,
    rule_tests.QuietLiveTests,
)


def parsed(at: str) -> float:
    return datetime.fromisoformat(at).timestamp()


def waiting_since(events: list[dict[str, Any]], newest: bool) -> str | None:
    waiting: str | None = None
    for event in events:
        if event["from"] == "bot":
            waiting = None
        elif newest or waiting is None:
            waiting = event["at"]
    return waiting


def strict_boundary(events: list[dict[str, Any]], now: float) -> str | None:
    waiting = waiting_since(events, False)
    if waiting is None or now - parsed(waiting) <= HOUR:
        return None
    return waiting


def newest_in_place_of_oldest(events: list[dict[str, Any]], now: float) -> str | None:
    waiting = waiting_since(events, True)
    if waiting is None or now - parsed(waiting) < HOUR:
        return None
    return waiting


def seen_note(message: cards.MailMessage, bot: str) -> bool:
    if message.sender != bot:
        return False
    try:
        document = json.loads(message.body)
    except ValueError:
        return False
    return isinstance(document, dict) and document.get("qd") == "chat-seen/1" and document.get("bot") == bot


def notes_as_replies(original: ChatParse) -> ChatParse:
    def parse(
        self: cards.CardService, message: cards.MailMessage, bot: str
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        found = original(self, message, bot)
        if found is None and seen_note(message, bot):
            return {"id": message.id, "from": "bot", "text": "", "at": message.sent}, {}
        return found

    return parse


def strict_patch() -> contextlib.AbstractContextManager[object]:
    return mock.patch.object(cards, "quiet_since", strict_boundary)


def newest_patch() -> contextlib.AbstractContextManager[object]:
    return mock.patch.object(cards, "quiet_since", newest_in_place_of_oldest)


def note_patch() -> contextlib.AbstractContextManager[object]:
    return mock.patch.object(cards.CardService, "_chat_parse", notes_as_replies(cards.CardService._chat_parse))


def failed(patch: Patch) -> set[str]:
    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(case) for case in RULE_CASES)
    result = unittest.TestResult()
    with patch():
        suite.run(result)
    return {test.id().rpartition(".")[2] for test, _ in result.failures + result.errors}


class PlantedBugTests(unittest.TestCase):
    def test_the_rule_suite_is_clean_without_a_planted_bug(self) -> None:
        self.assertEqual(failed(contextlib.nullcontext), set())

    def test_3600_compared_with_greater_than_in_place_of_greater_or_equal_is_caught(self) -> None:
        names = failed(strict_patch)
        self.assertIn("test_3600_seconds_after_the_captain_message_is_quiet_since_that_message", names)
        self.assertIn("test_the_boundary_is_3600_seconds_and_the_answer_is_the_message_time", names)

    def test_the_newest_unanswered_message_in_place_of_the_oldest_is_caught(self) -> None:
        names = failed(newest_patch)
        self.assertIn("test_two_captain_messages_run_the_hour_from_the_oldest", names)
        self.assertIn("test_the_oldest_message_after_the_last_bot_message_is_the_start", names)

    def test_a_seen_note_counted_as_a_reply_is_caught(self) -> None:
        names = failed(note_patch)
        self.assertIn("test_a_seen_note_alone_does_not_end_the_wait", names)

    def test_all_three_planted_bugs_are_caught(self) -> None:
        caught = [bool(failed(patch)) for patch in (strict_patch, newest_patch, note_patch)]
        self.assertEqual((sum(caught), len(caught)), (3, 3))


class NoCommentsTests(unittest.TestCase):
    def test_this_file_has_no_comments_or_docstrings(self) -> None:
        source = (HERE / "test_commander_quiet_planted.py").read_text(encoding="utf-8")
        comments = [
            token for token in tokenize.generate_tokens(io.StringIO(source).readline) if token.type == tokenize.COMMENT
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
