import copy

from common import Refused
from runner.errors import UnresolvedManagement


class SwitchOn:
    def __init__(self, operations, desired):
        self.operations = operations
        if desired.get("enable") is not False or desired.get("events") != {"message-ingest.ham": True} or desired.get("eventsPolicy") != "include" or desired.get("discardAfter") != 300000:
            raise Refused("4xx")
        reference = desired.get("signatureKey")
        if not isinstance(reference, dict) or set(reference) != {"@type", "filePath"} or reference["@type"] != "File" or not reference["filePath"].startswith("/"):
            raise Refused("4xx")
        self.desired = copy.deepcopy(desired)
        self.previous = None
        self.rollback_ok = None
        self.management_state = None
        self.enable_attempted = None

    def matches(self, value, enabled=False):
        if not isinstance(value, dict):
            return False
        expected = {name: item for name, item in self.desired.items() if name != "signatureKey"}
        expected["signatureKey"] = True
        expected["enable"] = enabled
        return value == expected

    def run(self):
        self.enable_attempted = False
        try:
            self.previous = self.operations.snapshot()
        except UnresolvedManagement as failure:
            self.management_state = failure.state
            self.rollback_ok = False
            return False
        except Exception:
            return False
        try:
            self.operations.install_disabled()
            self.operations.apply(self.desired)
            if not self.matches(self.operations.readback()):
                raise Refused("4xx")
            self.enable_attempted = True
            self.operations.enable()
            if not self.matches(self.operations.readback(), enabled=True):
                raise Refused("4xx")
            self.operations.restart()
            if self.operations.health() is not True or self.operations.network() is not True:
                raise Refused("4xx")
            self.rollback_ok = None
            return True
        except UnresolvedManagement as failure:
            self.management_state = failure.state
            self.rollback_ok = False
            return False
        except Exception:
            self.rollback()
            return False

    def rollback(self):
        if self.previous is None:
            self.rollback_ok = False
            return False
        failures = []
        steps = [self.operations.disable_remove, lambda: self.operations.restore(self.previous)]
        if self.enable_attempted is not False:
            steps.append(self.operations.restart)
        steps.append(self.operations.stop)
        for operation in steps:
            try:
                operation()
            except UnresolvedManagement as failure:
                self.management_state = failure.state
                self.rollback_ok = False
                return False
            except Exception:
                failures.append(True)
        try:
            verified = self.operations.verify_rollback(self.previous) is True
        except UnresolvedManagement as failure:
            self.management_state = failure.state
            verified = False
        except Exception:
            verified = False
        self.rollback_ok = verified and not failures
        return self.rollback_ok
