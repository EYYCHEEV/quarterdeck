import fcntl
import json
import os
import signal
import stat
import subprocess
import sys
from types import FrameType

HELD = 75
FAILED = 2


def stop(_signum: int, _frame: FrameType | None) -> None:
    raise SystemExit(0)


def take(path: str) -> int:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    info = os.fstat(descriptor)
    private = (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid == os.getuid()
        and stat.S_IMODE(info.st_mode) == 0o600
    )
    if not private:
        raise ValueError
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return descriptor


def generation_of(arguments: list[str]) -> int | None:
    if len(arguments) == 2:
        return None
    text = arguments[2]
    if not (text.isascii() and text.isdecimal()):
        raise ValueError
    return int(text)


def started(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/stat", "rb") as source:
            return source.read().rsplit(b")", 1)[1].split()[19].decode("ascii")
    except FileNotFoundError:
        listed = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
            capture_output=True,
            check=True,
        )
        return " ".join(listed.stdout.decode("utf-8").split())


def record(descriptor: int, generation: int) -> None:
    pid = os.getpid()
    holder = {"gen": generation, "pid": pid, "start_time": started(pid)}
    line = json.dumps(holder, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n"
    os.ftruncate(descriptor, 0)
    os.pwrite(descriptor, line.encode("utf-8"), 0)
    os.fsync(descriptor)


def hold() -> int:
    try:
        os.write(1, b"locked\n")
    except OSError:
        return FAILED
    try:
        while os.read(0, 65536):
            pass
    except OSError:
        return 0
    return 0


def main(arguments: list[str]) -> int:
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if len(arguments) not in (2, 3):
        return FAILED
    try:
        generation = generation_of(arguments)
        descriptor = take(arguments[1])
        if generation is not None:
            record(descriptor, generation)
    except BlockingIOError:
        return HELD
    except (OSError, ValueError, LookupError, subprocess.SubprocessError):
        return FAILED
    outcome = hold()
    os.close(descriptor)
    return outcome


if __name__ == "__main__":
    sys.exit(main(sys.argv))
