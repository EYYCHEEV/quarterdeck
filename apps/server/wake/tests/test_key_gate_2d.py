import base64
import hashlib
import os
import re
from pathlib import Path
from unittest.mock import patch

import common
import deployment
import test_install_gaps_2d as gaps
from support import SafeTest

ROOT = Path(__file__).parents[1]
FAIL = "QD_WAKE_FAIL bot=all class=wake-key-mismatch\n"
LEFTOVER = "QD_WAKE_FAIL bot=all class=wake-key-leftover\n"


def unit(name):
    return (ROOT / "units" / name).read_text().splitlines()


class KeyGateG1(SafeTest):
    server = gaps.MailCopyG1.server
    paths = gaps.MailCopyG1.paths

    def intent(self):
        return self.paths()[0].parent / "inbound.intent"

    def rewrite(self, path, raw):
        mode = path.stat().st_mode & 0o7777
        path.chmod(0o600)
        path.write_bytes(raw)
        path.chmod(mode)

    def test_equal_copies_with_no_intent_record_pass(self):
        self.server(["inbound"])
        self.assertEqual(self.server(["keycheck"]), (0, "keycheck ok\n"))

    def test_an_intent_record_left_behind_fails_even_when_the_copies_are_equal(self):
        self.server(["inbound"])
        self.intent().write_bytes(b"1\n")
        self.intent().chmod(0o600)
        self.assertEqual(self.server(["keycheck"]), (1, FAIL))

    def test_copies_that_differ_fail_with_no_intent_record(self):
        self.server(["inbound"])
        self.rewrite(self.paths()[1], b"placeholder-other-bytes")
        self.assertEqual(self.server(["keycheck"]), (1, FAIL))

    def test_a_missing_copy_or_a_missing_pair_fails(self):
        self.server(["inbound"])
        root_copy, mail_copy, _ = self.paths()
        mail_copy.unlink()
        self.assertEqual(self.server(["keycheck"]), (1, FAIL))
        mail_copy.write_bytes(root_copy.read_bytes())
        mail_copy.chmod(0o440)
        root_copy.unlink()
        self.assertEqual(self.server(["keycheck"]), (1, FAIL))

    def test_a_copy_with_the_wrong_shape_fails_the_gate(self):
        self.server(["inbound"])
        for target, mode in ((self.paths()[1], 0o444), (self.paths()[0], 0o640)):
            with self.subTest(path=str(target.parent.name), mode=oct(mode)):
                original = target.stat().st_mode & 0o7777
                target.chmod(mode)
                self.assertEqual(self.server(["keycheck"]), (1, FAIL))
                target.chmod(original)
        self.assertEqual(self.server(["keycheck"]), (0, "keycheck ok\n"))

    def test_the_intent_record_holds_only_a_number_and_stays_private_after_a_crash(self):
        self.server(["inbound"])
        real = os.replace
        count = []

        def crash(source, destination, **options):
            if destination == "inbound":
                count.append(1)
                if len(count) == 1:
                    raise KeyboardInterrupt
            return real(source, destination, **options)

        with patch.object(os, "replace", crash), self.assertRaises(KeyboardInterrupt):
            self.server(["inbound", "--replace"])
        raw = self.intent().read_bytes()
        self.assertRegex(raw.decode("ascii"), r"\A[0-9]{1,30}\n\Z")
        self.assertEqual(self.intent().stat().st_mode & 0o7777, 0o600)
        self.assertEqual(self.server(["keycheck"]), (1, FAIL))

    def test_no_output_holds_a_value_or_a_digest(self):
        outputs = [self.server(["inbound"])[1]]
        value = self.paths()[0].read_bytes()
        digest = hashlib.sha256(value).digest()
        outputs.append(self.server(["keycheck"])[1])
        self.rewrite(self.paths()[1], b"placeholder-other-bytes")
        outputs.append(self.server(["keycheck"])[1])
        outputs.append(self.server(["status"])[1])
        forbidden = (value.decode("ascii"), digest.hex(), base64.b64encode(digest).decode("ascii"), base64.b64encode(value).decode("ascii"), "placeholder-other-bytes")
        for text in outputs:
            for item in forbidden:
                self.assertNotIn(item, text)

    def test_the_gate_reads_only_and_changes_no_file(self):
        self.server(["inbound"])
        base = self.directory / "server"

        def snapshot():
            return sorted((str(path.relative_to(base)), path.stat().st_mode, path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else b"") for path in base.rglob("*"))

        before = snapshot()
        self.assertEqual(self.server(["keycheck"])[0], 0)
        self.assertEqual(snapshot(), before)

    def test_the_gate_does_not_depend_on_the_mail_server(self):
        self.server(["inbound"])
        self.assertEqual(self.server(["keycheck"])[0], 0)
        text = "\n".join(unit("qd-wake-keycheck.service"))
        for word in ("docker", "stalwart", "mail-1", "compose"):
            self.assertNotIn(word, text)

    def test_the_intake_requires_the_gate_and_starts_after_it(self):
        lines = unit("qd-wake-intake.service")
        requires = [line.split("=", 1)[1].split() for line in lines if line.startswith("Requires=")]
        after = [line.split("=", 1)[1].split() for line in lines if line.startswith("After=")]
        self.assertTrue(any("qd-wake-keycheck.service" in names for names in requires))
        self.assertTrue(any("qd-wake-keycheck.service" in names for names in after))

    def test_the_gate_unit_runs_only_the_key_check_once_before_the_intake(self):
        lines = unit("qd-wake-keycheck.service")
        self.assertIn("Type=oneshot", lines)
        self.assertNotIn("RemainAfterExit=yes", lines)
        self.assertIn("ExecStart=/usr/bin/python3 -B /usr/local/lib/qd-wake/wake_key.py keycheck", lines)
        self.assertEqual([line for line in lines if line.startswith("Before=")], ["Before=qd-wake-intake.service"])
        self.assertEqual([line for line in lines if line.startswith("ExecStart")], ["ExecStart=/usr/bin/python3 -B /usr/local/lib/qd-wake/wake_key.py keycheck"])
        self.assertFalse([line for line in lines if line.startswith("[Install]")])
        for line in ("NoNewPrivileges=yes", "ProtectSystem=strict", "PrivateNetwork=yes", "CapabilityBoundingSet="):
            self.assertIn(line, lines)

    def test_the_gate_unit_is_part_of_the_rendered_deployment(self):
        self.assertIn("qd-wake-keycheck.service", deployment.UNITS)


class OldKeyCopies(SafeTest):
    server = gaps.MailCopyG1.server
    paths = gaps.MailCopyG1.paths
    PLANTED = ".old-0123456789abcdef0123456789abcdef"

    def folders(self):
        root_copy, _, mail_folder = self.paths()
        return root_copy.parent, mail_folder

    def names(self):
        return [sorted(path.name for path in folder.iterdir()) for folder in self.folders()]

    def plant(self):
        for folder, mode in zip(self.folders(), (0o600, 0o440)):
            (folder / self.PLANTED).write_bytes(b"placeholder-old-key")
            (folder / self.PLANTED).chmod(mode)

    def crash_on_second_inbound_replace(self):
        real = os.replace
        count = []

        def crash(source, destination, **options):
            if destination == "inbound":
                count.append(1)
                if len(count) == 2:
                    raise KeyboardInterrupt
            return real(source, destination, **options)

        return crash

    def test_no_old_file_stays_after_a_good_replace(self):
        self.server(["inbound"])
        self.assertEqual(self.server(["inbound", "--replace"]), (0, "inbound present=yes\n"))
        self.assertEqual(self.names(), [["inbound"], ["inbound"]])

    def test_a_left_over_old_file_is_removed_by_the_next_replace(self):
        self.server(["inbound"])
        self.plant()
        self.assertEqual(self.names(), [[self.PLANTED, "inbound"], [self.PLANTED, "inbound"]])
        self.assertEqual(self.server(["inbound", "--replace"]), (0, "inbound present=yes\n"))
        self.assertEqual(self.names(), [["inbound"], ["inbound"]])

    def test_a_crash_leaves_old_files_and_the_next_replace_removes_them(self):
        self.server(["inbound"])
        with patch.object(os, "replace", self.crash_on_second_inbound_replace()), self.assertRaises(KeyboardInterrupt):
            self.server(["inbound", "--replace"])
        for names in self.names():
            self.assertTrue([name for name in names if name.startswith(".old-")])
        self.assertEqual(self.server(["inbound", "--replace"]), (0, "inbound present=yes\n"))
        self.assertEqual(self.names(), [["inbound"], ["inbound"]])

    def test_a_failed_replace_that_rolls_back_leaves_no_staged_or_old_file(self):
        self.server(["inbound"])
        real = os.replace
        count = []

        def flaky(source, destination, **options):
            if destination == "inbound":
                count.append(1)
                if len(count) == 2:
                    raise OSError("placeholder-second-replace")
            return real(source, destination, **options)

        with patch.object(os, "replace", flaky):
            self.assertEqual(self.server(["inbound", "--replace"]), (1, "class=io\n"))
        self.assertEqual(self.names(), [["inbound"], ["inbound"]])
        self.assertEqual(self.server(["keycheck"]), (0, "keycheck ok\n"))

    def test_the_keycheck_command_removes_left_overs_after_a_pass_and_leaves_them_after_a_fail(self):
        self.server(["inbound"])
        self.plant()
        self.assertEqual(self.server(["keycheck"]), (0, "keycheck ok\n"))
        self.assertEqual(self.names(), [["inbound"], ["inbound"]])
        self.plant()
        mail_copy = self.paths()[1]
        mail_copy.chmod(0o600)
        mail_copy.write_bytes(b"placeholder-other-bytes")
        mail_copy.chmod(0o440)
        self.assertEqual(self.server(["keycheck"]), (1, FAIL))
        self.assertEqual(self.names(), [[self.PLANTED, "inbound"], [self.PLANTED, "inbound"]])

    def unlink_refused_for_old_copies(self):
        real = os.unlink

        def refused(name, *args, **options):
            if str(name).startswith(".old-"):
                raise PermissionError("placeholder-cleanup-refused")
            return real(name, *args, **options)

        return refused

    def assert_no_value_digest_or_path(self, text, value):
        for item in (
            value.decode("ascii"),
            hashlib.sha256(value).hexdigest(),
            "placeholder-old-key",
            "placeholder-cleanup-refused",
            self.PLANTED,
            str(self.directory),
        ):
            self.assertNotIn(item, text)

    def test_a_failed_cleanup_after_a_passing_pair_fails_the_keycheck(self):
        self.server(["inbound"])
        value = self.paths()[0].read_bytes()
        self.plant()
        with patch.object(os, "unlink", self.unlink_refused_for_old_copies()):
            code, text = self.server(["keycheck"])
        self.assertEqual((code, text), (1, LEFTOVER))
        self.assertNotIn("keycheck ok", text)
        self.assert_no_value_digest_or_path(text, value)
        self.assertEqual(self.names(), [[self.PLANTED, "inbound"], [self.PLANTED, "inbound"]])
        self.assertEqual(self.server(["keycheck"]), (0, "keycheck ok\n"))
        self.assertEqual(self.names(), [["inbound"], ["inbound"]])

    def test_a_cleanup_that_refuses_with_a_failure_also_fails_the_keycheck(self):
        import wake_key

        self.server(["inbound"])
        value = self.paths()[0].read_bytes()
        self.plant()
        with patch.object(wake_key.Store, "clean_leftovers", side_effect=wake_key.Failure("io")):
            code, text = self.server(["keycheck"])
        self.assertEqual((code, text), (1, LEFTOVER))
        self.assert_no_value_digest_or_path(text, value)

    def test_the_read_only_check_used_by_the_runner_removes_nothing(self):
        import wake_key

        self.server(["inbound"])
        self.plant()
        with patch.object(wake_key, "ROOT_UID", os.getuid()), patch.object(common, "MAIL_GID", os.getgid(), create=True):
            self.assertTrue(wake_key.Store(self.directory / "server").keycheck())
        self.assertEqual(self.names(), [[self.PLANTED, "inbound"], [self.PLANTED, "inbound"]])

    def test_the_mail_group_can_read_no_old_key_after_a_run_ends(self):
        self.server(["inbound"])
        old = self.paths()[0].read_bytes()
        self.assertEqual(self.server(["inbound", "--replace"]), (0, "inbound present=yes\n"))
        new = self.paths()[0].read_bytes()
        self.assertNotEqual(old, new)
        base = self.directory / "server/etc/quarterdeck/secrets"
        self.assertEqual([path.name for path in base.rglob("*") if path.is_file() and old in path.read_bytes()], [])
        self.assertEqual([path.name for path in self.folders()[1].iterdir() if path.stat().st_mode & 0o040], ["inbound"])
        self.assertEqual(self.paths()[1].read_bytes(), new)

    def test_no_output_holds_a_value_or_a_digest_when_left_overs_are_removed(self):
        self.server(["inbound"])
        value = self.paths()[0].read_bytes()
        self.plant()
        outputs = [self.server(["keycheck"])[1], self.server(["inbound", "--replace"])[1], self.server(["status"])[1]]
        for text in outputs:
            for item in (value.decode("ascii"), hashlib.sha256(value).hexdigest(), "placeholder-old-key", self.PLANTED):
                self.assertNotIn(item, text)

    def test_the_gate_unit_may_write_only_the_key_folders_and_the_lock_folder(self):
        lines = unit("qd-wake-keycheck.service")
        self.assertEqual(
            [line for line in lines if line.startswith("ReadWritePaths=")],
            ["ReadWritePaths=/etc/quarterdeck/secrets/wake-intake /etc/quarterdeck/secrets/wake-mail /etc/quarterdeck/wake"],
        )


class SenderUserLength(SafeTest):
    server = gaps.MailCopyG1.server
    WIDE = re.compile(r"[a-z][a-z0-9-]{0,60}\Z")

    def test_the_limit_is_the_user_name_limit_and_the_prefix_is_counted(self):
        self.assertEqual(common.SENDER_USER_LIMIT, 32)
        self.assertEqual(common.bot_name("a" * 28), "a" * 28)
        with self.assertRaises(common.Refused) as caught:
            common.bot_name("a" * 29)
        self.assertEqual(caught.exception.category, "4xx")

    def test_the_length_rule_holds_without_the_name_pattern(self):
        with patch.object(common, "BOT", self.WIDE):
            self.assertEqual(common.bot_name("a" * 28), "a" * 28)
            for length in (29, 30, 60):
                with self.subTest(length=length):
                    with self.assertRaises(common.Refused) as caught:
                        common.bot_name("a" * length)
                    self.assertEqual(caught.exception.category, "4xx")

    def test_the_key_tool_refuses_a_long_name_with_the_one_fixed_class_before_any_change(self):
        base = self.directory / "server"
        with patch.object(common, "BOT", self.WIDE):
            fixed = self.server(["set", "Bad Name"])
            self.assertEqual(self.server(["set", "a" * 29]), fixed)
            self.assertEqual(self.server(["set", "a" * 60]), fixed)
            self.assertEqual(self.server(["set", "a" * 28]), (1, "class=invalid-body\n"))
        self.assertNotIn("a" * 29, fixed[1])
        self.assertEqual(sorted(path.name for path in base.rglob("*") if path.is_file()), [])
