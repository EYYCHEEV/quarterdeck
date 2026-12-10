import hashlib
import json
import os
import pathlib
from collections.abc import Mapping
from typing import Protocol

from qd_cli.contracts import canonical_json
from qd_cli.seat_dir import FILE_MODE, PUBLISH_SUFFIX, fsync_dir, publish_order, write_all

TO_SEAT = "to-seat"
FROM_SEAT = "from-seat"
HOME_DIR_ENV = "QD_HOME_DIR"


class HomeStoreError(Exception):
    pass


class HomeStore(Protocol):
    def fetch(self) -> list[dict[str, object]]: ...

    def send(self, item: Mapping[str, object]) -> None: ...


class OfflineHomeStore:
    def fetch(self) -> list[dict[str, object]]:
        raise HomeStoreError("no home store is configured")

    def send(self, item: Mapping[str, object]) -> None:
        raise HomeStoreError(f"no home store is configured for {item.get('kind')}")


class DirHomeStore:
    def __init__(self, root: pathlib.Path) -> None:
        self.inbound = root / TO_SEAT
        self.outbound = root / FROM_SEAT

    def fetch(self) -> list[dict[str, object]]:
        try:
            names = sorted(
                (
                    name
                    for name in os.listdir(self.inbound)
                    if not name.startswith(".") and name.endswith(PUBLISH_SUFFIX)
                ),
                key=publish_order,
            )
        except OSError as error:
            raise HomeStoreError(str(error)) from error
        fetched: list[dict[str, object]] = []
        for name in names:
            try:
                value = json.loads((self.inbound / name).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(value, dict):
                fetched.append(value)
        return fetched

    def send(self, item: Mapping[str, object]) -> None:
        payload = (canonical_json(dict(item)) + "\n").encode("utf-8")
        name = hashlib.sha256(str(item.get("id")).encode("utf-8")).hexdigest()
        temporary = self.outbound / f".tmp-{name}-{os.getpid()}"
        try:
            descriptor = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, FILE_MODE
            )
            try:
                write_all(descriptor, payload)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            os.rename(temporary, self.outbound / f"{name}{PUBLISH_SUFFIX}")
            fsync_dir(self.outbound)
        except OSError as error:
            raise HomeStoreError(str(error)) from error


def home_from(env: Mapping[str, str], home_dir: str | None) -> HomeStore:
    configured = home_dir or env.get(HOME_DIR_ENV, "")
    return DirHomeStore(pathlib.Path(configured)) if configured else OfflineHomeStore()
