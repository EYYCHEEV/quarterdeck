import pathlib
import unittest

import agent_fuzzer

REPRODUCER = pathlib.Path(__file__).with_name("expectation_media_get_e6e0898e.json")


class ExpectationMediaGetE6e0898eRegression(unittest.TestCase):
    def test_minimized_reproducer_holds_every_invariant(self) -> None:
        self.assertEqual(agent_fuzzer.replay_reproducer(REPRODUCER), [])


if __name__ == "__main__":
    unittest.main()
