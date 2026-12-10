import contextlib
import fcntl
import json
import os
import pathlib
import secrets
import stat
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass

from qd_cli.contracts import ID_PATTERN, canonical_json
from qd_cli.envelope import Envelope, parse_envelope
from qd_cli.procinfo import Owner

DIR_MODE = 0o700
FILE_MODE = 0o600
SEATS_DIR_ENV = "QD_SEATS_DIR"
SEAT_DIR_ENV = "QD_SEAT_DIR"
SEAT_ENV = "QD_SEAT"
LOCK_NAME = "waiter.lock"
MUTEX_POLL_S = 0.005
PUBLISH_SUFFIX = ".json"
TMP_PREFIX = ".tmp-"
STOP_PREFIX = ".stop-"
SEAT_BUSY = "the seat directory is busy"


class SeatError(Exception):
    pass


class SeatBusyError(SeatError):
    pass


FaultHook = Callable[[str], None]


def no_fault(_name: str) -> None:
    return None


@dataclass(frozen=True)
class LockMeta:
    gen: int
    pid: int
    start_time: str


@dataclass(frozen=True)
class LockProbe:
    held: bool
    meta: LockMeta | None


@dataclass(frozen=True)
class Grace:
    until_unix: int
    reason: str


@dataclass(frozen=True)
class Published:
    path: pathlib.Path
    envelope: Envelope


@dataclass(frozen=True)
class DirView:
    items: tuple[Published, ...]
    shadowed: tuple[Published, ...]
    invalid: int


@dataclass(frozen=True)
class PendingStop:
    name: str
    gen: int
    turn_id: str
    reason: str
    transcript: str


def default_seats_root(env: Mapping[str, str]) -> pathlib.Path:
    configured = env.get(SEATS_DIR_ENV, "")
    if configured:
        return pathlib.Path(configured)
    return pathlib.Path(env.get("HOME", "") or pathlib.Path.home()) / ".quarterdeck" / "seats"


def resolve_seat_path(env: Mapping[str, str], seat_id: str | None, seat_dir: str | None) -> tuple[pathlib.Path, str]:
    direct = seat_dir or env.get(SEAT_DIR_ENV, "")
    name = seat_id or env.get(SEAT_ENV, "")
    if direct:
        path = pathlib.Path(direct)
        name = name or path.name
    elif name:
        path = default_seats_root(env) / name
    else:
        raise SeatError("no seat: pass --seat or --seat-dir, or set QD_SEAT or QD_SEAT_DIR")
    if not ID_PATTERN.fullmatch(name):
        raise SeatError("seat id is not a safe token")
    return path, name


def write_all(descriptor: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        view = view[os.write(descriptor, view) :]


def fsync_dir(directory: pathlib.Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def publish_order(name: str) -> tuple[int, str]:
    head = name.split("-", 1)[0]
    return (int(head) if head.isdecimal() else 0, name)


def atomic_publish(
    directory: pathlib.Path,
    payload: bytes,
    fault: FaultHook,
    clock_ns: Callable[[], int] = time.time_ns,
) -> pathlib.Path:
    stamp = f"{clock_ns()}-{os.getpid()}-{secrets.token_hex(4)}"
    temporary = directory / f"{TMP_PREFIX}{stamp}"
    final = directory / f"{stamp}{PUBLISH_SUFFIX}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open(temporary, flags, FILE_MODE)
    try:
        fault("publish:created")
        write_all(descriptor, payload)
        fault("publish:written")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    fault("publish:file-fsynced")
    os.rename(temporary, final)
    fault("publish:renamed")
    fsync_dir(directory)
    fault("publish:dir-fsynced")
    return final


def read_published(directory: pathlib.Path, seat_id: str | None = None) -> DirView:
    try:
        names = sorted(
            (name for name in os.listdir(directory) if not name.startswith(".") and name.endswith(PUBLISH_SUFFIX)),
            key=publish_order,
        )
    except FileNotFoundError:
        return DirView(items=(), shadowed=(), invalid=0)
    items: list[Published] = []
    shadowed: list[Published] = []
    seen: set[str] = set()
    invalid = 0
    for name in names:
        path = directory / name
        try:
            envelope = parse_envelope(path.read_bytes())
        except OSError:
            continue
        if envelope is None or (seat_id is not None and envelope.seat_id != seat_id):
            invalid += 1
        elif envelope.id in seen:
            shadowed.append(Published(path=path, envelope=envelope))
        else:
            seen.add(envelope.id)
            items.append(Published(path=path, envelope=envelope))
    return DirView(items=tuple(items), shadowed=tuple(shadowed), invalid=invalid)


def lock_exclusive(descriptor: int, wait_s: float | None) -> None:
    if wait_s is None:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        return
    deadline = time.monotonic() + wait_s
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise SeatBusyError(SEAT_BUSY) from None
            time.sleep(MUTEX_POLL_S)
        else:
            return


class SeatDir:
    def __init__(
        self,
        path: pathlib.Path,
        seat_id: str,
        fault: FaultHook = no_fault,
        clock_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        self.path = path
        self.seat_id = seat_id
        self.fault = fault
        self.clock_ns = clock_ns
        self.spool = path / "spool"
        self.outbox = path / "outbox"
        self.queue = path / "queue"
        self.refused = path / "refused"
        self.unsent = path / "unsent"
        self.journal_path = path / "journal"
        self.lock_path = path / LOCK_NAME
        self._mutex_depth = 0
        self._mutex_fd = -1
        self._mutex_guard = threading.RLock()

    def init(self) -> None:
        for directory in (self.path, self.spool, self.outbox):
            directory.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                raise SeatError(f"{directory.name} is not a private directory")
            if stat.S_IMODE(info.st_mode) != DIR_MODE:
                directory.chmod(DIR_MODE)

    def exists(self) -> bool:
        return self.spool.is_dir() and self.outbox.is_dir()

    @contextlib.contextmanager
    def mutex(self, wait_s: float | None = None) -> Iterator[None]:
        if not self._mutex_guard.acquire(timeout=-1 if wait_s is None else wait_s):
            raise SeatBusyError(SEAT_BUSY)
        try:
            if self._mutex_depth == 0:
                descriptor = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
                try:
                    lock_exclusive(descriptor, wait_s)
                except BaseException:
                    os.close(descriptor)
                    raise
                self._mutex_fd = descriptor
            self._mutex_depth += 1
            try:
                yield
            finally:
                self._mutex_depth -= 1
                if self._mutex_depth == 0:
                    os.close(self._mutex_fd)
                    self._mutex_fd = -1
        finally:
            self._mutex_guard.release()

    def _replace(self, name: str, payload: bytes) -> None:
        temporary = self.path / f"{TMP_PREFIX}{name}-{os.getpid()}-{secrets.token_hex(4)}"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        descriptor = os.open(temporary, flags, FILE_MODE)
        try:
            write_all(descriptor, payload)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        self.fault(f"replace:{name}:file-fsynced")
        os.rename(temporary, self.path / name)
        self.fault(f"replace:{name}:renamed")
        fsync_dir(self.path)

    def _read_json(self, name: str) -> dict[str, object] | None:
        try:
            value = json.loads((self.path / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def _remove(self, name: str) -> None:
        with contextlib.suppress(FileNotFoundError):
            (self.path / name).unlink()

    def read_gen(self) -> int:
        try:
            raw = (self.path / "gen").read_text(encoding="ascii").strip()
        except (OSError, ValueError):
            return 0
        return int(raw) if raw.isdecimal() else 0

    def bump_gen(self) -> int:
        with self.mutex():
            bumped = self.read_gen() + 1
            self._replace("gen", f"{bumped}\n".encode("ascii"))
            return bumped

    def read_owner(self) -> Owner | None:
        value = self._read_json("owner")
        if value is None:
            return None
        pid, start_time, runtime = value.get("pid"), value.get("start_time"), value.get("runtime")
        if type(pid) is not int or not isinstance(start_time, str) or not isinstance(runtime, str):
            return None
        return Owner(pid=pid, start_time=start_time, runtime=runtime)

    def write_owner(self, owner: Owner) -> None:
        payload = {"pid": owner.pid, "runtime": owner.runtime, "start_time": owner.start_time}
        self._replace("owner", (canonical_json(payload) + "\n").encode("utf-8"))

    def read_grace(self) -> Grace | None:
        value = self._read_json("grace")
        if value is None:
            return None
        until, reason = value.get("until_unix"), value.get("reason")
        if type(until) is not int or not isinstance(reason, str):
            return None
        return Grace(until_unix=until, reason=reason)

    def write_grace(self, grace: Grace) -> None:
        payload = {"reason": grace.reason, "until_unix": grace.until_unix}
        self._replace("grace", (canonical_json(payload) + "\n").encode("utf-8"))

    def clear_grace(self) -> None:
        self._remove("grace")

    def touch_beat(self) -> None:
        descriptor = os.open(self.path / "beat", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, FILE_MODE)
        try:
            os.utime(descriptor)
        finally:
            os.close(descriptor)

    def beat_mtime(self) -> float | None:
        try:
            return (self.path / "beat").stat().st_mtime
        except OSError:
            return None

    def arm_failed(self) -> bool:
        return (self.path / "arm_failed").exists()

    def write_arm_failed(self, at_unix: int, gen: int) -> None:
        self._replace("arm_failed", (canonical_json({"at_unix": at_unix, "gen": gen}) + "\n").encode("utf-8"))

    def clear_arm_failed(self) -> None:
        self._remove("arm_failed")

    def defer_stop(self, gen: int, turn_id: str, reason: str, transcript: str, at_unix: int) -> None:
        payload = {"at_unix": at_unix, "gen": gen, "reason": reason, "transcript_path": transcript, "turn_id": turn_id}
        name = f"{STOP_PREFIX}{gen}-{turn_id}{PUBLISH_SUFFIX}"
        self._replace(name, (canonical_json(payload) + "\n").encode("utf-8"))

    def pending_stops(self) -> list[PendingStop]:
        try:
            names = sorted(name for name in os.listdir(self.path) if name.startswith(STOP_PREFIX))
        except FileNotFoundError:
            return []
        return [self._read_stop(name) for name in names]

    def _read_stop(self, name: str) -> PendingStop:
        value = self._read_json(name) or {}
        gen, turn_id = value.get("gen"), value.get("turn_id")
        reason, transcript = value.get("reason"), value.get("transcript_path")
        if type(gen) is int and isinstance(turn_id, str) and isinstance(reason, str) and isinstance(transcript, str):
            return PendingStop(name=name, gen=gen, turn_id=turn_id, reason=reason, transcript=transcript)
        return PendingStop(name=name, gen=-1, turn_id="", reason="", transcript="")

    def clear_stop(self, name: str) -> None:
        self._remove(name)

    def publish_spool(self, payload: Mapping[str, object]) -> pathlib.Path:
        return atomic_publish(self.spool, (canonical_json(payload) + "\n").encode("utf-8"), self.fault, self.clock_ns)

    def publish_outbox(self, payload: Mapping[str, object]) -> pathlib.Path:
        return atomic_publish(self.outbox, (canonical_json(payload) + "\n").encode("utf-8"), self.fault, self.clock_ns)

    def list_spool(self) -> DirView:
        return read_published(self.spool)

    def list_outbox(self) -> DirView:
        return read_published(self.outbox, self.seat_id)

    def spool_names(self) -> tuple[str, ...]:
        try:
            return tuple(sorted(name for name in os.listdir(self.spool) if not name.startswith(".")))
        except FileNotFoundError:
            return ()

    def remove_published(self, path: pathlib.Path) -> None:
        self.fault("remove:before")
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        self.fault("remove:unlinked")
        fsync_dir(path.parent)

    def private_dir(self, directory: pathlib.Path) -> pathlib.Path:
        directory.mkdir(mode=DIR_MODE, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise SeatError(f"{directory.name} is not a private directory")
        if stat.S_IMODE(info.st_mode) != DIR_MODE:
            directory.chmod(DIR_MODE)
        return directory

    def set_aside(self, path: pathlib.Path) -> pathlib.Path:
        kept = self.private_dir(self.refused) / path.name
        try:
            os.rename(path, kept)
        except FileNotFoundError:
            return kept
        fsync_dir(self.refused)
        fsync_dir(path.parent)
        return kept

    def open_lock(self) -> int:
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
        descriptor = os.open(self.lock_path, flags, FILE_MODE)
        info = os.fstat(descriptor)
        private = (
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == FILE_MODE
        )
        if not private:
            os.close(descriptor)
            raise SeatError("waiter.lock is not a private regular file")
        return descriptor

    def try_lock(self) -> int | None:
        descriptor = self.open_lock()
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(descriptor)
            return None
        return descriptor

    def write_lock_meta(self, descriptor: int, meta: LockMeta) -> None:
        payload = canonical_json({"gen": meta.gen, "pid": meta.pid, "start_time": meta.start_time}) + "\n"
        os.ftruncate(descriptor, 0)
        os.pwrite(descriptor, payload.encode("utf-8"), 0)
        os.fsync(descriptor)

    def read_lock_meta(self) -> LockMeta | None:
        value = self._read_json(LOCK_NAME)
        if value is None:
            return None
        gen, pid, start_time = value.get("gen"), value.get("pid"), value.get("start_time")
        if type(gen) is not int or type(pid) is not int or not isinstance(start_time, str):
            return None
        return LockMeta(gen=gen, pid=pid, start_time=start_time)

    def probe_lock(self) -> LockProbe:
        try:
            descriptor = os.open(self.lock_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            return LockProbe(held=False, meta=None)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return LockProbe(held=True, meta=self.read_lock_meta())
        finally:
            os.close(descriptor)
        return LockProbe(held=False, meta=None)
