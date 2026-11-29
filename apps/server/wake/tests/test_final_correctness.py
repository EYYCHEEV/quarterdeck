import copy
import socket
from unittest.mock import patch

from common import Refused
from intake.service import Server
from runner.operations import LocalOperations
from runner.switch import SwitchOn
from support import SafeTest
from test_runner import Operations
from test_runner_acceptance import Api, Host
import test_runner_acceptance


class FinalCorrectness(SafeTest):
    def config(self):
        return test_runner_acceptance.RunnerAcceptance.config(self)

    def test_manual_rollback_requires_persisted_owned_object_not_just_matching_url(self):
        api = Api()
        operations = LocalOperations(self.config(), api, root=self.directory, command=Host())
        with self.assertRaises(Refused):
            operations.load_owned()
        desired = Operations().desired
        desired["url"] = self.config()["intake_url"]
        runner = SwitchOn(operations, desired)
        self.assertTrue(runner.run())
        self.assertEqual(operations.load_owned(), "new")
        api.values["foreign"] = dict(api.values["new"], id="foreign")
        restarted = LocalOperations(self.config(), api, root=self.directory, command=Host())
        identity = restarted.load_owned()
        current = api.objects()
        previous = {key: value for key, value in current.items() if key != identity}
        restarted.previous = previous
        restarted.created = identity
        restarted.disable_remove()
        self.assertIn("foreign", api.values)
        self.assertNotIn("new", api.values)
        self.assertEqual(api.objects(), previous)

    def test_wrong_intake_destination_is_refused_before_any_process(self):
        config = self.config()
        config["intake_url"] = "http://outside.example.invalid/wake"
        host = Host()
        with self.assertRaises(Refused):
            LocalOperations(config, Api(), root=self.directory, command=host)
        self.assertEqual(host.calls, [])

    def test_intake_numeric_family_matches_the_bound_address(self):
        for address, family in (("192.0.2.2", socket.AF_INET), ("2001:db8::2", socket.AF_INET6)):
            seen = []
            def base(instance, location, handler):
                seen.append(instance.address_family)
            with patch("http.server.ThreadingHTTPServer.__init__", base):
                Server((address, 8877), object)
            self.assertEqual(seen, [family])
