from support import seed_ledger
import tempfile
import unittest
from pathlib import Path

from broker.ledger import Ledger
from broker.service import Broker
from common import Refused


class NetworkTests(unittest.TestCase):
    def test_identity_host_binding_precedes_dns_and_pins_checked_address(self):
        with tempfile.TemporaryDirectory(prefix="qd-wake-test-") as directory:
            calls = []
            answers = ["8.8.8.8"]
            def resolve(host):
                calls.append(("resolve", host))
                result = list(answers)
                answers[:] = ["127.0.0.1"]
                return result
            def dial(address):
                calls.append(("dial", str(address)))
                return "standin-connection"
            broker = Broker({"bot-a": {"host": "wake.example.invalid", "budget": "grok"}}, Ledger(seed_ledger(Path(directory) / "ledger"), clock=lambda: 1800000000), resolve, dial, identities={12345: "bot-a"}, log=lambda line: None)
            with self.assertRaises(Refused) as refused:
                broker.connect(12345, "another.example.invalid:443")
            self.assertEqual(refused.exception.category, "refused-host")
            self.assertEqual(calls, [])
            self.assertEqual(broker.connect(12345, "wake.example.invalid:443"), "standin-connection")
            self.assertEqual(calls, [("resolve", "wake.example.invalid"), ("dial", "8.8.8.8")])


if __name__ == "__main__":
    unittest.main()
