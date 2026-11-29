import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

from test_integration import IntegrationAcceptance


def main():
    case = IntegrationAcceptance("test_complete_standin_flow_through_real_unix_sockets")
    result = unittest.TestResult()
    case.run(result)
    if not result.wasSuccessful():
        print("QD_WAKE_FAIL bot=all class=4xx")
        return 1
    sys.stdout.write(case.captured_logs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
