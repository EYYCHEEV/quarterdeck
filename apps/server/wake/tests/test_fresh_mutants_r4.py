import types
import unittest
from pathlib import Path
from unittest.mock import patch

import test_fresh_install_r4 as checks

ROOT = Path(__file__).parents[1]


class FreshMutantsR4(unittest.TestCase):
    def changed(self, filename, replacements):
        path = ROOT / filename
        source = path.read_text()
        for old, new in replacements:
            self.assertEqual(source.count(old), 1)
            source = source.replace(old, new, 1)
        module = types.ModuleType("fresh_mutant")
        module.__file__ = str(path)
        exec(compile(source, str(path), "exec"), module.__dict__)
        return module

    def require_assertion(self, method, replacements):
        result = unittest.TestResult()
        with patch.multiple(checks, **replacements):
            checks.FreshInstallR4(method).run(result)
        self.assertEqual(result.testsRun, 1)
        self.assertFalse(result.errors, "freshness mutant produced an execution error")
        self.assertTrue(result.failures, "freshness mutant survived")
        print(f"RED fresh-mutant {method}: caught by {len(result.failures)} assertion(s), zero errors")

    def test_retained_marker_is_caught(self):
        old = "                initial_state(folder, state)"
        new = old + '\n                atomic_file(folder / (state + ".fresh"), b"qd-wake-fresh-v1\\n", 0o444)'
        module = self.changed("runner/operations.py", [(old, new)])
        self.require_assertion("test_root_runner_writes_and_fsyncs_initial_state_before_handover", {"LocalOperations": module.LocalOperations})

    def test_handover_before_first_write_is_caught(self):
        old = '                initial_state(folder, state)\n                self.execute(["chown", service + ":" + service, str(folder / state), str(folder)])'
        new = '                self.execute(["chown", service + ":" + service, str(folder / state), str(folder)])\n                initial_state(folder, state)'
        module = self.changed("runner/operations.py", [(old, new)])
        self.require_assertion("test_root_runner_writes_and_fsyncs_initial_state_before_handover", {"LocalOperations": module.LocalOperations})

    def test_unblocked_missing_state_path_is_caught_for_both_services(self):
        broker = self.changed("broker/ledger.py", [("self.clock() + HOUR", "0")])
        verifier = self.changed("verify/service.py", [("(now + HOUR,)", "(0,)"), ('connection.execute("INSERT INTO metadata VALUES (\'startup_wait\', ?)", (now + SPACING,))', 'connection.execute("INSERT INTO metadata VALUES (\'startup_wait\', ?)", (0,))')])
        self.require_assertion("test_missing_state_is_always_blocked_with_no_marker", {"Ledger": broker.Ledger, "Verifier": verifier.Verifier})
