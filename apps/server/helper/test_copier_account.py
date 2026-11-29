import copy
import io
import json
import tempfile
import unittest
from pathlib import Path

import stalwart_admin
import write_registry
from test_stalwart_admin import FakeTransport


DOMAIN = "quarterdeck.example"
ACTIVE_SET = [
    "authenticate",
    "emailReceive",
    "emailSend",
    "jmapEmailCreate",
    "jmapEmailGet",
    "jmapEmailQuery",
    "jmapEmailSubmissionCreate",
    "jmapEmailUpdate",
    "jmapIdentityGet",
    "jmapMailboxGet",
]
COPIER_SET = sorted([*ACTIVE_SET, "jmapEmailDestroy"])


def enabled(value):
    return sorted(name for name, on in value.items() if on is True)


def seeded(name):
    transport = FakeTransport()
    transport.accounts["account-x"] = {
        "id": "account-x",
        "name": name,
        "roles": {"@type": "User"},
        "permissions": copy.deepcopy(stalwart_admin.EMPTY_PERMISSIONS),
        "quotas": copy.deepcopy(stalwart_admin.ACCOUNT_QUOTAS),
        "encryptionAtRest": {"@type": "Disabled"},
    }
    transport.keys["key-x"] = {
        "id": "key-x",
        "accountId": "account-x",
        "description": "Quarterdeck restricted bot credential",
        "permissions": copy.deepcopy(stalwart_admin.EMPTY_KEY_PERMISSIONS),
        "allowedIps": {},
    }
    return transport


class CopierAccountTests(unittest.TestCase):
    def granted(self, call):
        try:
            call()
        except stalwart_admin.AdminRefused:
            self.fail("the helper refused a grant it must make")

    def test_the_copier_account_gets_the_active_set_plus_email_destroy(self):
        transport = FakeTransport()
        admin = stalwart_admin.StalwartAdmin(transport, DOMAIN)
        account_id = admin.create_copier_account()
        key_id, token = admin.create_key(account_id)
        token.clear()
        self.assertEqual(transport.accounts[account_id]["name"], "qd-copier")
        self.granted(lambda: admin.verify_account(account_id, "qd-copier", False))
        self.granted(lambda: admin.activate_copier(account_id, key_id))
        self.assertEqual(enabled(transport.accounts[account_id]["permissions"]["enabledPermissions"]), COPIER_SET)
        self.assertEqual(transport.accounts[account_id]["permissions"]["disabledPermissions"], {})
        self.assertEqual(enabled(transport.keys[key_id]["permissions"]["permissions"]), COPIER_SET)
        self.granted(lambda: admin.verify_account(account_id, "qd-copier", True))
        self.granted(lambda: admin.verify_copier_key(account_id, key_id))
        with self.assertRaises(stalwart_admin.AdminRefused):
            admin.verify_key(account_id, key_id, True)

    def test_every_other_account_keeps_todays_set(self):
        transport = FakeTransport()
        admin = stalwart_admin.StalwartAdmin(transport, DOMAIN)
        account_id = admin.create_account("bot-a")
        key_id, token = admin.create_key(account_id)
        token.clear()
        self.granted(lambda: admin.activate_account(account_id))
        self.granted(lambda: admin.activate_key(account_id, key_id))
        self.assertEqual(enabled(transport.accounts[account_id]["permissions"]["enabledPermissions"]), ACTIVE_SET)
        self.assertEqual(enabled(transport.keys[key_id]["permissions"]["permissions"]), ACTIVE_SET)
        self.granted(lambda: admin.verify_account(account_id, "bot-a", True))
        self.granted(lambda: admin.verify_key(account_id, key_id, True))
        transport.accounts[account_id]["permissions"]["enabledPermissions"]["jmapEmailDestroy"] = True
        with self.assertRaises(stalwart_admin.AdminRefused):
            admin.verify_account(account_id, "bot-a", True)
        with self.assertRaises(stalwart_admin.AdminRefused):
            admin.verify_copier_key(account_id, key_id)

    def test_granting_destroy_to_any_account_but_the_copier_is_refused(self):
        for name in ("bot-a", "qd-copier2", "copier", "account-user"):
            with self.subTest(name=name):
                transport = seeded(name)
                before = copy.deepcopy((transport.accounts, transport.keys))
                admin = stalwart_admin.StalwartAdmin(transport, DOMAIN)
                with self.assertRaises(stalwart_admin.AdminRefused):
                    admin.activate_copier("account-x", "key-x")
                self.assertEqual((transport.accounts, transport.keys), before)
                self.assertEqual([call for call in transport.calls if call[0].endswith("/set")], [])

    def test_no_bot_can_take_the_copier_name(self):
        transport = FakeTransport()
        admin = stalwart_admin.StalwartAdmin(transport, DOMAIN)
        with self.assertRaises(stalwart_admin.AdminRefused):
            admin.create_account("qd-copier")
        self.assertEqual(transport.accounts, {})
        self.assertEqual([call for call in transport.calls if call[0] == "x:Account/set"], [])
        self.assertTrue(stalwart_admin.is_bot_name("bot-a"))
        self.assertFalse(stalwart_admin.is_bot_name("qd-copier"))

    def test_the_project_registry_never_names_the_copier(self):
        document = {
            "format": 1,
            "steward": "bot-a",
            "captain": "account-user",
            "projects": {"Project A": "bot-b"},
        }
        for unsafe in (
            document | {"steward": "qd-copier"},
            document | {"captain": "qd-copier"},
            document | {"projects": {"Project A": "bot-b", "Project C": "qd-copier"}},
        ):
            with self.subTest(document=unsafe):
                with tempfile.TemporaryDirectory() as folder:
                    base = Path(folder)
                    base.chmod(0o700)
                    target = base / "project-registry.json"
                    stdout, stderr = io.StringIO(), io.StringIO()
                    status = write_registry.run(
                        target_path=target,
                        stdin=io.BytesIO(json.dumps(unsafe).encode("utf-8")),
                        stdout=stdout,
                        stderr=stderr,
                    )
                    self.assertEqual(
                        (status, stdout.getvalue(), stderr.getvalue()),
                        (2, "", "REGISTRY_WRITE_REFUSED\n"),
                    )
                    self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
