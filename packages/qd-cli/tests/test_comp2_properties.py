import importlib
import importlib.util
import os
import pathlib
import sys
import unittest

sys.path[:0] = [str(pathlib.Path(__file__).resolve().parent), str(pathlib.Path(__file__).resolve().parents[1])]

REQUIRE_ENV = "QD_REQUIRE_HYPOTHESIS"
RUN_LINE = "uvx --with hypothesis==6.170.36 python3 -B -m unittest packages/qd-cli/tests/test_comp2_properties.py -v"


class HypothesisMissingTest(unittest.TestCase):
    def test_property_tests_need_hypothesis(self) -> None:
        if os.environ.get(REQUIRE_ENV) == "1":
            self.fail(f"hypothesis is not importable; run: {RUN_LINE}")
        self.skipTest(f"hypothesis is not importable; run: {RUN_LINE}")


def load_tests(loader: unittest.TestLoader, _standard: unittest.TestSuite, _pattern: str | None) -> unittest.TestSuite:
    if importlib.util.find_spec("hypothesis") is None:
        return loader.loadTestsFromTestCase(HypothesisMissingTest)
    return loader.loadTestsFromModule(importlib.import_module("comp2_property_cases"))


if __name__ == "__main__":
    unittest.main()
