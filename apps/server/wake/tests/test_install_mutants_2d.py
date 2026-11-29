import contextlib
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import common
import outbox
import runner.__main__ as entry
import runner.operations as operations
import runner.stage as stage
import runner.switch as switch
import test_install_gaps_2d as gaps
import test_key_gate_2d as gate
import test_render_2d as rendering

ROOT = Path(__file__).parents[1]


def mutated(path, old, new):
    raw = (ROOT / path).read_text()
    if raw.count(old) != 1:
        raise AssertionError("snippet is not unique: " + path)
    module = types.ModuleType(path.removesuffix(".py").replace("/", "."))
    module.__file__ = str(ROOT / path)
    exec(compile(raw.replace(old, new, 1), str(ROOT / path), "exec"), module.__dict__)
    return module


class InstallMutants(unittest.TestCase):
    def killed(self, case, method, patches=(), modules=None):
        result = unittest.TestResult()
        with contextlib.ExitStack() as stack:
            for target, name, value in patches:
                stack.enter_context(patch.object(target, name, value))
            if modules:
                stack.enter_context(patch.dict(sys.modules, modules))
            case(method).run(result)
        self.assertEqual(result.testsRun, 1)
        self.assertEqual(result.errors, [], "mutant failed by an execution error rather than an assertion")
        self.assertTrue(result.failures, "mutant survived")
        print(f"RED install-mutant {method}: caught by {len(result.failures)} assertion(s), zero errors")

    def test_mutant_g1_no_mail_copy_is_caught(self):
        module = mutated("wake_key.py", 'self.replace(((intake, "inbound", raw), (mail, "inbound", raw, shape)))', 'self.replace(((intake, "inbound", raw),))')
        self.killed(gaps.MailCopyG1, "test_inbound_writes_a_root_copy_and_a_byte_identical_mail_copy", modules={"wake_key": module})

    def test_mutant_g1_keycheck_that_always_passes_is_caught(self):
        module = mutated("wake_key.py", "return self.metadata(intake, INTENT) is None and self.same(intake, mail)", "return True")
        self.killed(gate.KeyGateG1, "test_copies_that_differ_fail_with_no_intent_record", modules={"wake_key": module})

    def test_mutant_g1_no_intent_record_is_caught(self):
        module = mutated("wake_key.py", 'self.replace(((intake, INTENT, str(time.time_ns()).encode("ascii") + b"\\n"),))', "pass")
        self.killed(gaps.MailCopyG1, "test_a_crash_between_the_two_replaces_leaves_a_mixed_pair_that_the_gate_catches_and_a_new_replace_repairs", modules={"wake_key": module})

    def test_mutant_g1_execute_that_skips_the_keycheck_is_caught(self):
        module = mutated("runner/stage.py", "if not store.keycheck():", "if False:")
        module.Stop = stage.Stop
        self.killed(gaps.StageG3G4, "test_a_mixed_or_unfinished_key_pair_stops_the_run", patches=[(entry, "preflight", module.preflight)])

    def test_mutant_g2_no_sender_users_is_caught(self):
        module = mutated("runner/operations.py", 'names += [f"g qdw-{bot} -", f"u qdw-{bot} -:qdw-{bot} - /nonexistent", f"m qdw-{bot} qd-wake-senders"]', "names += []")
        self.killed(gaps.SenderUserG2, "test_sysusers_creates_each_bot_sender_user_in_the_same_call", patches=[(operations.LocalOperations, "install_disabled", module.LocalOperations.install_disabled)])

    def test_mutant_g3_stage_that_accepts_a_wrong_folder_is_caught(self):
        module = mutated("runner/stage.py", "if path.is_symlink() or (path.exists() and not private(path, owner)):", "if path.is_symlink():")
        module.Stop = stage.Stop
        self.killed(gaps.StageG3G4, "test_stage_refuses_an_existing_private_folder_with_another_mode", patches=[(entry, "stage_host", module.stage)])

    def test_mutant_g4_execute_that_skips_the_compose_hash_is_caught(self):
        module = mutated("runner/stage.py", 'if hashlib.sha256(current).hexdigest() != entry["sha256"]:', "if False:")
        module.Stop = stage.Stop
        self.killed(gaps.StageG3G4, "test_execute_refuses_when_a_live_compose_file_hash_differs", patches=[(entry, "preflight", module.preflight)])

    def test_mutant_g5_notice_that_raises_is_caught(self):
        module = mutated("outbox.py", 'emit("all", "spool-unavailable", failure=True)\n            return False', "raise")
        self.assertIsNot(module.Outbox, outbox.Outbox)
        self.killed(gaps.NotifierPathsG5, "test_a_notice_that_cannot_land_fails_closed_into_the_journal_with_a_fixed_class", modules={"outbox": module})

    def test_mutant_g5_unit_paths_without_the_prefix_are_caught(self):
        real = Path.read_text

        def reading(self, *arguments, **options):
            text = real(self, *arguments, **options)
            return text.replace("-/var/spool/qd-notify", "/var/spool/qd-notify") if self.suffix == ".service" else text

        self.killed(gaps.NotifierPathsG5, "test_every_notifier_path_in_a_unit_is_optional_and_nothing_else_is", patches=[(Path, "read_text", reading)])

    def test_mutant_g6_restart_with_the_default_limit_is_caught(self):
        module = mutated("runner/operations.py", "self.execute(arguments, timeout=150)", "self.execute(arguments)")
        self.killed(gaps.RestartG6, "test_the_restart_has_its_own_150_second_limit", patches=[(operations.LocalOperations, "restart", module.LocalOperations.restart)])

    def test_mutant_g6_readiness_polled_at_another_pace_is_caught(self):
        module = mutated("runner/operations.py", "self.sleep(3)", "self.sleep(30)")
        self.killed(gaps.RestartG6, "test_readiness_is_polled_every_3_seconds_and_fails_only_after_120", patches=[(operations.LocalOperations, "health", module.LocalOperations.health)])

    def test_mutant_g7_undo_that_always_restarts_is_caught(self):
        module = mutated("runner/switch.py", "if self.enable_attempted is not False:", "if True:")
        self.killed(gaps.UndoG7, "test_a_failure_before_the_enable_never_restarts_the_mail_server_in_the_undo", patches=[(switch.SwitchOn, "rollback", module.SwitchOn.rollback)])

    def test_mutant_g8_no_identity_check_is_caught(self):
        module = mutated("runner/operations.py", "if helper_identity.required(self.config):", "if False:")
        self.killed(gaps.IdentityG8, "test_a_matching_helper_is_accepted_before_the_first_management_call", patches=[(operations.LocalOperations, "verify_identity", module.LocalOperations.verify_identity)])

    def test_mutant_g9_check_that_always_exits_clean_is_caught(self):
        module = mutated("runner/__main__.py", "return 0 if sound else 1", "return 0")
        self.killed(gaps.CheckG9, "test_a_mismatched_helper_stops_the_management_lines_and_exits_nonzero", patches=[(entry, "check", module.check)])

    def test_mutant_g10_final_check_without_senders_is_caught(self):
        module = mutated("runner/operations.py", '"qd-wake-broker.service", *senders])', '"qd-wake-broker.service"])')
        self.killed(gaps.FinalCheckG10, "test_the_final_check_includes_every_bot_sender_socket_and_service", patches=[(operations.LocalOperations, "network", module.LocalOperations.network)])

    def test_mutant_g11_no_enable_is_caught(self):
        module = mutated("runner/operations.py", 'self.execute(["systemctl", "enable", *self.units, "qd-wake-firewall.service"])', "pass")
        self.killed(gaps.RebootG11, "test_the_install_enables_every_unit_and_the_firewall_loader", patches=[(operations.LocalOperations, "install_disabled", module.LocalOperations.install_disabled)])

    def test_mutant_render_writable_mount_is_caught(self):
        module = mutated("install/render.py", '"read_only": True', '"read_only": False')
        self.killed(rendering.Rendering, "test_the_overlay_adds_only_the_read_only_mail_copy_mount", modules={"install.render": module})

    def test_mutant_config_that_skips_the_copy_path_rule_is_caught(self):
        module = mutated("install/config.py", 'config["stalwart_inbound_file"] == str(config["mail_copy_dir"]) + "/inbound",', "True,")
        self.killed(rendering.ConfigTemplate, "test_bad_values_are_refused", modules={"install.config": module})

    def test_mutant_old_files_kept_after_a_good_replace_is_caught(self):
        module = mutated("wake_key.py", 'raise Failure("io")\n            self.sweep(intake, mail)\n', 'raise Failure("io")\n')
        self.killed(gate.OldKeyCopies, "test_no_old_file_stays_after_a_good_replace", modules={"wake_key": module})

    def test_mutant_staged_files_kept_after_a_rolled_back_replace_is_caught(self):
        module = mutated("wake_key.py", 'if error.category != "rollback":', "if False:")
        self.killed(gate.OldKeyCopies, "test_a_failed_replace_that_rolls_back_leaves_no_staged_or_old_file", modules={"wake_key": module})

    def test_mutant_keycheck_command_that_never_removes_old_files_is_caught(self):
        module = mutated("wake_key.py", "Store(root).clean_leftovers()", "pass")
        self.killed(gate.OldKeyCopies, "test_the_keycheck_command_removes_left_overs_after_a_pass_and_leaves_them_after_a_fail", modules={"wake_key": module})

    def test_mutant_keycheck_that_swallows_a_failed_cleanup_is_caught(self):
        module = mutated("wake_key.py", 'emit("all", "wake-key-leftover", failure=True)\n                return 1', "pass")
        self.killed(gate.OldKeyCopies, "test_a_failed_cleanup_after_a_passing_pair_fails_the_keycheck", modules={"wake_key": module})

    def test_mutant_sweep_that_removes_the_live_copies_is_caught(self):
        module = mutated("wake_key.py", 'LEFTOVERS = (".old-", ".new-", ".failed-")', 'LEFTOVERS = ("",)')
        self.killed(gate.OldKeyCopies, "test_no_old_file_stays_after_a_good_replace", modules={"wake_key": module})

    def test_mutant_sender_user_limit_one_too_high_is_caught(self):
        self.killed(gate.SenderUserLength, "test_the_length_rule_holds_without_the_name_pattern", patches=[(common, "SENDER_USER_LIMIT", 33)])

    def test_mutant_no_sender_user_length_rule_is_caught(self):
        self.killed(gaps.StageG3G4, "test_the_length_rule_stops_a_long_name_even_when_the_name_pattern_would_let_it_by", patches=[(common, "SENDER_USER_LIMIT", 10**6)])


if __name__ == "__main__":
    unittest.main()
