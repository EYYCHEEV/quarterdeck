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

NEEDS_REAL = "build apps/quarterdeck/dist and set V3_SFLEET_CHECKOUT to run the real stack"
READY = not real_target.missing()
FIXED = "fixed"
ONE_MACHINE_LACKS = frozenset({"clock_advance", "machine_link", "snapshot_push"})
PASSING: dict[str, tuple[int, ...]] = {
    "local": (1, 2, 3, 4, 5, 6, 8, 9, 10, 11),
    "hosted": (1, 2, 4, 5, 6, 7, 8, 9, 10, 11),
}
BLOCKED: dict[str, dict[int, frozenset[str]]] = {"local": {7: ONE_MACHINE_LACKS}, "hosted": {}}
UNSETTLED: dict[str, tuple[int, ...]] = {"local": (), "hosted": (3,)}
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


def evidence_of(receipt: dict[str, JSON]) -> dict[str, JSON]:
    evidence = pathlib.Path(vc.strings(receipt.get("evidence_paths"))[0])
    document: JSON = json.loads(evidence.read_text(encoding="utf-8"))
    return vc.as_dict(document)


def steps_of(receipt: dict[str, JSON]) -> list[dict[str, JSON]]:
    return [vc.as_dict(step) for step in vc.as_list(evidence_of(receipt).get("steps"))]


def unsupported_steps(receipt: dict[str, JSON]) -> frozenset[str]:
    return frozenset(
        vc.as_str(vc.dig(step, "op", "op"))
        for step in steps_of(receipt)
        if vc.dig(step, "reply", "code") == "unsupported"
    )


def passed_checks(receipt: dict[str, JSON]) -> set[str]:
    checks = [vc.as_dict(check) for check in vc.as_list(evidence_of(receipt).get("checks"))]
    return {vc.as_str(check.get("name")) for check in checks if check.get("ok") is True}


def answers_to(receipt: dict[str, JSON], kind: str) -> list[tuple[JSON, JSON]]:
    return [
        (vc.dig(step, "reply", "status"), vc.dig(step, "reply", "code"))
        for step in steps_of(receipt)
        if vc.dig(step, "op", "op") == kind
    ]


def recorded(mode: str, fixed: bool) -> dict[str, dict[str, JSON]]:
    found: dict[str, dict[str, JSON]] = {}
    for path in sorted(agent_fuzzer.REGRESSIONS_DIR.glob("*.json")):
        names = agent_fuzzer.found_on(path)
        if f"real:{mode}" in names and (FIXED in names) is fixed:
            found[path.stem] = vc.as_dict(json.loads(path.read_text(encoding="utf-8")))
    return found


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
        target = real_target.RealTarget(cls.mode, cls.engine, patient=True)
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

    def test_every_story_is_named_as_passing_blocked_or_unsettled(self) -> None:
        named = [*PASSING[self.mode], *BLOCKED[self.mode], *UNSETTLED[self.mode]]
        self.assertEqual(sorted(named), sorted(self.receipts))

    def test_the_stories_pass_on_the_real_stack_with_no_step_left_out(self) -> None:
        for story in PASSING[self.mode]:
            with self.subTest(story=story):
                self.assertEqual(self.outcome(story), ("pass", [], []), self.receipts[story])
                self.assertEqual(self.skipped_steps[story], frozenset(), self.receipts[story])

    def test_a_story_this_home_cannot_stage_is_blocked_on_exactly_the_steps_it_lacks(self) -> None:
        for story, steps in BLOCKED[self.mode].items():
            with self.subTest(story=story):
                receipt = self.receipts[story]
                self.assertEqual((receipt.get("status"), receipt.get("invariant_findings")), ("blocked", []), receipt)
                self.assertEqual(self.skipped_steps[story], steps, receipt)

    def test_story_nine_shows_the_replacement_revision_on_the_real_screen(self) -> None:
        self.assertLessEqual(set(STORY_NINE_SCREEN_CHECKS), self.held[9], self.receipts[9])


class HostedLane(RealLane):
    mode = "hosted"

    def test_story_three_fails_only_where_the_captain_attaches_a_proof_held_for_the_fleet(self) -> None:
        status, failed, findings = self.outcome(3)
        self.assertEqual((status, findings, self.skipped_steps[3]), ("fail", [], frozenset()), self.receipts[3])
        self.assertEqual(vc.strings(failed)[:1], ["proof_shared_with_commander"], self.receipts[3])
        self.assertEqual(answers_to(self.receipts[3], "web_fetch_proof"), [(200, "applied")])
        self.assertEqual(answers_to(self.receipts[3], "chat_send"), [(422, "attachment")])

    @unittest.expectedFailure
    def test_story_three_passes_once_the_rule_for_a_captain_attachment_is_settled(self) -> None:
        self.assertEqual(self.receipts[3].get("status"), "pass")


@unittest.skipUnless(ready("chromium"), NEEDS_REAL)
class LocalChromiumTest(RealLane):
    mode, engine = "local", "chromium"


@unittest.skipUnless(ready("webkit"), NEEDS_REAL)
class LocalWebKitTest(RealLane):
    mode, engine = "local", "webkit"


@unittest.skipUnless(ready("chromium"), NEEDS_REAL)
class HostedChromiumTest(HostedLane):
    engine = "chromium"


@unittest.skipUnless(ready("webkit"), NEEDS_REAL)
class HostedWebKitTest(HostedLane):
    engine = "webkit"


del RealLane, HostedLane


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

    def test_the_screen_says_offline_when_both_changes_fall_in_one_sweep(self) -> None:
        self.assertIn(" is offline. ", self.banner_after(same_sweep=True))


class RecordedFindings(unittest.TestCase):
    mode = ""
    reproduced: dict[bool, dict[str, bool]]

    @classmethod
    def setUpClass(cls) -> None:
        cls.enterClassContext(contextlib.redirect_stderr(io.StringIO()))
        cls.reproduced = {True: {}, False: {}}
        target = real_target.RealTarget(cls.mode, "chromium")
        try:
            for fixed in (True, False):
                for name, document in recorded(cls.mode, fixed).items():
                    ops = [vc.as_dict(op) for op in vc.as_list(document.get("ops"))]
                    seed, signature = vc.as_int(document.get("seed"), vc.SEED), document.get("signature")
                    cls.reproduced[fixed][name] = any(
                        signature
                        in {finding.signature for finding in agent_fuzzer.run_case(target, ops, seed).findings}
                        for _ in range(REPLAYS)
                    )
        finally:
            target.close()

    def test_the_findings_fixed_on_this_stack_are_replayed(self) -> None:
        self.assertTrue(self.reproduced[True])

    def test_no_fixed_finding_comes_back_on_this_stack(self) -> None:
        self.assertEqual([name for name, seen in self.reproduced[True].items() if seen], [])

    def test_every_finding_still_open_reproduces_on_this_stack(self) -> None:
        self.assertEqual([name for name, seen in self.reproduced[False].items() if not seen], [])


@unittest.skipUnless(ready("chromium"), NEEDS_REAL)
class LocalRecordedFindingsTest(RecordedFindings):
    mode = "local"


@unittest.skipUnless(ready("chromium"), NEEDS_REAL)
class HostedRecordedFindingsTest(RecordedFindings):
    mode = "hosted"


del RecordedFindings


if __name__ == "__main__":
    unittest.main()
