import json
import os
import uuid
from pathlib import Path

from common import Refused, bot_name, emit
from notice import Limiter

SOURCE_CLASSES = {"wake-verify": frozenset({"failing", "recovered"}), "wake-broker": frozenset({"refused-budget", "ledger-reset"})}


class Outbox:
    def __init__(self, path=None, source="wake-verify", clock=None):
        if source not in {"wake-verify", "wake-broker"}:
            raise Refused("4xx")
        self.source = source
        self.path = Path(path) if path is not None else Path("/var/spool/qd-notify") / source
        self.limiter = Limiter() if clock is None else Limiter(clock)

    def tick(self):
        self.limiter.tick(lambda n: self.record("all", "suppressed", n))

    def write(self, bot, category):
        if bot != "all":
            bot_name(bot)
        if category not in SOURCE_CLASSES[self.source]:
            raise Refused("4xx")
        try:
            return self.limiter.send((bot, category), lambda: self.record(bot, category), lambda n: self.record("all", "suppressed", n))
        except OSError:
            emit("all", "spool-unavailable", failure=True)
            return False

    def record(self, bot, category, count=None):
        value = {"v": 1, "source": "wake", "bot": bot, "class": category}
        if count is not None:
            value["n"] = count
        raw = json.dumps(value, separators=(",", ":")).encode("ascii")
        if len(raw) > 256:
            raise Refused("4xx")
        parent = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        temporary = destination = None
        try:
            temporary = os.open("tmp", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            destination = os.open("new", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            name = uuid.uuid4().hex
            descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640, dir_fd=temporary)
            try:
                os.fchmod(descriptor, 0o640)
                with os.fdopen(descriptor, "wb", closefd=False) as output:
                    output.write(raw)
                    output.flush()
                    os.fsync(descriptor)
                os.rename(name, name, src_dir_fd=temporary, dst_dir_fd=destination)
                os.fsync(destination)
                os.fsync(temporary)
            finally:
                os.close(descriptor)
        finally:
            if destination is not None:
                os.close(destination)
            if temporary is not None:
                os.close(temporary)
            os.close(parent)


def flush_reports(intake, outbox):
    outbox.tick()
    for report in intake.reports():
        outbox.write(report["bot"], "recovered" if report["recovered"] else "failing")
        intake.acknowledge_report(report["id"])
