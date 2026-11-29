import copy
import unittest

from runner.switch import SwitchOn


class Operations:
    def __init__(self, fail=None):
        self.config = {"unrelated": {"value": "keep"}}
        self.previous = copy.deepcopy(self.config)
        self.running = False
        self.fail = fail
        self.calls = []
        self.desired = {"enable": False, "events": {"message-ingest.ham": True}, "eventsPolicy": "include", "signatureKey": {"@type": "File", "filePath": "/standin/inbound"}, "url": "http://mail-network.invalid/wake", "discardAfter": 300000, "throttle": 1000, "timeout": 15000, "level": "info", "lossy": False, "allowInvalidCerts": False, "httpAuth": {"@type": "Unauthenticated"}, "httpHeaders": {}}

    def step(self, name):
        self.calls.append(name)
        if self.fail == name:
            self.fail = None
            raise OSError("placeholder-private-error")

    def snapshot(self):
        self.step("snapshot")
        return copy.deepcopy(self.config)

    def install_disabled(self):
        self.running = True
        self.step("install")

    def apply(self, value):
        self.config["wake"] = copy.deepcopy(value)
        self.step("apply")

    def readback(self):
        self.step("readback")
        value = copy.deepcopy(self.config.get("wake", {}))
        value["signatureKey"] = True if "signatureKey" in value else False
        return value

    def enable(self):
        self.config["wake"]["enable"] = True
        self.step("enable")

    def restart(self):
        self.step("restart")

    def health(self):
        self.step("health")
        return True

    def network(self):
        self.step("network")
        return True

    def disable_remove(self):
        self.config.pop("wake", None)
        self.step("remove")

    def restore(self, value):
        self.config = copy.deepcopy(value)
        self.step("restore")

    def stop(self):
        self.running = False
        self.step("stop")

    def verify_rollback(self, value):
        self.step("verify")
        return self.config == value and not self.running


class RunnerTests(unittest.TestCase):
    def test_every_failure_restores_old_configuration_and_retry_reaches_new(self):
        for step in ("install", "apply", "readback", "enable", "restart", "health", "network"):
            with self.subTest(step=step):
                operations = Operations(fail=step)
                runner = SwitchOn(operations, operations.desired)
                self.assertFalse(runner.run())
                self.assertEqual(operations.config, operations.previous)
                self.assertFalse(operations.running)
                self.assertTrue(runner.run())
                self.assertTrue(operations.config["wake"]["enable"])
                self.assertTrue(operations.running)


if __name__ == "__main__":
    unittest.main()
