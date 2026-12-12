import pathlib
import unittest

import agent_fuzzer

REPRODUCER = pathlib.Path(__file__).with_name("expectation_uplink_deliver_7a8ea5cd.json")


class ExpectationUplinkDeliver7a8ea5cdRegressionTest(unittest.TestCase):
    def test_minimized_reproducer_holds_every_invariant(self) -> None:
        self.assertEqual(agent_fuzzer.replay_reproducer(REPRODUCER), [])


if __name__ == "__main__":
    unittest.main()
