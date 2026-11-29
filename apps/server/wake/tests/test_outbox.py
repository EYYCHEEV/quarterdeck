
import json
import tempfile
import unittest
from pathlib import Path

from outbox import Outbox


class OutboxTests(unittest.TestCase):
    def test_fixed_atomic_record_is_readable_by_standin_consumer(self):
        with tempfile.TemporaryDirectory(prefix="qd-wake-test-") as directory:
            path = Path(directory)
            (path / "tmp").mkdir()
            (path / "new").mkdir()
            outbox = Outbox(path)
            outbox.write("bot-a", "failing")
            records = list((path / "new").iterdir())
            self.assertEqual(len(records), 1)
            raw = records[0].read_bytes()
            self.assertLessEqual(len(raw), 256)
            self.assertEqual(json.loads(raw), {"v": 1, "source": "wake", "bot": "bot-a", "class": "failing"})
            self.assertEqual(list((path / "tmp").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
