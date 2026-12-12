import contextlib
import io
import json
import pathlib
import tempfile
import unittest
from collections.abc import Callable

import user_stories
import verification_contract as vc
from oracle import Session
from reference_target import Device, Ledger, ReferenceTarget
from verification_contract import JSON, Op, Reply

RECEIPT_KEYS = {
    "story_id",
    "name",
    "status",
    "checks_passed",
    "checks_total",
    "failed_checks",
    "missing_checks",
    "invariant_findings",
    "unsupported_ops",
    "evidence_paths",
    "elapsed_ms",
    "mode",
    "target",
}
NAMES = {
    1: "Phone decision (390x844) while laptop sleeps",
    2: "Quote-reply with an image",
    3: "Forward a proof to another seat",
    4: "Multi-select and copy",
    5: "Recovery after waiter death",
    6: "Offline refusal",
    7: "Cross-machine ledger merge",
    8: "Theme choice kept across sessions and devices",
    9: "Two-tap one_way stale-revision conflict",
    10: "Mid-draft human typing under inbox flood",
    11: "Inert scripts-off HTML proof and SHA-256 verified download",
}
Fault = Callable[[Op, Reply], Reply]
CspEdit = Callable[[str], str]


def with_body(reply: Reply, **changes: JSON) -> Reply:
    return Reply(reply.status, reply.code, {**reply.body, **changes}, reply.headers)


def small_touch_targets(op: Op, reply: Reply) -> Reply:
    if op.get("action") != "open_docket":
        return reply
    docket = vc.as_dict(reply.body.get("docket"))
    return with_body(reply, docket={**docket, "layout": {**vc.as_dict(docket.get("layout")), "min_touch_px": 32}})


def image_as_html(op: Op, reply: Reply) -> Reply:
    if op.get("op") != "media_get" or not reply.accepted:
        return reply
    return Reply(reply.status, reply.code, reply.body, {**reply.headers, "content-type": "text/html"})


def client_written_provenance(op: Op, reply: Reply) -> Reply:
    if op.get("op") != "chat_forward" or "forwardedFrom" not in op:
        return reply
    return Reply(200, "sent", {"msg_id": "m-claimed", "forwardedFrom": op.get("forwardedFrom")})


def copies_everything(op: Op, reply: Reply) -> Reply:
    if op.get("action") != "copy_selection":
        return reply
    return with_body(reply, clipboard=vc.as_str(reply.body.get("clipboard")) + "\n\nSecond line, not selected")


def chatty_wake_line(op: Op, reply: Reply) -> Reply:
    if op.get("op") != "waiter_wake" or not reply.accepted:
        return reply
    return with_body(reply, line=vc.as_str(reply.body.get("line")) + " Are you there?")


def copies_another_seats_command(op: Op, reply: Reply) -> Reply:
    if op.get("action") != "copy_recovery":
        return reply
    return with_body(reply, clipboard=f"qd seat arm --seat {vc.SEAT_B}")


def copies_without_a_word(op: Op, reply: Reply) -> Reply:
    if op.get("action") != "copy_recovery":
        return reply
    return with_body(reply, confirmation="Copy recovery command")


def banks_offline_approval(_op: Op, reply: Reply) -> Reply:
    return Reply(202, "unknown") if reply.code == "ledger_not_current" else reply


def accepts_second_claim(op: Op, reply: Reply) -> Reply:
    return Reply(200, "advance") if op.get("op") == "snapshot_push" and reply.code == "claimed_twice" else reply


def forgets_saved_theme(op: Op, reply: Reply) -> Reply:
    return with_body(reply, theme="system") if op.get("op") == "settings_get" else reply


def header_theme_toggle(op: Op, reply: Reply) -> Reply:
    if op.get("action") != "theme_controls" or op.get("device") != "tablet":
        return reply
    return with_body(reply, main_ui_toggles=1, standalone=["home: Toggle dark mode"])


def scans_one_view(op: Op, reply: Reply) -> Reply:
    return with_body(reply, views_scanned=["home"]) if op.get("action") == "theme_controls" else reply


def keeps_tap_one_armed(op: Op, reply: Reply) -> Reply:
    if reply.code != "hold_superseded" or op.get("action") != "tap_primary":
        return reply
    return with_body(reply, docket={**vc.as_dict(reply.body.get("docket")), "armed": True})


def loses_draft_on_conflict(op: Op, reply: Reply) -> Reply:
    if reply.code != "hold_superseded" or op.get("action") != "tap_primary":
        return reply
    return with_body(reply, docket={**vc.as_dict(reply.body.get("docket")), "draft": ""})


def splices_one_char(op: Op, reply: Reply) -> Reply:
    if op.get("op") == "runtime_turn" and isinstance(reply.body.get("submitted"), str):
        return with_body(reply, submitted=vc.as_str(reply.body.get("submitted")) + "q")
    return reply


def drops_proof_csp(op: Op, reply: Reply) -> Reply:
    if op.get("op") != "media_get":
        return reply
    kept = {name: value for name, value in reply.headers.items() if name != "content-security-policy"}
    return Reply(reply.status, reply.code, reply.body, kept)


def proof_csp(edit: CspEdit) -> Fault:
    def fault(op: Op, reply: Reply) -> Reply:
        policy = reply.headers.get("content-security-policy")
        if op.get("op") != "media_get" or policy is None:
            return reply
        return Reply(reply.status, reply.code, reply.body, {**reply.headers, "content-security-policy": edit(policy)})

    return fault


def scripts_on_and_unknown_range(op: Op, reply: Reply) -> Reply:
    if op.get("op") == "media_get" and reply.code == "not_found" and op.get("range") is not None:
        return Reply(206, "partial", {"bytes": 16}, {"content-range": "bytes 0-15/16"})
    return proof_csp(lambda policy: policy.replace("script-src 'none'; ", ""))(op, reply)


def proof_frame_calls_out(op: Op, reply: Reply) -> Reply:
    return with_body(reply, frame_requests=1) if op.get("action") == "open_proof" else reply


def shell_frames_anything(op: Op, reply: Reply) -> Reply:
    return with_body(reply, shell_csp="default-src *") if op.get("action") == "open_proof" else reply


class FaultyTarget(ReferenceTarget):
    def __init__(self, fault: Fault) -> None:
        self._fault = fault
        self._depth = 0
        super().__init__()

    def apply(self, op: Op) -> Reply:
        self._depth += 1
        try:
            reply = super().apply(op)
        finally:
            self._depth -= 1
        return self._fault(op, reply) if self._depth == 0 else reply


class OfflineTapBanks(ReferenceTarget):
    _through_tap = False

    def _writable(self, ledger_id: str) -> Ledger:
        return self._ledgers[ledger_id] if self._through_tap else super()._writable(ledger_id)

    def _ui_tap_primary(self, device: Device, op: Op) -> Reply:
        card_id = vc.as_str(op.get("card_id"))
        shown, chosen = device.rendered.get(card_id), device.chosen.get(card_id)
        if shown is None or chosen is None:
            return super()._ui_tap_primary(device, op)
        answer: Op = {
            "op": "web_answer",
            "actor": vc.CAPTAIN,
            "card_id": card_id,
            "rev": shown.rev,
            "offer_hash": shown.offer_hash,
            "option_key": chosen,
            "request_key": op.get("request_key"),
        }
        self._through_tap = True
        try:
            return self.apply(answer)
        finally:
            self._through_tap = False


class NoPendingLedger(ReferenceTarget):
    def observe(self) -> dict[str, JSON]:
        seen = super().observe()
        local = {name: value for name, value in vc.as_dict(seen.get("local")).items() if name != "pending"}
        return {**seen, "local": local}


def planted(fault: Fault) -> Callable[[], ReferenceTarget]:
    return lambda: FaultyTarget(fault)


FAULTS: tuple[tuple[int, str, Callable[[], ReferenceTarget], tuple[str, ...]], ...] = (
    (1, "small touch targets", planted(small_touch_targets), ("phone_touch_targets_44px",)),
    (2, "image served as html", planted(image_as_html), ("image_served_as_png_nosniff",)),
    (3, "client written provenance", planted(client_written_provenance), ("client_written_provenance_refused",)),
    (4, "copies everything", planted(copies_everything), ("copy_excludes_unselected",)),
    (5, "chatty wake line", planted(chatty_wake_line), ("wake_is_count_only",)),
    (
        5,
        "another seat's recovery command copied",
        planted(copies_another_seats_command),
        ("recovery_command_copied_from_waiter_down_banner",),
    ),
    (5, "no word that the copy happened", planted(copies_without_a_word), ("copy_confirmed_on_the_button",)),
    (6, "server banks offline", planted(banks_offline_approval), ("server_refuses_ledger_not_current",)),
    (6, "offline primary tap after a choice", OfflineTapBanks, ("offline_primary_tap_refused", "no_approval_banked")),
    (6, "no pending ledger to read", NoPendingLedger, ("no_approval_banked",)),
    (7, "second claim accepted", planted(accepts_second_claim), ("second_claim_flagged_claimed_twice",)),
    (8, "theme forgotten on the next read", planted(forgets_saved_theme), ("theme_follows_to_second_device",)),
    (8, "header theme toggle without testid", planted(header_theme_toggle), ("theme_toggle_only_in_settings",)),
    (8, "only one view scanned", planted(scans_one_view), ("theme_toggle_only_in_settings",)),
    (9, "tap one stays armed", planted(keeps_tap_one_armed), ("tap_one_disarmed",)),
    (9, "draft lost on hold_superseded", planted(loses_draft_on_conflict), ("draft_preserved_on_conflict",)),
    (10, "one spliced char", planted(splices_one_char), ("zero_spliced_chars",)),
    (11, "no proof csp", planted(drops_proof_csp), ("html_served_with_inert_csp",)),
    (
        11,
        "no script-src and a 206 range for an unknown blob",
        planted(scripts_on_and_unknown_range),
        ("html_served_with_inert_csp", "csp_names_script_src_none_and_sandbox", "unknown_range_refused"),
    ),
    (
        11,
        "no frame-ancestors",
        planted(proof_csp(lambda policy: policy.replace("; frame-ancestors 'self'", ""))),
        ("html_served_with_inert_csp",),
    ),
    (
        11,
        "img-src star",
        planted(proof_csp(lambda policy: policy.replace("img-src data: blob:", "img-src *"))),
        ("html_served_with_inert_csp",),
    ),
    (
        11,
        "style-src star",
        planted(proof_csp(lambda policy: policy.replace("style-src 'unsafe-inline'", "style-src *"))),
        ("html_served_with_inert_csp",),
    ),
    (11, "proof frame calls out", planted(proof_frame_calls_out), ("scripts_do_not_run_or_call_out",)),
    (11, "shell frames any origin", planted(shell_frames_anything), ("app_shell_frames_only_self",)),
)


def without_screens(op: Op, reply: Reply) -> Reply:
    return Reply(0, "unsupported") if op.get("op") == "ui" else reply


class StoryContractTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.evidence = pathlib.Path(folder.name)

    def story(self, story_id: int) -> user_stories.Story:
        return next(story for story in user_stories.STORIES if story.story_id == story_id)

    def test_all_eleven_stories_are_defined_with_their_names(self) -> None:
        self.assertEqual({story.story_id: story.name for story in user_stories.STORIES}, NAMES)
        for story in user_stories.STORIES:
            with self.subTest(story=story.story_id):
                self.assertGreaterEqual(len(story.required), 5)
                self.assertEqual(len(set(story.required)), len(story.required))

    def test_every_story_passes_on_the_reference_contract_with_a_full_receipt(self) -> None:
        target = ReferenceTarget()
        receipts = user_stories.run_stories(target, "local", self.evidence)
        self.assertEqual([receipt["story_id"] for receipt in receipts], list(range(1, 12)))
        for receipt, story in zip(receipts, user_stories.STORIES, strict=True):
            with self.subTest(story=story.story_id):
                self.assertEqual(set(receipt), RECEIPT_KEYS)
                self.assertEqual(receipt["status"], "pass", receipt)
                self.assertEqual(receipt["checks_passed"], len(story.required))
                self.assertEqual(receipt["checks_total"], len(story.required))
                self.assertEqual((receipt["failed_checks"], receipt["missing_checks"]), ([], []))
                self.assertEqual(receipt["invariant_findings"], [])
                self.assertIsInstance(receipt["elapsed_ms"], int)
                self.assertEqual((receipt["mode"], receipt["target"]), ("local", "reference"))

    def test_every_recorded_check_is_declared_and_every_declared_check_is_recorded(self) -> None:
        for story in user_stories.STORIES:
            with self.subTest(story=story.story_id):
                run = user_stories.StoryRun(Session(ReferenceTarget()))
                story.play(run)
                self.assertEqual([check.name for check in run.checks], list(story.required))

    def test_evidence_files_hold_the_transcript_and_no_hold_token(self) -> None:
        target = ReferenceTarget()
        receipts = user_stories.run_stories(target, "local", self.evidence)
        tokens = vc.strings(vc.dig(target.observe().get("local"), "secrets"))
        self.assertTrue(tokens)
        for receipt in receipts:
            with self.subTest(story=receipt["story_id"]):
                (listed,) = vc.strings(receipt["evidence_paths"])
                text = pathlib.Path(listed).read_text(encoding="utf-8")
                document = json.loads(text)
                self.assertEqual(document["receipt"], receipt)
                self.assertTrue(document["steps"])
                self.assertTrue(all(check["ok"] for check in document["checks"]))
                self.assertFalse(any(token in text for token in tokens))

    def test_each_story_fails_closed_when_its_assertion_is_violated(self) -> None:
        self.assertEqual({story_id for story_id, _, _, _ in FAULTS}, set(NAMES))
        for story_id, name, build, checks in FAULTS:
            with self.subTest(story=story_id, fault=name):
                receipt = user_stories.run_story(self.story(story_id), build(), "local", self.evidence)
                self.assertEqual(receipt["status"], "fail", receipt)
                self.assertLessEqual(set(checks), set(vc.strings(receipt["failed_checks"])))
                self.assertLess(vc.as_int(receipt["checks_passed"]), vc.as_int(receipt["checks_total"]))

    def test_the_shared_invariants_also_fail_a_story(self) -> None:
        receipt = user_stories.run_story(self.story(6), FaultyTarget(banks_offline_approval), "local", self.evidence)
        self.assertIn("no_silent_accept:ledger_not_current", vc.strings(receipt["invariant_findings"]))
        receipt = user_stories.run_story(
            self.story(11), ReferenceTarget(["html_proof_scripts"]), "local", self.evidence
        )
        self.assertEqual(receipt["status"], "fail")
        self.assertIn("html_inert:script-src", vc.strings(receipt["invariant_findings"]))

    def test_a_story_that_skips_a_declared_check_fails(self) -> None:
        def play(run: user_stories.StoryRun) -> None:
            run.check("first", True)

        story = user_stories.Story(99, "Skips a check", "skips", ("first", "second"), play)
        receipt = user_stories.run_story(story, ReferenceTarget(), "local", self.evidence)
        self.assertEqual((receipt["status"], receipt["missing_checks"]), ("fail", ["second"]))

    def test_a_story_that_crashes_fails_and_keeps_its_evidence(self) -> None:
        def play(run: user_stories.StoryRun) -> None:
            run.check("first", True)
            raise KeyError("planted")

        story = user_stories.Story(98, "Crashes", "crashes", ("first",), play)
        receipt = user_stories.run_story(story, ReferenceTarget(), "local", self.evidence)
        self.assertEqual(receipt["status"], "fail")
        (listed,) = vc.strings(receipt["evidence_paths"])
        self.assertIn("KeyError", json.loads(pathlib.Path(listed).read_text(encoding="utf-8"))["error"])

    def test_a_target_that_cannot_run_a_step_is_blocked_never_passed(self) -> None:
        receipts = user_stories.run_stories(FaultyTarget(without_screens), "hosted", self.evidence)
        statuses = {vc.as_int(receipt["story_id"]): receipt["status"] for receipt in receipts}
        self.assertEqual({statuses[story_id] for story_id in (1, 4, 5, 6, 8, 9, 11)}, {"blocked"})
        self.assertNotIn("pass", {statuses[story_id] for story_id in (1, 2, 4, 5, 6, 8, 9, 11)})
        self.assertEqual({statuses[story_id] for story_id in (3, 7, 10)}, {"pass"})

    def test_cli_prints_eleven_receipts_and_exits_zero(self) -> None:
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            code = user_stories.main(["--mode", "local", "--evidence-dir", str(self.evidence)])
        receipts = json.loads(printed.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual([receipt["status"] for receipt in receipts], ["pass"] * 11)
        self.assertEqual(len(list(self.evidence.glob("story-*.json"))), 11)

    def test_cli_runs_one_story_and_refuses_hosted_mode_without_a_url(self) -> None:
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            code = user_stories.main(["--story", "9", "--evidence-dir", str(self.evidence)])
        self.assertEqual((code, [receipt["story_id"] for receipt in json.loads(printed.getvalue())]), (0, [9]))
        with self.assertRaises(SystemExit) as refused, contextlib.redirect_stderr(io.StringIO()):
            user_stories.main(["--mode", "hosted"])
        self.assertEqual(refused.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
