from runner.operations import Management
from management_support import ManagementFixture


class ManagementTests(ManagementFixture):
    def test_management_reaches_helper_loopback_with_basic_auth(self):
        api = Management(command=self.execute)
        self.assertEqual(api.objects(), {"one": {"id": "one", "enable": False, "signatureKey": True}})
        self.assertTrue(api.health())
        self.assertEqual(len(self.calls), 2)
        self.assertEqual([(item["method"], item["path"], item["auth_ok"]) for item in self.observed], [("POST", "/jmap/", True), ("GET", "/healthz/ready", True)])
        self.assertEqual(self.observed[0]["body"]["using"], ["urn:ietf:params:jmap:core", "urn:stalwart:jmap"])
