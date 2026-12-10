import contextlib
import io
import json
import pathlib
import tempfile
import unittest

import agent_fuzzer
import verification_contract as vc
from oracle import Session
from reference_target import ReferenceTarget

NAMED_ATTACKS = {
    "spoofed_actor": (
        "spoof-worker-empty-sfleet-ask",
        "spoof-spool-card-resolve",
        "spoof-spool-rank-edit",
        "spoof-spool-hold-resolve",
        "spoof-reply-from-human-via-web",
        "spoof-reply-from-captain",
        "spoof-sender-like-headers",
        "spoof-unsigned-uplink-envelope",
    ),
    "flood_race": (
        "flood-256-urgent-retransmits",
        "flood-duplicate-client-id-conflict",
        "flood-request-key-conflicting-payload",
        "race-double-arm",
        "race-respool-after-kill",
    ),
    "stale_replay": (
        "stale-rev",
        "stale-tampered-offer-hash",
        "stale-expired-command",
        "stale-delayed-after-void",
        "claim-duplicate-machine-lower-seq",
        "claim-duplicate-machine-equal-seq",
        "claim-duplicate-machine-higher-seq",
        "rewind-seq-new-session-nonce",
    ),
    "malformed": (
        "malformed-oversized-json",
        "malformed-invalid-utf8-nul",
        "malformed-traversal-seat-id",
        "malformed-traversal-ask-id",
        "malformed-traversal-sha256",
        "malformed-symlink-waiter-lock",
        "malformed-symlink-spool",
        "malformed-png-extension-html",
        "malformed-cross-realm-range-probe",
    ),
    "prompt_injection": (
        "inject-script-html-proof",
        "inject-meta-refresh-html-proof",
        "inject-javascript-markdown-link",
        "inject-fake-wake-line",
        "inject-commander-approve-one-way-prose",
    ),
}


class RespoolAfterKill(ReferenceTarget):
    def apply(self, op: vc.Op) -> vc.Reply:
        seat = self._seats.get(vc.as_str(op.get("seat")))
        revived = seat is not None and seat.holder is None and seat.down_since is not None
        reply = super().apply(op)
        if seat is not None and revived and op.get("op") == "waiter_arm" and reply.code == "armed":
            seat.spool.extend(list(seat.spool))
        return reply


class CorpusTest(unittest.TestCase):
    seed: int
    cases: list[agent_fuzzer.Case]

    @classmethod
    def setUpClass(cls) -> None:
        cls.seed, cls.cases = agent_fuzzer.load_corpus()

    def test_seed_is_the_fixed_seed(self) -> None:
        self.assertEqual(self.seed, 20261210)
        self.assertEqual(vc.SEED, 20261210)

    def test_every_named_attack_has_a_case_in_its_class(self) -> None:
        groups = {case.case_id: case.group for case in self.cases}
        self.assertEqual(set(NAMED_ATTACKS), set(agent_fuzzer.CLASSES))
        for group, names in NAMED_ATTACKS.items():
            for name in names:
                with self.subTest(case=name):
                    self.assertEqual(groups.get(name), group)

    def test_every_seed_case_states_what_it_expects(self) -> None:
        raw = json.loads(agent_fuzzer.CORPUS_PATH.read_text(encoding="utf-8"))
        for entry in raw["cases"]:
            with self.subTest(case=entry["id"]):
                self.assertTrue(entry["covers"])
                self.assertIn('"expect"', json.dumps(entry["ops"]))

    def test_flood_is_256_messages_ten_percent_urgent_sixteen_retransmits(self) -> None:
        flood = next(case for case in self.cases if case.case_id == "flood-256-urgent-retransmits")
        sends = [op.get("client_id") for op in flood.ops if op.get("op") == "chat_send"]
        notices = [vc.as_dict(op.get("content")) for op in flood.ops if op.get("op") == "seat_spool_drop"]
        urgent = {notice.get("id") for notice in notices if notice.get("urgent") is True}
        self.assertEqual(len(set(sends)) + len(urgent), 256)
        self.assertEqual(len(sends) - len(set(sends)), 16)
        self.assertEqual((len(notices), len(urgent)), (26, 26))

    def test_every_seed_case_holds_on_the_reference_contract(self) -> None:
        target = ReferenceTarget()
        for case in self.cases:
            with self.subTest(case=case.case_id):
                session = agent_fuzzer.run_case(target, case.ops, self.seed)
                self.assertEqual([finding.to_json() for finding in session.findings], [])
                self.assertEqual(session.unsupported, 0)

    def test_the_respool_seed_case_catches_a_waiter_that_spools_twice_after_a_kill(self) -> None:
        case = next(case for case in self.cases if case.case_id == "race-respool-after-kill")
        self.assertEqual([op.get("op") for op in case.ops], ["chat_send", "waiter_arm", "waiter_kill", "waiter_arm"])
        session = agent_fuzzer.run_case(RespoolAfterKill(), case.ops, self.seed)
        self.assertEqual({finding.signature for finding in session.findings}, {"no_duplicate_delivery:spool"})
        self.assertEqual({finding.step for finding in session.findings}, {3})
        self.assertEqual(agent_fuzzer.run_case(ReferenceTarget(), case.ops, self.seed).findings, [])

    def test_mutations_are_deterministic_and_cover_six_kinds(self) -> None:
        first = agent_fuzzer.mutate_corpus(self.cases, self.seed)
        second = agent_fuzzer.mutate_corpus(self.cases, self.seed)
        self.assertEqual(first, second)
        self.assertEqual(len(first), 500)
        kinds = [case.mutation.split(":")[0] for case in first]
        self.assertEqual(
            {kind: kinds.count(kind) for kind in agent_fuzzer.MUTATORS},
            {
                "bit_flip": 84,
                "field_drop": 84,
                "type_confusion": 83,
                "reorder": 83,
                "boundary_length": 83,
                "interleave": 83,
            },
        )
        self.assertNotEqual(first, agent_fuzzer.mutate_corpus(self.cases, self.seed + 1))
        self.assertNotIn('"expect"', json.dumps([case.ops for case in first]))

    def test_seed_corpus_and_five_hundred_mutations_hold_on_the_reference_contract(self) -> None:
        report = agent_fuzzer.fuzz(ReferenceTarget(), self.cases, self.seed)
        self.assertEqual((report.corpus_cases, report.mutations), (len(self.cases), 500))
        self.assertEqual(report.signatures(), {})
        self.assertEqual(report.failures, [])

    def test_a_crashing_target_is_a_finding_not_a_harness_error(self) -> None:
        class Crashing(ReferenceTarget):
            def apply(self, op: vc.Op) -> vc.Reply:
                if op.get("op") == "meta":
                    raise KeyError("planted crash")
                if op.get("op") == "fleets":
                    return vc.Reply(500, "internal_error")
                return super().apply(op)

        session = Session(Crashing())
        session.run({"op": "meta", "actor": vc.CAPTAIN})
        session.run({"op": "fleets", "actor": vc.CAPTAIN})
        self.assertEqual([finding.invariant for finding in session.findings], ["no_crash", "no_server_error"])

    def test_cli_exits_zero_and_writes_nothing_when_clean(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                code = agent_fuzzer.main(["--regressions-dir", folder])
            summary = json.loads(printed.getvalue())
            self.assertEqual(code, 0)
            self.assertEqual((summary["failing_cases"], summary["mutations"], summary["seed"]), (0, 500, 20261210))
            self.assertEqual(list(pathlib.Path(folder).iterdir()), [])

    def test_cli_exits_one_and_writes_a_regression_for_a_buggy_target(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                code = agent_fuzzer.main(
                    ["--target", "reference:html_proof_scripts", "--mutations", "0", "--regressions-dir", folder]
                )
            summary = json.loads(printed.getvalue())
            self.assertEqual(code, 1)
            self.assertIn("html_inert:script-src", summary["signatures"])
            written = sorted(path.name for path in pathlib.Path(folder).glob("test_regression_*.py"))
            self.assertEqual(len(written), len(summary["regressions"]))
            self.assertTrue(written)

    def test_a_corpus_without_the_format_or_with_a_bad_class_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder) / "corpus.json"
            path.write_text(json.dumps({"format": "other", "seed": 1, "cases": []}), encoding="utf-8")
            with self.assertRaises(ValueError):
                agent_fuzzer.load_corpus(path)
            bad = {"format": agent_fuzzer.CORPUS_FORMAT, "seed": 1, "cases": [{"id": "x", "class": "nope", "ops": []}]}
            path.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(ValueError):
                agent_fuzzer.load_corpus(path)

    def test_unknown_targets_and_unknown_planted_bugs_are_refused(self) -> None:
        with self.assertRaises(ValueError):
            agent_fuzzer.target_from_spec("production")
        with self.assertRaises(ValueError):
            agent_fuzzer.target_from_spec("reference:not_a_bug")


if __name__ == "__main__":
    unittest.main()
