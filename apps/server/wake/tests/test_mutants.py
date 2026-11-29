
import unittest
from pathlib import Path
from unittest.mock import patch

import broker.ledger as broker_ledger
import verify.service as intake_service
import test_broker
import test_fix1_contract
import test_intake_acceptance
import test_network
import test_outbound_acceptance
import test_runner
import test_reset_r2
import test_security_r2
import sender.service as sender_service

ROOT = Path(__file__).parents[1]


class MutantAcceptance(unittest.TestCase):
    def killed(self, path, old, new, target, symbol, case, method):
        raw = (ROOT / path).read_text()
        self.assertEqual(raw.count(old), 1)
        namespace = {"__name__": "qd_wake_mutant", "__file__": str(ROOT / path)}
        exec(compile(raw.replace(old, new, 1), str(ROOT / path), "exec"), namespace)
        result = unittest.TestResult()
        with patch.object(target, symbol, namespace["Verifier" if symbol == "Intake" else symbol]):
            case(method).run(result)
        self.assertEqual(result.testsRun, 1)
        self.assertTrue(result.failures or result.errors, "mutant survived")

    def test_mutant_1_unsigned_intake_is_caught(self):
        self.killed("verify/service.py", "if not authenticated:", "if False:", test_intake_acceptance, "Intake", test_intake_acceptance.IntakeAcceptance, "test_signature_covers_exact_raw_bytes")

    def test_mutant_2_replay_dedupe_removed_is_caught(self):
        self.killed("verify/service.py", "if not added:", "if False:", test_intake_acceptance, "Intake", test_intake_acceptance.IntakeAcceptance, "test_replayed_request_is_ignored_after_completion_and_restart")

    def test_mutant_3_peer_host_binding_removed_is_caught(self):
        self.killed("broker/service.py", "if authority != expected:", "if False:", test_network, "Broker", test_network.NetworkTests, "test_identity_host_binding_precedes_dns_and_pins_checked_address")

    def test_mutant_4_only_first_dns_answer_checked_is_caught(self):
        self.killed("broker/service.py", "[global_address(answer) for answer in answers]", "[global_address(answers[0])]", test_outbound_acceptance, "Broker", test_outbound_acceptance.OutboundAcceptance, "test_dual_stack_one_bad_answer_rejects_whole_attempt")

    def test_mutant_5_shared_account_cap_removed_is_caught(self):
        self.killed("broker/ledger.py", ">= ACCOUNT_LIMIT", ">= 1000000", test_broker, "Ledger", test_broker.LedgerTests, "test_concurrent_account_reservations_survive_restart")

    def test_mutant_6_rollback_removed_is_caught(self):
        self.killed("runner/switch.py", "            self.rollback()\n            return False", "            self.rollback_ok = True\n            return False", test_runner, "SwitchOn", test_runner.RunnerTests, "test_every_failure_restores_old_configuration_and_retry_reaches_new")

    def require_failed_assertions(self, methods, label):
        suite = unittest.TestSuite(test_fix1_contract.FixOneContract(method) for method in methods)
        result = unittest.TestResult()
        suite.run(result)
        self.assertEqual(result.testsRun, len(methods))
        self.assertEqual(result.errors, [])
        self.assertGreaterEqual(len(result.failures), len(methods), "mutant survived")
        print(f"RED {label}: tests={result.testsRun} assertion_failures={len(result.failures)} errors={len(result.errors)}")

    def test_mutant_7_bot_cap_31_is_caught_in_intake_and_broker(self):
        for module, engine in ((intake_service, "intake"), (broker_ledger, "broker")):
            with patch.object(module, "BOT_LIMIT", 31):
                self.require_failed_assertions([f"test_{engine}_refuses_31st_by_bot_cap_with_spacing_already_satisfied", "test_rolling_lower_edge_is_exclusive_for_both_caps_and_engines"], engine + "-cap-31")
            with patch.object(module, "ACCOUNT_LIMIT", 151):
                self.require_failed_assertions([f"test_{engine}_grok_account_cap_is_independent_of_bot_caps", "test_rolling_lower_edge_is_exclusive_for_both_caps_and_engines", "test_account_window_includes_now_and_conservatively_counts_future_state"], engine + "-account-151")

    def test_mutant_8_signed_window_901_is_caught_at_function_and_http(self):
        with patch.object(intake_service, "WINDOW", 901):
            self.require_failed_assertions(["test_signed_window_function_isolated_bots_and_exact_edges", "test_signed_window_http_isolated_bots_and_exact_edges"], "signed-window-901")

    def test_mutant_9_sender_inet_family_is_caught_in_unit_and_model(self):
        source = ROOT / "units/qd-wake-sender@.service"
        original = Path.read_text
        old = "RestrictAddressFamilies=AF_UNIX\n"
        new = "RestrictAddressFamilies=AF_UNIX AF_INET\n"
        self.assertEqual(original(source).count(old), 1)
        def changed(path, *args, **kwargs):
            value = original(path, *args, **kwargs)
            return value.replace(old, new, 1) if path == source else value
        with patch.object(Path, "read_text", changed):
            self.require_failed_assertions(["test_every_unit_has_exact_network_identity_and_credential_policy", "test_standin_model_requires_exact_sender_address_families_and_policy"], "sender-af-inet")

    def killed_fix_two(self, path, edits, target, symbol, case, method):
        raw = (ROOT / path).read_text()
        for old, new in edits:
            self.assertEqual(raw.count(old), 1)
            raw = raw.replace(old, new, 1)
        namespace = {"__name__": "qd_wake_fix_two_mutant", "__file__": str(ROOT / path)}
        exec(compile(raw, str(ROOT / path), "exec"), namespace)
        result = unittest.TestResult()
        with patch.object(target, symbol, namespace[symbol]):
            case(method).run(result)
        self.assertEqual(result.testsRun, 1)
        self.assertEqual(result.errors, [])
        self.assertTrue(result.failures, "mutant survived")
        print(f"RED fix-two-{symbol}: tests=1 assertion_failures={len(result.failures)} errors=0")

    def test_mutant_10_sender_accepts_intake_uid_is_caught(self):
        self.killed_fix_two("sender/service.py", [('pwd.getpwnam("qd-wake-verify")', 'pwd.getpwnam("qd-wake-intake")')], sender_service, "authorized_uid", test_security_r2.SecurityR2, "test_sender_trusts_verifier_not_intake")

    def test_mutant_11_shared_spool_is_caught(self):
        self.killed_fix_two("outbox.py", [('Path("/var/spool/qd-notify") / source', 'Path("/var/spool/qd-notify")')], test_security_r2, "Outbox", test_security_r2.SecurityR2, "test_source_paths_and_permission_model_are_disjoint")

    def test_mutant_12_rename_before_replacement_fsync_is_caught(self):
        self.killed_fix_two("durable.py", [('    os.replace(temporary, path)\n    checkpoint("after-rename")', '    checkpoint("after-rename")'), ('        checkpoint("before-replacement-fsync")', '        os.replace(temporary, path)\n        checkpoint("before-replacement-fsync")')], test_reset_r2, "recover", test_reset_r2.RecoveryTests, "test_recovery_fsync_precedes_old_link_and_atomic_replacement")

    def test_mutant_13_one_notice_per_refusal_is_caught(self):
        self.killed_fix_two("outbox.py", [('return self.limiter.send((bot, category), lambda: self.record(bot, category), lambda n: self.record("all", "suppressed", n))', 'return self.record(bot, category)')], test_security_r2, "Outbox", test_security_r2.SecurityR2, "test_flood_bounds_lines_files_and_fsyncs_and_summary")

    def test_mutant_14_world_readable_map_is_caught(self):
        self.killed_fix_two("runner/operations.py", [('atomic_file(destination, text.encode())', 'atomic_file(destination, text.encode(), 0o644)')], test_security_r2, "LocalOperations", test_security_r2.SecurityR2, "test_runner_private_configuration_replacements_and_fourth_unit")


if __name__ == "__main__":
    unittest.main()
