import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import test_key_entry
import test_key_failures

ROOT = Path(__file__).parents[1]


class KeyMutantTests(unittest.TestCase):
    def caught(self, filename, old, new, case, method, prefix=""):
        path = ROOT / filename
        source = path.read_text()
        self.assertEqual(source.count(old), 1)
        module = types.ModuleType(filename.removesuffix(".py"))
        module.__file__ = str(path)
        exec(compile(prefix + source.replace(old, new, 1), str(path), "exec"), module.__dict__)
        result = unittest.TestResult()
        with patch.dict(sys.modules, {module.__name__: module}):
            case(method).run(result)
        self.assertEqual(result.testsRun, 1)
        self.assertFalse(result.errors, "mutant failed by an execution error rather than an assertion")
        self.assertTrue(result.failures, "mutant survived")
        print(f"RED key-mutant {method}: caught by {len(result.failures)} assertion(s), zero errors")

    def test_value_in_argv_is_caught(self):
        self.caught("wake_key_push.py", "subprocess.run(command, input=raw,", 'subprocess.run(command + [raw.decode("ascii")], input=raw,', test_key_entry.KeyEntryTests, "test_push_uses_only_stdin_and_discards_all_child_output")

    def test_value_printed_on_error_is_caught(self):
        self.caught("wake_key_push.py", 'except Exception:\n        print("class=" + category)', 'except Exception as error:\n        print("class=" + category + " " + str(error))', test_key_failures.KeyFailureTests, "test_transport_failure_exception_and_timeout_never_echo_remote_output")

    def test_world_readable_file_is_caught(self):
        self.caught("wake_key.py", "os.fchmod(descriptor, 0o600)", "os.fchmod(descriptor, 0o644)", test_key_entry.KeyEntryTests, "test_root_set_and_status_write_private_sources_without_reading_key")

    def test_follow_a_link_is_caught(self):
        self.caught("wake_key.py", "os.stat(name, dir_fd=directory, follow_symlinks=False)", "os.stat(name, dir_fd=directory, follow_symlinks=True)", test_key_failures.KeyFailureTests, "test_links_at_each_file_and_parent_are_refused_without_following")

    def test_second_url_rule_that_drifts_is_caught(self):
        prefix = 'from types import SimpleNamespace\nfrom urllib.parse import urlsplit\ndef copied_endpoint(value):\n    parsed = urlsplit(value)\n    if parsed.scheme not in {"http", "https"} or not parsed.hostname:\n        raise ValueError\n    return SimpleNamespace(host=parsed.hostname)\n'
        self.caught("wake_key_push.py", "target = endpoint(url)", "target = copied_endpoint(url)", test_key_failures.KeyFailureTests, "test_shared_url_refusal_set_is_enforced_at_both_boundaries", prefix)
