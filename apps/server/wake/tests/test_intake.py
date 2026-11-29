from support import seed_queue
import base64
import hashlib
import hmac
import json
import tempfile
import unittest
from pathlib import Path

from verify.service import Verifier as Intake


class IntakeTests(unittest.TestCase):
    def test_signed_delivery_emits_only_known_recipient_once(self):
        with tempfile.TemporaryDirectory(prefix="qd-wake-test-") as directory:
            now = 1800000000
            key = b"placeholder-inbound-test-only"
            raw = json.dumps({"events": [{"id": "event-1", "createdAt": "2027-01-15T08:00:00Z", "type": "message-ingest.ham", "data": {"to": "bot-a@example.invalid", "subject": "forbidden-payload"}}]}).encode()
            document = json.loads(raw)
            from datetime import datetime, timezone
            document["events"][0]["createdAt"] = datetime.fromtimestamp(now, timezone.utc).isoformat().replace("+00:00", "Z")
            raw = json.dumps(document).encode()
            signature = base64.b64encode(hmac.digest(key, raw, "sha256")).decode()
            intake = Intake(seed_queue(Path(directory) / "queue.sqlite"), key, {"bot-a@example.invalid": "bot-a"}, clock=lambda: now)
            self.assertEqual(intake.receive(raw, signature), 204)
            first = intake.take()
            self.assertEqual(first.bot, "bot-a")
            self.assertEqual(set(first.as_dict()), {"op", "id", "at"})
            self.assertNotIn("forbidden-payload", repr(first.as_dict()))
            self.assertEqual(intake.receive(raw, signature), 204)
            self.assertIsNone(intake.take())


if __name__ == "__main__":
    unittest.main()
