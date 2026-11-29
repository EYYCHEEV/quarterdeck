import base64
import fcntl
import json
import os
import stat
import sys
import secrets
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import common
from common import Refused, bot_name, emit, endpoint, json_object

ROOT_UID = 0
MAX_BODY = 16384
COPY_LIMIT = 4096
INTAKE = ("etc", "quarterdeck", "secrets", "wake-intake")
MAIL = ("etc", "quarterdeck", "secrets", "wake-mail")
INTENT = "inbound.intent"
LEFTOVERS = (".old-", ".new-", ".failed-")


class Failure(Exception):
    def __init__(self, category):
        self.category = category
        super().__init__(category)


def source(raw):
    try:
        value = json_object(raw)
        if not isinstance(value, dict) or set(value) != {"url", "style", "key"} or value["style"] != "bearer":
            raise ValueError
        key = value["key"]
        if not isinstance(key, str) or not 1 <= len(key) <= 4096 or key.startswith("op://") or any(not 33 <= ord(character) <= 126 for character in key):
            raise ValueError
    except (ValueError, TypeError, RecursionError):
        raise Failure("invalid-body") from None
    return value, endpoint(value["url"])


class Store:
    def __init__(self, root, create=False, owner=None):
        self.root = Path(root)
        self.owner = ROOT_UID if owner is None else owner
        if create:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(descriptor)
            if info.st_uid != self.owner or info.st_mode & 0o022:
                raise Failure("permissions")
        finally:
            os.close(descriptor)

    @contextmanager
    def directory(self, parts, create=False):
        descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in parts:
                made = False
                if create:
                    try:
                        os.mkdir(part, 0o700, dir_fd=descriptor)
                        made = True
                    except FileExistsError:
                        pass
                try:
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
                except FileNotFoundError:
                    if create:
                        raise
                    yield None
                    return
                shared = part == "wake-mail"
                if made and shared:
                    os.fchown(child, -1, common.MAIL_GID)
                    os.fchmod(child, 0o750)
                info = os.fstat(child)
                if info.st_uid != self.owner or (info.st_mode & 0o022 if part == "etc" else stat.S_IMODE(info.st_mode) != (0o750 if shared else 0o700)) or (shared and info.st_gid != common.MAIL_GID):
                    os.close(child)
                    raise Failure("permissions")
                os.close(descriptor)
                descriptor = child
            yield descriptor
        finally:
            os.close(descriptor)

    def metadata(self, directory, name, shape=None):
        if directory is None:
            return None
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise Failure("refused-path")
        mode, group = (0o600, None) if shape is None else shape
        if info.st_uid != self.owner or stat.S_IMODE(info.st_mode) != mode or (group is not None and info.st_gid != group):
            raise Failure("permissions")
        return info

    @contextmanager
    def locked(self, create=True):
        with self.directory(("etc", "quarterdeck", "wake"), create) as directory:
            descriptor = None
            try:
                if directory is not None:
                    flags = os.O_RDWR | os.O_CREAT if create else os.O_RDONLY
                    try:
                        descriptor = os.open(".key-entry.lock", flags | os.O_NOFOLLOW, 0o600, dir_fd=directory)
                    except FileNotFoundError:
                        if create:
                            raise
                    if descriptor is not None:
                        info = os.fstat(descriptor)
                        if not stat.S_ISREG(info.st_mode) or info.st_uid != self.owner or stat.S_IMODE(info.st_mode) != 0o600:
                            raise Failure("permissions")
                        fcntl.flock(descriptor, fcntl.LOCK_EX if create else fcntl.LOCK_SH)
                yield
            finally:
                if descriptor is not None:
                    os.close(descriptor)

    def hosts(self, directory):
        if self.metadata(directory, "hosts") is None:
            return {}
        descriptor = os.open("hosts", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
        try:
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                raw = stream.read(1048577)
        finally:
            os.close(descriptor)
        try:
            if len(raw) > 1048576:
                raise ValueError
            value = json_object(raw)
            if not isinstance(value, dict):
                raise ValueError
            for bot, row in value.items():
                bot_name(bot)
                if not isinstance(row, dict) or set(row) != {"host", "budget"} or row["budget"] not in {"grok", "other"} or endpoint("https://" + row["host"]).host != row["host"]:
                    raise ValueError
            return value
        except (ValueError, TypeError, Refused, RecursionError):
            raise Failure("invalid-state") from None

    @staticmethod
    def stage(directory, raw, shape=None):
        name = ".new-" + uuid.uuid4().hex
        descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            os.fchmod(descriptor, 0o600)
            if shape is not None:
                os.fchown(descriptor, -1, shape[1])
                os.fchmod(descriptor, shape[0])
            with os.fdopen(descriptor, "wb", closefd=False) as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return name

    def replace(self, entries):
        staged = []
        for directory, name, raw, *shape in entries:
            shape = shape[0] if shape else None
            previous = None
            exists = self.metadata(directory, name, shape) is not None
            temporary = self.stage(directory, raw, shape)
            if exists:
                previous = ".old-" + uuid.uuid4().hex
                os.link(name, previous, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                os.fsync(directory)
            staged.append((directory, name, temporary, previous, shape))
        committed = []
        try:
            for directory, name, temporary, previous, shape in staged:
                committed.append((directory, name, previous, shape))
                os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
                os.fsync(directory)
        except Exception:
            try:
                for directory, name, previous, shape in reversed(committed):
                    if previous is None:
                        if self.metadata(directory, name, shape) is None:
                            continue
                        os.replace(name, ".failed-" + uuid.uuid4().hex, src_dir_fd=directory, dst_dir_fd=directory)
                    else:
                        os.replace(previous, name, src_dir_fd=directory, dst_dir_fd=directory)
                    os.fsync(directory)
            except Exception:
                raise Failure("rollback") from None
            raise Failure("io") from None

    def set(self, bot, value, target):
        with self.locked(), self.directory(("etc", "quarterdeck", "secrets", "wake-sender"), True) as sender, self.directory(("etc", "quarterdeck", "wake"), True) as broker:
            hosts = self.hosts(broker)
            hosts[bot] = {"host": target.host, "budget": "grok"}
            self.replace(((sender, bot, json.dumps(value, separators=(",", ":")).encode("ascii")), (broker, "hosts", json.dumps(hosts, separators=(",", ":")).encode("ascii"))))

    @staticmethod
    def describe(label, info, host=None):
        value = label + (" present=no owner=- mode=-" if info is None else f" present=yes owner={info.st_uid} mode={stat.S_IMODE(info.st_mode):04o}")
        return value if host is None else value + " host=" + host

    def copy(self, directory, name, shape=None):
        if self.metadata(directory, name, shape) is None:
            return None
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
        try:
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                return stream.read(COPY_LIMIT + 1)
        finally:
            os.close(descriptor)

    def same(self, intake, mail):
        first = self.copy(intake, "inbound")
        second = self.copy(mail, "inbound", (0o440, common.MAIL_GID))
        return first is not None and second is not None and len(first) <= COPY_LIMIT and secrets.compare_digest(first, second)

    @staticmethod
    def discard(intake):
        try:
            os.unlink(INTENT, dir_fd=intake)
        except FileNotFoundError:
            return
        os.fsync(intake)

    @staticmethod
    def sweep(*directories):
        for directory in directories:
            for name in os.listdir(directory):
                if name.startswith(LEFTOVERS):
                    try:
                        os.unlink(name, dir_fd=directory)
                    except FileNotFoundError:
                        pass
            os.fsync(directory)

    def clean_leftovers(self):
        with self.locked(), self.directory(INTAKE) as intake, self.directory(MAIL) as mail:
            if intake is not None and mail is not None:
                self.sweep(intake, mail)

    def keycheck(self):
        try:
            with self.locked(False), self.directory(INTAKE) as intake, self.directory(MAIL) as mail:
                return self.metadata(intake, INTENT) is None and self.same(intake, mail)
        except (Failure, OSError):
            return False

    def inbound(self, replace=False):
        shape = (0o440, common.MAIL_GID)
        with self.locked(), self.directory(INTAKE, True) as intake, self.directory(MAIL, True) as mail:
            if self.metadata(intake, "inbound") is not None and not replace:
                raise Failure("exists")
            self.metadata(mail, "inbound", shape)
            self.metadata(intake, INTENT)
            raw = base64.b64encode(secrets.token_bytes(32))
            self.replace(((intake, INTENT, str(time.time_ns()).encode("ascii") + b"\n"),))
            try:
                self.replace(((intake, "inbound", raw), (mail, "inbound", raw, shape)))
            except Failure as error:
                if self.same(intake, mail):
                    self.discard(intake)
                if error.category != "rollback":
                    self.sweep(intake, mail)
                raise
            self.discard(intake)
            if not self.same(intake, mail):
                raise Failure("io")
            self.sweep(intake, mail)

    def status(self):
        rows = []
        with self.locked(False), self.directory(("etc", "quarterdeck", "wake")) as broker, self.directory(("etc", "quarterdeck", "secrets", "wake-sender")) as sender, self.directory(INTAKE) as intake, self.directory(MAIL) as mail:
            hosts = self.hosts(broker)
            rows.append(self.describe("hosts", self.metadata(broker, "hosts")))
            rows.append(self.describe("inbound", self.metadata(intake, "inbound")))
            info = self.metadata(mail, "inbound", (0o440, common.MAIL_GID))
            rows.append(self.describe("inbound-mail", info) + ("" if info is None else f" group={info.st_gid}"))
            names = set(hosts)
            if sender is not None:
                names.update(name for name in os.listdir(sender) if not name.startswith("."))
            for bot in sorted(names):
                bot_name(bot)
                rows.append(self.describe("bot=" + bot, self.metadata(sender, bot), hosts.get(bot, {}).get("host", "-")))
        return rows


def main(argv=None, stdin=None, root=Path("/")):
    argv = sys.argv[1:] if argv is None else argv
    try:
        if os.geteuid() != ROOT_UID:
            raise Failure("permissions")
        if len(argv) == 2 and argv[0] == "set":
            bot = bot_name(argv[1])
            stream = sys.stdin.buffer if stdin is None else stdin
            raw = stream.read(MAX_BODY + 1)
            if not isinstance(raw, bytes) or len(raw) > MAX_BODY:
                raise Failure("invalid-body")
            value, target = source(raw)
            Store(root, True).set(bot, value, target)
            print(target.host)
        elif argv in (["inbound"], ["inbound", "--replace"]):
            Store(root, True).inbound(replace=len(argv) == 2)
            print("inbound present=yes")
        elif argv == ["status"]:
            for row in Store(root).status():
                print(row)
        elif argv == ["keycheck"]:
            try:
                paired = Store(root).keycheck()
            except (Failure, OSError):
                paired = False
            if not paired:
                emit("all", "wake-key-mismatch", failure=True)
                return 1
            try:
                Store(root).clean_leftovers()
            except (Failure, OSError):
                emit("all", "wake-key-leftover", failure=True)
                return 1
            print("keycheck ok")
        else:
            raise Failure("usage")
        return 0
    except Failure as error:
        print("class=" + error.category)
        return 1
    except Refused:
        print("class=refused-url")
        return 1
    except Exception:
        print("class=io")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
