import contextlib
import io
import json
import pathlib
import tempfile
import unittest

import agent_fuzzer
import real_target
import test_browser_surface as lane
import user_stories
import verification_contract as vc
from oracle import Session, find_card, ledger_for
from verification_contract import JSON

NEEDS_REAL = "build apps/quarterdeck/dist and set V3_SFLEET_CHECKOUT to run the real Stage 4A stack"
READY = not real_target.missing()
SEAT_RUNTIME = frozenset({"waiter_arm", "waiter_kill", "waiter_wake", "runtime_turn"})
PASSING: dict[str, tuple[int, ...]] = {"local": (4, 6, 8, 9), "hosted": (3, 4, 6, 7, 8, 9, 11)}
BLOCKED: dict[str, dict[int, frozenset[str]]] = {
    "local": {
        2: frozenset({"waiter_arm", "runtime_turn"}),
        3: frozenset({"media_probe"}),
        5: SEAT_RUNTIME | {"clock_advance"},
        7: frozenset({"clock_advance", "machine_link", "snapshot_push"}),
        10: frozenset({"waiter_arm", "waiter_wake", "runtime_turn"}),
        11: frozenset({"media_probe"}),
    },
    "hosted": {
        2: frozenset({"waiter_arm", "runtime_turn"}),
        5: SEAT_RUNTIME,
        10: frozenset({"waiter_arm", "waiter_wake", "runtime_turn"}),
    },
}
STORY_NINE_SCREEN_CHECKS = (
    "viewed_revision_shows_no_bars",
    "tap_two_gets_409_hold_superseded",
    "conflict_names_current_rev",
    "changed_bullets_show_2px_bars",
    "tap_one_disarmed",
    "choice_cleared",
    "draft_preserved_on_conflict",
)
REPLAYS = 3


def ready(engine: str) -> bool:
    return READY and lane.engine_ready(engine)


def unsupported_steps(receipt: dict[str, JSON]) -> frozenset[str]:
    evidence = pathlib.Path(vc.strings(receipt.get("evidence_paths"))[0])
    document: JSON = json.loads(evidence.read_text(encoding="utf-8"))
    steps = [vc.as_dict(step) for step in vc.as_list(vc.as_dict(document).get("steps"))]
    return frozenset(
        vc.as_str(vc.dig(step, "op", "op")) for step in steps if vc.dig(step, "reply", "code") == "unsupported"
    )


def passed_checks(receipt: dict[str, JSON]) -> set[str]:
    evidence = pathlib.Path(vc.strings(receipt.get("evidence_paths"))[0])
    document: JSON = json.loads(evidence.read_text(encoding="utf-8"))
    checks = [vc.as_dict(check) for check in vc.as_list(vc.as_dict(document).get("checks"))]
    return {vc.as_str(check.get("name")) for check in checks if check.get("ok") is True}


def recorded(mode: str) -> dict[str, dict[str, JSON]]:
    return {
        path.stem: vc.as_dict(json.loads(path.read_text(encoding="utf-8")))
        for path in sorted(agent_fuzzer.REGRESSIONS_DIR.glob("*.json"))
        if f"real:{mode}" in agent_fuzzer.found_on(path)
    }


class RealSpecTest(unittest.TestCase):
    def test_an_unknown_real_mode_or_browser_is_refused(self) -> None:
        for spec in ("real", "real:", "real:nowhere", "real:local:opera"):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                agent_fuzzer.target_from_spec(spec)


class RealLane(unittest.TestCase):
    mode = ""
    engine = ""
    skipped_steps: dict[int, frozenset[str]]
    held: dict[int, set[str]]
    receipts: dict[int, dict[str, JSON]]

    @classmethod
    def setUpClass(cls) -> None:
        cls.enterClassContext(contextlib.redirect_stderr(io.StringIO()))
        evidence = cls.enterClassContext(tempfile.TemporaryDirectory(prefix="v3-real-"))
        target = real_target.RealTarget(cls.mode, cls.engine)
        try:
            ran = user_stories.run_stories(target, cls.mode, pathlib.Path(evidence))
            cls.receipts = {vc.as_int(receipt.get("story_id")): receipt for receipt in ran}
            cls.skipped_steps = {story: unsupported_steps(receipt) for story, receipt in cls.receipts.items()}
            cls.held = {story: passed_checks(receipt) for story, receipt in cls.receipts.items()}
        finally:
            target.close()

    def outcome(self, story: int) -> tuple[JSON, JSON, JSON]:
        receipt = self.receipts[story]
        return receipt.get("status"), receipt.get("failed_checks"), receipt.get("invariant_findings")

    def test_the_stories_that_need_no_later_stage_pass_on_the_real_stack(self) -> None:
        for story in PASSING[self.mode]:
            with self.subTest(story=story):
                self.assertEqual(self.outcome(story), ("pass", [], []), self.receipts[story])

    def test_the_other_stories_are_blocked_on_exactly_the_steps_this_stage_lacks(self) -> None:
        for story, steps in BLOCKED[self.mode].items():
            with self.subTest(story=story):
                receipt = self.receipts[story]
                self.assertEqual((receipt.get("status"), receipt.get("invariant_findings")), ("blocked", []), receipt)
                self.assertEqual(self.skipped_steps[story], steps, receipt)

    def test_story_nine_shows_the_replacement_revision_on_the_real_screen(self) -> None:
        self.assertEqual(self.skipped_steps[9], frozenset())
        self.assertLessEqual(set(STORY_NINE_SCREEN_CHECKS), self.held[9], self.receipts[9])

    def test_story_one_fails_on_the_note_field_font_size_and_on_nothing_else(self) -> None:
        self.assertEqual(self.outcome(1), ("fail", ["phone_composer_17px"], []), self.receipts[1])
        self.assertEqual(self.skipped_steps[1], frozenset())

    @unittest.expectedFailure
    def test_story_one_passes_once_the_note_field_is_17px_on_a_phone(self) -> None:
        self.assertEqual(self.receipts[1].get("status"), "pass")


@unittest.skipUnless(ready("chromium"), NEEDS_REAL)
class LocalChromiumTest(RealLane):
    mode, engine = "local", "chromium"


@unittest.skipUnless(ready("webkit"), NEEDS_REAL)
class LocalWebKitTest(RealLane):
    mode, engine = "local", "webkit"


@unittest.skipUnless(ready("chromium"), NEEDS_REAL)
class HostedChromiumTest(RealLane):
    mode, engine = "hosted", "chromium"


@unittest.skipUnless(ready("webkit"), NEEDS_REAL)
class HostedWebKitTest(RealLane):
    mode, engine = "hosted", "webkit"


del RealLane


@unittest.skipUnless(ready("chromium"), NEEDS_REAL)
class SwallowedFleetEventTest(unittest.TestCase):
    def banner_after(self, same_sweep: bool) -> str:
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        target = real_target.RealTarget("hosted", "chromium")
        self.addCleanup(target.close)
        session = Session(target)
        card = find_card(session.observation, vc.FLEET_MAIN, "a43")
        card_id = "" if card is None else card.card_id
        session.run({"op": "ui", "action": "open_docket", "device": "phone", "card_id": card_id})
        session.run({"op": "machine_link", "machine_uid": "$uid:main", "state": "offline"})
        session.run({"op": "clock_advance", "seconds": 11, "same_sweep": same_sweep})
        self.assertEqual(ledger_for(session.observation, vc.FLEET_MAIN).get("ledgerState"), "offline")
        shown = session.run({"op": "ui", "action": "refresh", "device": "phone", "card_id": card_id})
        return vc.as_str(vc.dig(shown.body, "docket", "banner"))

    def test_the_screen_says_offline_when_a_sweep_separates_the_two_changes(self) -> None:
        self.assertIn(" is offline. ", self.banner_after(same_sweep=False))

    @unittest.expectedFailure
    def test_the_screen_says_offline_when_both_changes_fall_in_one_sweep(self) -> None:
        self.assertIn(" is offline. ", self.banner_after(same_sweep=True))


class RecordedFindings(unittest.TestCase):
    mode = ""
    reproduced: dict[str, bool]

    @classmethod
    def setUpClass(cls) -> None:
        cls.enterClassContext(contextlib.redirect_stderr(io.StringIO()))
        cls.reproduced = {}
        target = real_target.RealTarget(cls.mode, "chromium")
        try:
            for name, document in recorded(cls.mode).items():
                ops = [vc.as_dict(op) for op in vc.as_list(document.get("ops"))]
                seed, signature = vc.as_int(document.get("seed"), vc.SEED), document.get("signature")
                cls.reproduced[name] = any(
                    signature in {finding.signature for finding in agent_fuzzer.run_case(target, ops, seed).findings}
                    for _ in range(REPLAYS)
                )
        finally:
            target.close()

    def test_the_fuzzer_recorded_findings_on_this_stack(self) -> None:
        self.assertTrue(self.reproduced)

    def test_every_recorded_finding_still_reproduces_on_this_stack(self) -> None:
        self.assertEqual([name for name, seen in self.reproduced.items() if not seen], [])

    @unittest.expectedFailure
    def test_no_recorded_finding_reproduces_once_the_product_is_fixed(self) -> None:
        self.assertEqual([name for name, seen in self.reproduced.items() if seen], [])


@unittest.skipUnless(ready("chromium"), NEEDS_REAL)
class LocalRecordedFindingsTest(RecordedFindings):
    mode = "local"


@unittest.skipUnless(ready("chromium"), NEEDS_REAL)
class HostedRecordedFindingsTest(RecordedFindings):
    mode = "hosted"


del RecordedFindings


if __name__ == "__main__":
    unittest.main()
