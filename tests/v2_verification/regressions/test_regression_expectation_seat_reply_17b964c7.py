import pathlib
import unittest

import agent_fuzzer

REPRODUCER = pathlib.Path(__file__).with_name("expectation_seat_reply_17b964c7.json")


class ExpectationSeatReply17b964c7RegressionTest(unittest.TestCase):
    def test_minimized_reproducer_holds_every_invariant(self) -> None:
        self.assertEqual(agent_fuzzer.replay_reproducer(REPRODUCER), [])


if __name__ == "__main__":
    unittest.main()
