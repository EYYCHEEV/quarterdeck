import contextlib
import re
import unittest
from unittest import mock

import door_policy
import test_copy_script as cases


REAL_RENDER = door_policy.render_copy_script
REAL_REQUIRE = door_policy._require
REAL_ADDRESSES = door_policy._copy_addresses
GUARD = re.compile(
    r'(if not anyof \(\n    envelope :all :is "from" )\[[^\]]*\](,\n    envelope :all :is "to" )\[[^\]]*\]'
)
LOCK = re.compile(
    r'if allof \(envelope :all :is "from" "[^"]*", not envelope :all :is "to" "[^"]*"\) \{\n'
    r'    reject "550 5\.7\.1 Copies go to the reader only\.";\n\}\n\n'
)


def rendered(change):
    def render(copies):
        script = REAL_RENDER(copies)
        return {**script, "contents": change(script["contents"])}

    return mock.patch.object(door_policy, "render_copy_script", render)


def ignoring(field):
    return mock.patch.object(
        door_policy,
        "_require",
        lambda condition, name: REAL_REQUIRE(condition or name == field, name),
    )


def v1_after_the_copy_rules(contents):
    require, rules = contents.split("\n", 1)
    return f"{require}\n\n{rules[len(cases.V1_RULES):].strip()}\n{cases.V1_RULES}"


def always_captain_side(copies):
    address, _ = REAL_ADDRESSES(copies)
    return address, True


def v2_for_every_policy(policy):
    return REAL_RENDER({**cases.CONFIG, "mail_domain": policy["mailDomain"]})


V2_SINGLETONS = {
    **door_policy.EXPECTED_SINGLETONS,
    "MtaStageData": {"script": {"match": {}, "else": f"'{cases.V2_NAME}'"}},
}
PAIR_TEST = "CopyScriptTests.test_each_captain_pair_gets_one_copy_for_the_copier"
MUTANTS = [
    ("bot pairs dropped", PAIR_TEST, lambda: [
        mock.patch.object(door_policy, "BOT_TO_CAPTAIN_PAIRS", ()),
    ]),
    ("captain pairs dropped", PAIR_TEST, lambda: [
        mock.patch.object(door_policy, "CAPTAIN_TO_BOT_PAIRS", ()),
    ]),
    ("bot to bot copied", "CopyScriptTests.test_mail_outside_the_pairs_gets_no_copy", lambda: [
        mock.patch.object(
            door_policy,
            "BOT_TO_CAPTAIN_PAIRS",
            door_policy.BOT_TO_CAPTAIN_PAIRS + (("first_bot", "second_bot"),),
        ),
    ]),
    ("captain_side ignored", "CopyScriptTests.test_captain_side_off_drops_the_two_captain_pairs", lambda: [
        mock.patch.object(door_policy, "_copy_addresses", always_captain_side),
    ]),
    ("reader paired and loop guard emptied", "CopyScriptTests.test_reader_and_copier_mail_is_never_copied", lambda: [
        mock.patch.object(
            door_policy,
            "BOT_TO_CAPTAIN_PAIRS",
            door_policy.BOT_TO_CAPTAIN_PAIRS + (("reader", "captain"),),
        ),
        rendered(lambda contents: GUARD.sub(r'\1"nobody.invalid"\2"nobody.invalid"', contents)),
    ]),
    (
        "loop guard emptied",
        "CopyScriptTests.test_reader_and_copier_stay_uncopied_even_if_a_pair_names_them",
        lambda: [rendered(lambda contents: GUARD.sub(r'\1"nobody.invalid"\2"nobody.invalid"', contents))],
    ),
    ("copier lock removed", "CopyScriptTests.test_copier_mail_goes_to_the_reader_only", lambda: [
        rendered(lambda contents: LOCK.sub("", contents)),
    ]),
    ("copier lock inverted", "CopyScriptTests.test_copier_mail_goes_to_the_reader_only", lambda: [
        rendered(lambda contents: contents.replace('", not envelope :all :is "to"', '", envelope :all :is "to"')),
    ]),
    ("v1 rules moved last", "CopyScriptTests.test_v1_rules_come_first_byte_for_byte", lambda: [
        rendered(v1_after_the_copy_rules),
    ]),
    ("v1 rule changed", "CopyScriptTests.test_v1_rules_come_first_byte_for_byte", lambda: [
        rendered(lambda contents: contents.replace("Exactly one From", "At least one From")),
    ]),
    ("copy not required", "CopyScriptTests.test_v1_rules_come_first_byte_for_byte", lambda: [
        mock.patch.object(door_policy, "COPY_REQUIRE", cases.V1_REQUIRE),
    ]),
    ("copier name fixed", "CopyScriptTests.test_every_name_comes_from_the_config", lambda: [
        rendered(lambda contents: re.sub(r'redirect :copy "[^"]*"', 'redirect :copy "qd-copier@example.test"', contents)),
    ]),
    ("account check removed", "CopyScriptTests.test_unsafe_copies_configs_are_refused", lambda: [
        ignoring("copies accounts"),
    ]),
    ("captain_side type check removed", "CopyScriptTests.test_unsafe_copies_configs_are_refused", lambda: [
        ignoring("copies.captain_side"),
    ]),
    ("door expects v2 without a config", "DoorCheckTests.test_no_copies_config_keeps_todays_door_check", lambda: [
        mock.patch.object(door_policy, "_expected_script", v2_for_every_policy),
        mock.patch.object(door_policy, "_expected_singletons", lambda policy: V2_SINGLETONS),
    ]),
    ("door ignores the copies script", "DoorCheckTests.test_copies_config_makes_the_door_check_expect_v2", lambda: [
        mock.patch.object(door_policy, "_expected_script", lambda policy: door_policy.EXPECTED_SCRIPT),
    ]),
    ("door ignores the v2 stage name", "DoorCheckTests.test_copies_config_makes_the_door_check_expect_v2", lambda: [
        mock.patch.object(door_policy, "_expected_singletons", lambda policy: door_policy.EXPECTED_SINGLETONS),
    ]),
]


def outcome(test_name, patches):
    result = unittest.TestResult()
    with contextlib.ExitStack() as stack:
        for patch in patches:
            stack.enter_context(patch)
        unittest.defaultTestLoader.loadTestsFromName(test_name, cases).run(result)
    return result


class CopyScriptMutantTests(unittest.TestCase):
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
