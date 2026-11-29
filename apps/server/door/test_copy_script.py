import copy
import re
import unittest
from pathlib import Path
from unittest import mock

import door_policy


ROOT = Path(__file__).resolve().parent
POLICY = ROOT / "door-policy.json"
V1 = door_policy.load_policy(POLICY)["senderPolicy"]["systemScript"]
V1_REQUIRE, V1_RULES = V1["contents"].split("\n", 1)
V2_NAME = "quarterdeck-from-match-v2"
V2_REQUIRE = (
    'require ["variables", "envelope", "reject", "relational", '
    '"comparator-i;ascii-numeric", "copy"];'
)
CONFIG = {
    "mail_domain": "example.test",
    "first_bot": "bot-a",
    "second_bot": "bot-b",
    "captain": "captain",
    "reader": "bot-c",
    "copier": "qd-copier",
}
FIRST = "bot-a@example.test"
SECOND = "bot-b@example.test"
CAPTAIN = "captain@example.test"
READER = "bot-c@example.test"
COPIER = "qd-copier@example.test"
OUTSIDER = "bot-d@example.test"
EVERYONE = (FIRST, SECOND, CAPTAIN, READER, COPIER, OUTSIDER)
PAIRS = ((FIRST, CAPTAIN), (SECOND, CAPTAIN), (CAPTAIN, FIRST), (CAPTAIN, SECOND))
ONE_COPY = [("copy", COPIER)]
LOCKED = [("reject", "550 5.7.1 Copies go to the reader only.")]
SIEVE_TOKEN = re.compile(r'"[^"]*"|:[a-z]+|[a-z]+|[\[\](){},;]')


class CopyRules:
    def __init__(self, text):
        if SIEVE_TOKEN.sub("", text).strip():
            raise AssertionError("the copy rules hold text outside the envelope subset")
        self.tokens = SIEVE_TOKEN.findall(text)
        self.at = 0

    def peek(self):
        return self.tokens[self.at]

    def take(self, expected=None):
        token = self.tokens[self.at]
        self.at += 1
        if expected is not None and token != expected:
            raise AssertionError(f"expected {expected!r}, found {token!r}")
        return token

    def string(self):
        token = self.take()
        if not (token.startswith('"') and token.endswith('"')):
            raise AssertionError(f"expected a string, found {token!r}")
        return token[1:-1]

    def strings(self):
        if self.peek() != "[":
            return [self.string()]
        self.take("[")
        values = [self.string()]
        while self.peek() == ",":
            self.take(",")
            values.append(self.string())
        self.take("]")
        return values

    def test(self, envelope):
        name = self.take()
        if name == "not":
            return not self.test(envelope)
        if name in ("allof", "anyof"):
            self.take("(")
            results = [self.test(envelope)]
            while self.peek() == ",":
                self.take(",")
                results.append(self.test(envelope))
            self.take(")")
            return all(results) if name == "allof" else any(results)
        if name == "envelope":
            self.take(":all")
            self.take(":is")
            parts = self.strings()
            keys = self.strings()
            return any(envelope[part] == key for part in parts for key in keys)
        raise AssertionError(f"the copy rules use a test outside the envelope: {name!r}")

    def block(self, envelope, actions, live):
        self.take("{")
        while self.peek() != "}":
            self.command(envelope, actions, live)
        self.take("}")

    def command(self, envelope, actions, live):
        name = self.take()
        if name == "if":
            matched = self.test(envelope)
            self.block(envelope, actions, live and matched)
        elif name == "reject":
            text = self.string()
            self.take(";")
            if live:
                actions.append(("reject", text))
        elif name == "redirect":
            self.take(":copy")
            target = self.string()
            self.take(";")
            if live:
                actions.append(("copy", target))
        else:
            raise AssertionError(f"unexpected command {name!r}")

    def run(self, envelope):
        actions = []
        while self.at < len(self.tokens):
            self.command(envelope, actions, True)
        return actions


def copy_rules(script):
    _, rules = script["contents"].split("\n", 1)
    if not rules.startswith(V1_RULES):
        raise AssertionError("the v1 rules do not come first")
    return rules[len(V1_RULES):]


def copy_actions(script, sender, recipient):
    return CopyRules(copy_rules(script)).run({"from": sender, "to": recipient})


def readback_for(policy):
    calls = door_policy.build_management_calls(
        policy,
        current_listener_ids=[],
        current_event_ids=[],
        current_script_ids=[],
        current_application_ids=["application-a"],
        domain_id="domain-1",
    )
    readback = copy.deepcopy(policy["singletons"])
    readback["EventTracingLevel"] = [{"id": "event-id", **policy["eventLevels"][0]}]
    readback["SieveSystemScript"] = [{"id": "script-id", **policy["senderPolicy"]["systemScript"]}]
    readback["Domain"] = {"id": "domain-1", "name": policy["mailDomain"], **policy["localDomainPolicy"]}
    readback["Application"] = [{"id": "application-a", **policy["webUi"]}]
    readback["NetworkListener"] = [
        {"id": f"listener-{index}", **listener}
        for index, listener in enumerate(calls[-1][1]["create"].values())
    ]
    return readback


def v2_policy():
    policy = door_policy.load_policy(POLICY)
    policy["copies"] = {**CONFIG, "mail_domain": policy["mailDomain"]}
    policy["senderPolicy"] = {"systemScript": door_policy.render_copy_script(policy["copies"])}
    policy["singletons"]["MtaStageData"] = {"script": {"match": {}, "else": f"'{V2_NAME}'"}}
    return policy


class CopyScriptTests(unittest.TestCase):
    def test_each_captain_pair_gets_one_copy_for_the_copier(self):
        script = door_policy.render_copy_script(CONFIG)
        for sender, recipient in PAIRS:
            with self.subTest(sender=sender, recipient=recipient):
                self.assertEqual(copy_actions(script, sender, recipient), ONE_COPY)

    def test_mail_outside_the_pairs_gets_no_copy(self):
        script = door_policy.render_copy_script(CONFIG)
        for sender in EVERYONE:
            for recipient in EVERYONE:
                if (sender, recipient) in PAIRS:
                    continue
                with self.subTest(sender=sender, recipient=recipient):
                    self.assertNotIn(("copy", COPIER), copy_actions(script, sender, recipient))

    def test_captain_side_off_drops_the_two_captain_pairs(self):
        script = door_policy.render_copy_script({**CONFIG, "captain_side": False})
        self.assertEqual(copy_actions(script, CAPTAIN, FIRST), [])
        self.assertEqual(copy_actions(script, CAPTAIN, SECOND), [])
        self.assertEqual(copy_actions(script, FIRST, CAPTAIN), ONE_COPY)
        self.assertEqual(copy_actions(script, SECOND, CAPTAIN), ONE_COPY)
        self.assertEqual(
            door_policy.render_copy_script({**CONFIG, "captain_side": True}),
            door_policy.render_copy_script(CONFIG),
        )

    def test_reader_and_copier_mail_is_never_copied(self):
        for config in (CONFIG, {**CONFIG, "captain_side": False}):
            script = door_policy.render_copy_script(config)
            for other in EVERYONE:
                for sender, recipient in ((READER, other), (other, READER), (COPIER, other), (other, COPIER)):
                    with self.subTest(config=config, sender=sender, recipient=recipient):
                        self.assertNotIn(("copy", COPIER), copy_actions(script, sender, recipient))

    def test_reader_and_copier_stay_uncopied_even_if_a_pair_names_them(self):
        widened = (
            ("reader", "captain"),
            ("captain", "reader"),
            ("copier", "reader"),
            ("captain", "copier"),
            ("first_bot", "captain"),
        )
        with mock.patch.object(door_policy, "BOT_TO_CAPTAIN_PAIRS", widened):
            script = door_policy.render_copy_script(CONFIG)
        self.assertEqual(copy_actions(script, FIRST, CAPTAIN), ONE_COPY)
        for sender, recipient in ((READER, CAPTAIN), (CAPTAIN, READER), (COPIER, READER), (CAPTAIN, COPIER)):
            with self.subTest(sender=sender, recipient=recipient):
                self.assertEqual(copy_actions(script, sender, recipient), [])

    def test_copier_mail_goes_to_the_reader_only(self):
        script = door_policy.render_copy_script(CONFIG)
        for recipient in (FIRST, SECOND, CAPTAIN, COPIER, OUTSIDER):
            with self.subTest(recipient=recipient):
                self.assertEqual(copy_actions(script, COPIER, recipient), LOCKED)
        self.assertEqual(copy_actions(script, COPIER, READER), [])
        self.assertEqual(copy_actions(script, FIRST, OUTSIDER), [])
        self.assertEqual(copy_actions(script, READER, CAPTAIN), [])

    def test_v1_rules_come_first_byte_for_byte(self):
        script = door_policy.render_copy_script(CONFIG)
        self.assertEqual(script["name"], V2_NAME)
        self.assertIs(script["isActive"], True)
        require, rules = script["contents"].split("\n", 1)
        self.assertEqual(
            V1_REQUIRE,
            'require ["variables", "envelope", "reject", "relational", "comparator-i;ascii-numeric"];',
        )
        self.assertEqual(require, V2_REQUIRE)
        self.assertEqual(rules[: len(V1_RULES)], V1_RULES)
        self.assertEqual(rules[len(V1_RULES) : len(V1_RULES) + 2], "\n\n")
        self.assertNotRegex(copy_rules(script), r"\b(address|header|exists|body)\b")
        self.assertFalse(script["contents"].endswith("\n"))

    def test_every_name_comes_from_the_config(self):
        other = {
            "mail_domain": "example.com",
            "first_bot": "alba",
            "second_bot": "dale",
            "captain": "iris",
            "reader": "bot-b",
            "copier": "copy-desk",
        }
        script = door_policy.render_copy_script(other)
        for name in ("bot-a", "bot-c", "captain", "qd-copier", "example.test"):
            with self.subTest(name=name):
                self.assertNotIn(name, script["contents"])
        copier = [("copy", "copy-desk@example.com")]
        self.assertEqual(copy_actions(script, "alba@example.com", "iris@example.com"), copier)
        self.assertEqual(copy_actions(script, "dale@example.com", "iris@example.com"), copier)
        self.assertEqual(copy_actions(script, "iris@example.com", "alba@example.com"), copier)
        self.assertEqual(copy_actions(script, "iris@example.com", "dale@example.com"), copier)
        self.assertEqual(copy_actions(script, "copy-desk@example.com", "iris@example.com"), LOCKED)
        self.assertEqual(copy_actions(script, "copy-desk@example.com", "bot-b@example.com"), [])
        self.assertEqual(copy_actions(script, "bot-b@example.com", "iris@example.com"), [])

    def test_unsafe_copies_configs_are_refused(self):
        unsafe = [
            None,
            {key: value for key, value in CONFIG.items() if key != "reader"},
            {**CONFIG, "extra": "bot-d"},
            {**CONFIG, "reader": 'bot-c" { redirect "bot-d@example.test'},
            {**CONFIG, "copier": "${envelope.from}"},
            {**CONFIG, "second_bot": "Bot-B"},
            {**CONFIG, "mail_domain": "example..test"},
            {**CONFIG, "reader": "bot-a"},
            {**CONFIG, "copier": "captain"},
            {**CONFIG, "captain_side": "yes"},
            {**CONFIG, "captain_side": None},
        ]
        for config in unsafe:
            with self.subTest(config=config):
                with self.assertRaises(door_policy.PolicyError):
                    door_policy.render_copy_script(config)


class DoorCheckTests(unittest.TestCase):
    def assertAccepted(self, check, *arguments):
        try:
            check(*arguments)
        except door_policy.PolicyError as error:
            self.fail(f"refused: {error}")

    def test_no_copies_config_keeps_todays_door_check(self):
        policy = door_policy.load_policy(POLICY)
        self.assertNotIn("copies", policy)
        self.assertEqual(policy["senderPolicy"]["systemScript"]["name"], "quarterdeck-from-match-v1")
        self.assertEqual(
            policy["singletons"]["MtaStageData"],
            {"script": {"match": {}, "else": "'quarterdeck-from-match-v1'"}},
        )
        self.assertAccepted(door_policy.validate_policy, policy)
        self.assertAccepted(door_policy.verify_readback, policy, readback_for(policy))

        live_v2 = readback_for(policy)
        live_v2["SieveSystemScript"] = [{"id": "script-id", **door_policy.render_copy_script(
            {**CONFIG, "mail_domain": policy["mailDomain"]}
        )}]
        with self.assertRaisesRegex(door_policy.PolicyError, "readback SieveSystemScript"):
            door_policy.verify_readback(policy, live_v2)

        unsafe = v2_policy()
        del unsafe["copies"]
        with self.assertRaises(door_policy.PolicyError):
            door_policy.validate_policy(unsafe)

        unsafe = door_policy.load_policy(POLICY)
        unsafe["singletons"]["MtaStageData"] = {"script": {"match": {}, "else": f"'{V2_NAME}'"}}
        with self.assertRaisesRegex(door_policy.PolicyError, "singletons"):
            door_policy.validate_policy(unsafe)

    def test_copies_config_makes_the_door_check_expect_v2(self):
        policy = v2_policy()
        self.assertAccepted(door_policy.validate_policy, policy)
        calls = door_policy.build_management_calls(
            policy,
            current_listener_ids=[],
            current_event_ids=[],
            current_script_ids=["v1-script"],
            current_application_ids=["application-a"],
            domain_id="domain-1",
        )
        by_method = {method: arguments for method, arguments, _ in calls}
        self.assertEqual(
            by_method["x:MtaStageData/set"],
            {"update": {"singleton": {"script": {"match": {}, "else": f"'{V2_NAME}'"}}}},
        )
        script_set = by_method["x:SieveSystemScript/set"]
        self.assertEqual(script_set["destroy"], ["v1-script"])
        self.assertEqual(script_set["create"]["from-match"]["name"], V2_NAME)
        domain = policy["mailDomain"]
        self.assertEqual(
            copy_actions(script_set["create"]["from-match"], f"bot-a@{domain}", f"captain@{domain}"),
            [("copy", f"qd-copier@{domain}")],
        )
        self.assertAccepted(door_policy.verify_readback, policy, readback_for(policy))

        live_v1 = readback_for(policy)
        live_v1["SieveSystemScript"] = [{"id": "script-id", **V1}]
        with self.assertRaisesRegex(door_policy.PolicyError, "readback SieveSystemScript"):
            door_policy.verify_readback(policy, live_v1)
        live_v1 = readback_for(policy)
        live_v1["MtaStageData"] = {"script": {"match": {}, "else": "'quarterdeck-from-match-v1'"}}
        with self.assertRaisesRegex(door_policy.PolicyError, "readback MtaStageData"):
            door_policy.verify_readback(policy, live_v1)

        unsafe = v2_policy()
        unsafe["senderPolicy"] = {"systemScript": copy.deepcopy(V1)}
        with self.assertRaisesRegex(door_policy.PolicyError, "senderPolicy"):
            door_policy.validate_policy(unsafe)
        unsafe = v2_policy()
        unsafe["singletons"]["MtaStageData"] = {"script": {"match": {}, "else": "'quarterdeck-from-match-v1'"}}
        with self.assertRaisesRegex(door_policy.PolicyError, "singletons"):
            door_policy.validate_policy(unsafe)
        unsafe = v2_policy()
        unsafe["copies"]["mail_domain"] = "example.test"
        with self.assertRaises(door_policy.PolicyError):
            door_policy.validate_policy(unsafe)
        unsafe = v2_policy()
        unsafe["copies"]["captain_side"] = False
        with self.assertRaisesRegex(door_policy.PolicyError, "senderPolicy"):
            door_policy.validate_policy(unsafe)


if __name__ == "__main__":
    unittest.main(verbosity=2)
