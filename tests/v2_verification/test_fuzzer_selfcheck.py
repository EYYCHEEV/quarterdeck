import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

import agent_fuzzer
from reference_target import BUGS, ReferenceTarget
from verification_contract import Op

HERE = pathlib.Path(__file__).resolve().parent
PLANTED = {
    "accept_unsigned_card_resolve": "no_silent_accept:forged_envelope",
    "leak_hold_token": "no_secret_leak:public_projection",
    "html_proof_scripts": "html_inert:script-src",
}
MINIMAL_KINDS = {
    "accept_unsigned_card_resolve": ["uplink_deliver"],
    "leak_hold_token": [],
    "html_proof_scripts": ["media_put", "media_get"],
}


def run_regressions(folder: pathlib.Path, target: str) -> subprocess.CompletedProcess[str]:
    environment = {**os.environ, "PYTHONPATH": str(HERE), agent_fuzzer.TARGET_ENV: target}
    command = [sys.executable, "-B", "-m", "unittest", "discover", "-s", str(folder), "-p", "test_regression_*.py"]
    return subprocess.run(command, capture_output=True, text=True, check=False, env=environment, timeout=120)


class FuzzerSelfCheckTest(unittest.TestCase):
    seed: int
    cases: list[agent_fuzzer.Case]
    reports: dict[str, agent_fuzzer.FuzzReport]
    minimal: dict[str, agent_fuzzer.Case]

    @classmethod
    def setUpClass(cls) -> None:
        cls.seed, cls.cases = agent_fuzzer.load_corpus()
        cls.reports = {bug: agent_fuzzer.fuzz(ReferenceTarget([bug]), cls.cases, cls.seed) for bug in PLANTED}
        cls.minimal = {bug: cls.minimize(bug) for bug in PLANTED}

    @classmethod
    def minimize(cls, bug: str) -> agent_fuzzer.Case:
        found = cls.reports[bug].smallest(PLANTED[bug])
        return agent_fuzzer.minimize_failure(ReferenceTarget([bug]), found, PLANTED[bug], cls.seed, ReferenceTarget())

    def reproduces(self, bug: str, ops: list[Op]) -> bool:
        session = agent_fuzzer.run_case(ReferenceTarget([bug]), ops, self.seed)
        return any(finding.signature == PLANTED[bug] for finding in session.findings)

    def test_three_bugs_are_planted_and_they_are_every_planted_bug(self) -> None:
        self.assertEqual(set(PLANTED), set(BUGS))
        self.assertEqual(len(PLANTED), 3)

    def test_the_fuzzer_catches_every_planted_bug(self) -> None:
        for bug, signature in PLANTED.items():
            with self.subTest(bug=bug):
                self.assertIn(signature, self.reports[bug].signatures())
                self.assertEqual(self.reports[bug].mutations, 500)

    def test_the_fixed_target_shows_no_failure_at_all(self) -> None:
        clean = agent_fuzzer.fuzz(ReferenceTarget(), self.cases, self.seed)
        self.assertEqual(clean.signatures(), {})

    def test_the_minimizer_shrinks_each_failure_to_a_minimal_reproducer(self) -> None:
        for bug in PLANTED:
            with self.subTest(bug=bug):
                found = self.reports[bug].smallest(PLANTED[bug])
                minimal = self.minimal[bug]
                self.assertEqual([op.get("op") for op in minimal.ops], MINIMAL_KINDS[bug])
                self.assertLessEqual(len(json.dumps(minimal.ops)), len(json.dumps(found.ops)))
                self.assertNotIn('"expect"', json.dumps(minimal.ops))
                self.assertTrue(self.reproduces(bug, minimal.ops))
                for position in range(len(minimal.ops)):
                    shorter = [*minimal.ops[:position], *minimal.ops[position + 1 :]]
                    self.assertFalse(self.reproduces(bug, shorter), f"op {position} is not needed")

    def test_the_unsigned_reproducer_keeps_only_the_forged_envelope(self) -> None:
        (op,) = self.minimal["accept_unsigned_card_resolve"].ops
        self.assertEqual(set(op), {"op", "forge"})

    def test_minimizing_is_deterministic(self) -> None:
        for bug in PLANTED:
            with self.subTest(bug=bug):
                self.assertEqual(self.minimize(bug), self.minimal[bug])

    def test_a_case_that_does_not_fail_cannot_be_minimized(self) -> None:
        with self.assertRaises(ValueError):
            agent_fuzzer.minimize_failure(ReferenceTarget(), self.cases[0], PLANTED["leak_hold_token"], self.seed)

    def test_each_regression_test_fails_on_the_buggy_target_and_passes_on_the_fixed_one(self) -> None:
        for bug, signature in PLANTED.items():
            with self.subTest(bug=bug), tempfile.TemporaryDirectory() as folder:
                target_name = f"reference:{bug}"
                data_path, test_path = agent_fuzzer.emit_regression(
                    self.minimal[bug], signature, target_name, self.seed, pathlib.Path(folder)
                )
                document = json.loads(data_path.read_text(encoding="utf-8"))
                self.assertEqual(document["format"], agent_fuzzer.REPRODUCER_FORMAT)
                self.assertEqual((document["seed"], document["signature"]), (self.seed, signature))
                self.assertEqual(document["ops"], self.minimal[bug].ops)
                self.assertIn(data_path.name, test_path.read_text(encoding="utf-8"))
                buggy = run_regressions(pathlib.Path(folder), target_name)
                fixed = run_regressions(pathlib.Path(folder), "reference")
                self.assertEqual(buggy.returncode, 1, buggy.stderr)
                self.assertIn(signature, buggy.stderr)
                self.assertIn("Ran 1 test", buggy.stderr)
                self.assertEqual(fixed.returncode, 0, fixed.stderr)
                self.assertIn("Ran 1 test", fixed.stderr)

    def test_every_signature_of_every_planted_bug_becomes_a_regression_that_passes_once_fixed(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            for bug in PLANTED:
                target = ReferenceTarget([bug])
                written = agent_fuzzer.minimize_report(target, self.reports[bug], pathlib.Path(folder))
                self.assertEqual(len(written), len(self.reports[bug].signatures()))
                self.assertEqual(run_regressions(pathlib.Path(folder), f"reference:{bug}").returncode, 1)
            fixed = run_regressions(pathlib.Path(folder), "reference")
            self.assertEqual(fixed.returncode, 0, fixed.stderr)
            fresh = {path.name: path.read_bytes() for path in pathlib.Path(folder).iterdir()}
            planted = {
                path.stem
                for path in agent_fuzzer.REGRESSIONS_DIR.glob("*.json")
                if any(name.startswith("reference:") for name in agent_fuzzer.found_on(path))
            }
            kept = {
                path.name: path.read_bytes()
                for path in agent_fuzzer.REGRESSIONS_DIR.iterdir()
                if path.is_file() and path.stem.removeprefix("test_regression_") in planted
            }
            self.assertEqual(sorted(fresh), sorted(kept))
            self.assertEqual(fresh, kept)


if __name__ == "__main__":
    unittest.main()
