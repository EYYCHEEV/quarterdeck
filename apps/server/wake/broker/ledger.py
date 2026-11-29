import fcntl
import math
import json
import os
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from durable import recover
from common import ACCOUNT_LIMIT, BOT_LIMIT, HOUR, SPACING, Refused, bot_name, emit, json_object


class Ledger:
    def __init__(self, path, clock=time.time, log=print, notify=None):
        self.path = Path(path)
        self.clock = clock
        self.log = log
        self.notify = notify
        self.thread_lock = threading.RLock()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.locked():
            try:
                self.read()
            except (OSError, ValueError, TypeError, Refused):
                self.reset()

    @contextmanager
    def locked(self):
        with self.thread_lock:
            descriptor = os.open(str(self.path) + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                info = os.fstat(descriptor)
                if info.st_uid != os.geteuid() or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                    raise Refused("refused-budget")
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                yield
            finally:
                os.close(descriptor)

    def read(self):
        descriptor = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            info = os.fstat(descriptor)
            if info.st_uid != os.geteuid() or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 1048576:
                raise Refused("refused-budget")
            with os.fdopen(descriptor, "rb", closefd=False) as source:
                raw = source.read(1048577)
        finally:
            os.close(descriptor)
        value = json_object(raw)
        if not isinstance(value, dict) or set(value) != {"version", "blocked_until", "attempts"} or value["version"] != 1:
            raise ValueError
        blocked = value["blocked_until"]
        if not isinstance(blocked, (int, float)) or not math.isfinite(blocked) or not isinstance(value["attempts"], list):
            raise ValueError
        for entry in value["attempts"]:
            if not isinstance(entry, dict) or set(entry) != {"bot", "budget", "at"}:
                raise ValueError
            bot_name(entry["bot"])
            if entry["budget"] not in {"grok", "other"} or not isinstance(entry["at"], (int, float)) or not math.isfinite(entry["at"]):
                raise ValueError
        return value

    def write(self, value):
        import json
        temporary = self.path.with_name(self.path.name + ".new-" + uuid.uuid4().hex)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(descriptor, "wb", closefd=False) as destination:
                destination.write(json.dumps(value, separators=(",", ":"), allow_nan=False).encode())
                destination.flush()
                os.fsync(descriptor)
            if self.path.is_symlink():
                raise Refused("refused-budget")
            os.replace(temporary, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            os.close(descriptor)

    def reset(self):
        value = {"version": 1, "blocked_until": self.clock() + HOUR, "attempts": []}
        recover(self.path, lambda temporary: temporary.write_bytes(json.dumps(value, separators=(",", ":")).encode()))
        emit("all", "ledger-reset", failure=True, output=self.log)
        if self.notify:
            self.notify("all", "ledger-reset")

    def reserve(self, bot, budget):
        bot_name(bot)
        if budget not in {"grok", "other"}:
            raise Refused("refused-budget")
        with self.locked():
            try:
                value = self.read()
            except (OSError, ValueError, TypeError, Refused):
                self.reset()
                return False
            now = self.clock()
            attempts = [entry for entry in value["attempts"] if entry["at"] > now - HOUR]
            bot_attempts = [entry["at"] for entry in attempts if entry["bot"] == bot]
            if now < value["blocked_until"] or len(bot_attempts) >= BOT_LIMIT or bot_attempts and now - max(bot_attempts) < SPACING:
                return False
            if budget == "grok" and sum(entry["budget"] == "grok" for entry in attempts) >= ACCOUNT_LIMIT:
                return False
            attempts.append({"bot": bot, "budget": budget, "at": now})
            self.write({"version": 1, "blocked_until": value["blocked_until"], "attempts": attempts})
            return True
