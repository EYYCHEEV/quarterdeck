from support import seed_ledger
import concurrent.futures
import json
import tempfile
import unittest
from pathlib import Path

from broker.ledger import Ledger
from common import Refused


class LedgerTests(unittest.TestCase):
    def test_concurrent_account_reservations_survive_restart(self):
        with tempfile.TemporaryDirectory(prefix="qd-wake-test-") as directory:
            path = Path(directory) / "ledger.json"
            now = [1800000000.0]
            ledger = Ledger(seed_ledger(path), clock=lambda: now[0])
            admitted = []
            for index in range(30):
                if index:
                    now[0] += 120
                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                    results = list(pool.map(lambda number: ledger.reserve("bot-" + str(number), "grok"), range(8)))
                admitted.extend(results)
            self.assertEqual(sum(admitted), 150)
            restarted = Ledger(seed_ledger(path), clock=lambda: now[0])
            self.assertFalse(restarted.reserve("another", "grok"))
            self.assertEqual(set(json.loads(path.read_text())), {"version", "blocked_until", "attempts"})


if __name__ == "__main__":
    unittest.main()
