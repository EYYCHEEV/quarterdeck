
import unittest
from pathlib import Path

from deployment import render


class DeploymentTests(unittest.TestCase):
    def test_real_units_separate_every_credential_and_bind_only_mail_network(self):
        files = render({"mail_address": "192.0.2.2", "mail_subnet": "192.0.2.0/24", "resolver": "192.0.2.53", "broker_uid": 23456, "port": 8877})
        self.assertIn("IPAddressAllow=192.0.2.0/24", files["qd-wake-intake.service.d/network.conf"])
        for name in ("qd-wake-intake.service", "qd-wake-sender@.service", "qd-wake-broker.service"):
            unit = files[name]
            self.assertIn("NoNewPrivileges=yes", unit)
            self.assertIn("ProtectSystem=strict", unit)
            self.assertIn("CapabilityBoundingSet=\n", unit)
            self.assertNotIn("User=root", unit)
            self.assertNotIn("ExecStartPre=+", unit)
        sender = files["qd-wake-sender@.service"]
        self.assertIn("User=qdw-%i", sender)
        self.assertIn("LoadCredential=outbound:/etc/quarterdeck/secrets/wake-sender/%i", sender)
        self.assertIn("RestrictAddressFamilies=AF_UNIX", sender)
        self.assertNotIn("LoadCredential", files["qd-wake-intake.service"])
        self.assertEqual(files["qd-wake-verify.service"].count("LoadCredential="), 2)


if __name__ == "__main__":
    unittest.main()
