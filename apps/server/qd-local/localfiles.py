import contextlib
import os
import secrets
import stat
from collections.abc import Iterator
from pathlib import Path

READ_BYTES = 1024 * 1024
PLAIN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
FOLDER_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class FileRefused(OSError):
    pass


def open_plain(
    path: Path | str, *, dir_fd: int | None = None
) -> tuple[int, os.stat_result]:
    descriptor = os.open(path, PLAIN_FLAGS, dir_fd=dir_fd)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise FileRefused("not a plain file")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor, info


@contextlib.contextmanager
def plain_folder(root: Path, *names: str) -> Iterator[int]:
    held = os.open(root, FOLDER_FLAGS)
    try:
        for name in names:
            inner = os.open(name, FOLDER_FLAGS, dir_fd=held)
            os.close(held)
            held = inner
        yield held
    finally:
        os.close(held)


def read_plain(
    path: Path | str,
    limit: int,
    *,
    private: bool = False,
    dir_fd: int | None = None,
) -> bytes:
    descriptor, info = open_plain(path, dir_fd=dir_fd)
    try:
        if private and (
            info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise FileRefused("not a private file")
        if info.st_size > limit:
            raise FileRefused("file is too large")
        chunks = []
        left = limit + 1
        while left > 0:
            chunk = os.read(descriptor, min(left, READ_BYTES))
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
    finally:
        os.close(descriptor)
    if left <= 0:
        raise FileRefused("file is too large")
    return b"".join(chunks)


def sync_folder(folder: Path) -> None:
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_private(path: Path, data: bytes) -> None:
    staged = path.with_name(f".{path.name}.{secrets.token_hex(8)}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open(staged, flags, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staged, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(staged)
    sync_folder(path.parent)


def private_folder(folder: Path) -> None:
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(folder)
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise FileRefused(f"{folder} must be a folder only this user can open")
