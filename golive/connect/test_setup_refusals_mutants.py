import contextlib
import os
import stat
import unittest
from unittest import mock

import qd
import qd_connect
import test_setup_refusals as cases

REAL_MAIL = qd_connect.ConnectService._mail


def too_open_with(open_bits=0o077, links=True, exact=False):
    def mutant(path, *, folder):
        try:
            details = os.lstat(path)
        except OSError:
            return False
        kind = stat.S_ISDIR(details.st_mode) if folder else stat.S_ISREG(details.st_mode)
        mode = stat.S_IMODE(details.st_mode)
        loose = mode != (0o700 if folder else 0o600) if exact else bool(mode & open_bits)
        return kind and (
            details.st_uid != os.getuid()
            or loose
            or (links and not folder and details.st_nlink != 1)
        )

    return mutant


def mail_named_as_key(service, operation):
    try:
        return REAL_MAIL(service, operation)
    except Exception as error:
        raise qd_connect.KeyUnreadable("stand-in") from error


MUTANTS = [
    ("named lines fall to the catch-all", "TooOpenTests.test_a_0755_key_folder_where_the_client_checks_a_folder_names_the_modes", lambda: [
        mock.patch.object(qd_connect, "NamedRefusal", type("NeverRaised", (Exception,), {})),
    ]),
    ("diagnosis never finds an open folder", "TooOpenTests.test_a_0755_key_folder_where_the_client_checks_a_folder_names_the_modes", lambda: [
        mock.patch.object(qd_connect.FileV1Adapter, "_setup_too_open", lambda self: False),
    ]),
    ("diagnosis always finds an open folder", "OtherSetupRefusalTests.test_a_key_that_cannot_be_read_names_the_key", lambda: [
        mock.patch.object(qd_connect.FileV1Adapter, "_setup_too_open", lambda self: True),
    ]),
    ("only group bits count", "TooOpenTests.test_a_key_folder_open_to_the_group_or_others_names_the_modes", lambda: [
        mock.patch.object(qd_connect, "_too_open", too_open_with(open_bits=0o070)),
    ]),
    ("links not counted", "TooOpenTests.test_a_file_linked_twice_names_the_modes", lambda: [
        mock.patch.object(qd_connect, "_too_open", too_open_with(links=False)),
    ]),
    ("any wrong mode counts as too open", "OtherSetupRefusalTests.test_a_key_that_cannot_be_read_names_the_key", lambda: [
        mock.patch.object(qd_connect, "_too_open", too_open_with(exact=True)),
    ]),
    ("too open config named as invalid", "TooOpenTests.test_a_0644_config_names_the_modes", lambda: [
        mock.patch.object(qd_connect, "FoldersTooOpen", qd_connect.ConfigInvalid),
    ]),
    ("config refusals unnamed", "OtherSetupRefusalTests.test_a_config_that_cannot_be_used_names_the_configuration", lambda: [
        mock.patch.object(qd_connect, "ConfigInvalid", qd_connect.ConnectRefused),
    ]),
    ("key refusals unnamed", "OtherSetupRefusalTests.test_a_key_that_cannot_be_read_names_the_key", lambda: [
        mock.patch.object(qd_connect, "KeyUnreadable", qd_connect.ConnectRefused),
    ]),
    ("adapter start failure unnamed", "OtherSetupRefusalTests.test_an_adapter_that_cannot_start_names_the_key", lambda: [
        mock.patch.object(qd_connect, "KeyUnreadable", qd_connect.ConnectRefused),
    ]),
    ("catch-all replaced by a named line", "WorkingSetupTests.test_a_down_mail_server_still_prints_the_catch_all", lambda: [
        mock.patch.object(qd, "PUBLIC_FAILURE", qd_connect.ConfigInvalid.line),
    ]),
    ("mail refusals named as key refusals", "WorkingSetupTests.test_a_mail_refusal_after_a_good_setup_still_prints_the_catch_all", lambda: [
        mock.patch.object(qd_connect.ConnectService, "_mail", mail_named_as_key),
    ]),
]


def outcome(test_name, patches):
    result = unittest.TestResult()
    with contextlib.ExitStack() as stack:
        for patch in patches:
            stack.enter_context(patch)
        unittest.defaultTestLoader.loadTestsFromName(test_name, cases).run(result)
    return result


class SetupRefusalMutantTests(unittest.TestCase):
    def test_every_target_passes_without_a_mutant(self):
        for test_name in sorted({target for _, target, _ in MUTANTS}):
            with self.subTest(target=test_name):
                result = outcome(test_name, [])
                self.assertEqual(result.testsRun, 1)
                self.assertTrue(result.wasSuccessful())

    def test_the_copied_check_matches_the_real_one_without_a_mutant(self):
        with mock.patch.object(qd_connect, "_too_open", too_open_with()):
            for target in sorted({target for _, target, _ in MUTANTS}):
                with self.subTest(target=target):
                    self.assertTrue(outcome(target, []).wasSuccessful())

    def test_each_mutant_fails_its_target_as_an_assertion(self):
        for label, test_name, patches in MUTANTS:
            with self.subTest(mutant=label):
                result = outcome(test_name, patches())
                self.assertEqual(result.testsRun, 1)
                self.assertEqual(result.errors, [])
                self.assertNotEqual(result.failures, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
