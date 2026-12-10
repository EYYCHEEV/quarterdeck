import json
import queue
import threading
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Protocol

KEEPALIVE_SECONDS = 20.0
KEEPALIVE_FRAME = ": keepalive\n\n"
RETAINED_EVENTS = 256
RESET_KIND = "reset_required"


@dataclass(frozen=True)
class Reply:
    status: int
    payload: object
    headers: tuple[tuple[str, str], ...] = ()


class RouteRefused(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        extra: dict[str, object] | None = None,
    ) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.extra = {} if extra is None else extra

    def reply(self) -> Reply:
        return Reply(self.status, {"error": self.code, **self.extra})


class LegacyUpdates(Protocol):
    version: int

    def events(self, *, after: int) -> Iterator[str]: ...

    def snapshot(self) -> dict[str, object]: ...

    def bump(self) -> int: ...

    def republish(self) -> bool: ...


def frame(identifier: int, kind: str, data: object) -> str:
    body = json.dumps(data, separators=(",", ":"), sort_keys=True)
    return f"id: {identifier}\nevent: {kind}\ndata: {body}\n\n"


def frame_id(text: str) -> int | None:
    first = text.split("\n", 1)[0]
    number = first.removeprefix("id: ")
    return int(number) if first.startswith("id: ") and number.isdigit() else None


class CaptainEvents:
    def __init__(self, updates: LegacyUpdates) -> None:
        self._updates = updates
        self._lock = threading.Lock()
        self._log: deque[tuple[int, str, dict[str, object]]] = deque(
            maxlen=RETAINED_EVENTS
        )

    def emit(self, kind: str, data: dict[str, object]) -> None:
        if kind == "chats":
            self._updates.republish()
            return
        with self._lock:
            self._log.append((self._updates.bump(), kind, data))

    def snapshot(self) -> dict[str, object]:
        return self._updates.snapshot()

    def _between(self, low: int, high: int) -> list[tuple[int, str, dict[str, object]]]:
        with self._lock:
            return [entry for entry in self._log if low < entry[0] <= high]

    def events(self, *, after: int) -> Iterator[str]:
        cursor = after
        if cursor > self._updates.version:
            cursor = 0
            yield frame(self._updates.version, RESET_KIND, {})
        for legacy in self._updates.events(after=cursor):
            reached = frame_id(legacy)
            if reached is not None:
                for version, kind, data in self._between(cursor, reached):
                    yield frame(version, kind, data)
                cursor = reached
            yield legacy


class CommandHub:
    def __init__(self) -> None:
        self._lock = threading.Condition()
        self._streams: dict[str, list[queue.SimpleQueue[str | None]]] = {}
        self._open = 0

    def publish(self, machine_uid: str, kind: str, envelope: object) -> int:
        body = json.dumps(envelope, separators=(",", ":"), sort_keys=True)
        text = f"event: {kind}\ndata: {body}\n\n"
        with self._lock:
            streams = list(self._streams.get(machine_uid, ()))
        for stream in streams:
            stream.put(text)
        return len(streams)

    def close(self, machine_uid: str | None = None) -> None:
        with self._lock:
            streams = [
                stream
                for owner, held in self._streams.items()
                if machine_uid is None or owner == machine_uid
                for stream in held
            ]
        for stream in streams:
            stream.put(None)

    def drain(self, timeout: float) -> bool:
        self.close()
        with self._lock:
            return self._lock.wait_for(lambda: self._open == 0, timeout)

    def frames(
        self,
        machine_uid: str,
        *,
        opened: Callable[[], None],
        closed: Callable[[], None],
        beat: Callable[[], None],
        keepalive: float = KEEPALIVE_SECONDS,
    ) -> Iterator[str]:
        stream: queue.SimpleQueue[str | None] = queue.SimpleQueue()
        opened()
        with self._lock:
            self._streams.setdefault(machine_uid, []).append(stream)
            self._open += 1
        try:
            yield KEEPALIVE_FRAME
            while True:
                try:
                    text = stream.get(timeout=keepalive)
                except queue.Empty:
                    beat()
                    yield KEEPALIVE_FRAME
                    continue
                if text is None:
                    return
                yield text
        finally:
            with self._lock:
                held = self._streams.get(machine_uid, [])
                if stream in held:
                    held.remove(stream)
                if not held:
                    self._streams.pop(machine_uid, None)
            try:
                closed()
            finally:
                with self._lock:
                    self._open -= 1
                    self._lock.notify_all()
