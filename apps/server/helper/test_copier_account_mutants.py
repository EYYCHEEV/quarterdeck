import contextlib
import unittest
from unittest import mock

import stalwart_admin
import test_copier_account as cases


def any_bot_name(value):
    return isinstance(value, str) and stalwart_admin.BOT_NAME.fullmatch(value) is not None


MUTANTS = [
    ("copier set lacks destroy", "CopierAccountTests.test_the_copier_account_gets_the_active_set_plus_email_destroy", lambda: [
        mock.patch.object(stalwart_admin, "COPIER_ACTIVE_PERMISSIONS", stalwart_admin.ACTIVE_PERMISSIONS),
        mock.patch.object(stalwart_admin, "COPIER_ACTIVE_KEY_PERMISSIONS", stalwart_admin.ACTIVE_KEY_PERMISSIONS),
    ]),
    ("destroy for every account", "CopierAccountTests.test_every_other_account_keeps_todays_set", lambda: [
        mock.patch.object(stalwart_admin, "ACTIVE_PERMISSIONS", stalwart_admin.COPIER_ACTIVE_PERMISSIONS),
        mock.patch.object(stalwart_admin, "ACTIVE_KEY_PERMISSIONS", stalwart_admin.COPIER_ACTIVE_KEY_PERMISSIONS),
        mock.patch.object(
            stalwart_admin.StalwartAdmin,
            "_destroy_only_for_the_copier",
            lambda self, account_id, enabled: None,
        ),
    ]),
    ("destroy guard removed", "CopierAccountTests.test_granting_destroy_to_any_account_but_the_copier_is_refused", lambda: [
        mock.patch.object(
            stalwart_admin.StalwartAdmin,
            "_destroy_only_for_the_copier",
            lambda self, account_id, enabled: None,
        ),
    ]),
    ("copier name open to bots", "CopierAccountTests.test_no_bot_can_take_the_copier_name", lambda: [
        mock.patch.object(stalwart_admin, "is_bot_name", any_bot_name),
    ]),
    ("registry accepts the copier", "CopierAccountTests.test_the_project_registry_never_names_the_copier", lambda: [
        mock.patch.object(stalwart_admin, "is_bot_name", any_bot_name),
    ]),
]


def outcome(test_name, patches):
    result = unittest.TestResult()
    with contextlib.ExitStack() as stack:
        for patch in patches:
            stack.enter_context(patch)
        unittest.defaultTestLoader.loadTestsFromName(test_name, cases).run(result)
    return result


class CopierAccountMutantTests(unittest.TestCase):
    def test_every_target_passes_without_a_mutant(self):
        for test_name in sorted({target for _, target, _ in MUTANTS}):
            with self.subTest(target=test_name):
                result = outcome(test_name, [])
                self.assertEqual(result.testsRun, 1)
                self.assertTrue(result.wasSuccessful())

    def test_each_mutant_fails_its_target_as_an_assertion(self):
        for label, test_name, patches in MUTANTS:
            with self.subTest(mutant=label):
                result = outcome(test_name, patches())
                self.assertEqual(result.testsRun, 1)
                self.assertEqual(result.errors, [])
                self.assertNotEqual(result.failures, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
