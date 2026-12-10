from __future__ import annotations

import contextlib
import json
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any, Protocol

KEEPALIVE_SECONDS = 20.0
KEEPALIVE_FRAME = ": keepalive\n\n"


class Refreshable(Protocol):
    def refresh(self) -> dict[str, Any]: ...

    def chat_list(self) -> list[dict[str, Any]]: ...


class StateReader(Protocol):
    def run(self, refresh: Callable[[], dict[str, Any]]) -> dict[str, Any] | None: ...

    def token(self) -> str | None: ...


class LiveUpdates:
    interval_seconds: float = 5

    def __init__(
        self,
        service: Refreshable,
        gate: StateReader | None = None,
        *,
        clock: Callable[[], float] = time.time,
        due: Callable[[], float | None] | None = None,
    ) -> None:
        self.service = service
        self.version = 0
        self._encoded = b""
        self._chats = b""
        self._chats_version = 0
        self._gate = gate
        self._clock = clock
        self._due = due
        self._due_at: float | None = None
        self._payload: dict[str, Any] = {}
        self._condition = threading.Condition()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._publishing = threading.Lock()

    def check_once(self) -> bool:
        if self._gate is None:
            return self._publish(self.service.refresh())
        payload = self._gate.run(self.service.refresh)
        if payload is not None:
            return self._publish(payload)
        if self._due_at is not None and self._clock() >= self._due_at:
            return self._publish(self._payload)
        return False

    def _publish(self, payload: dict[str, Any]) -> bool:
        with self._publishing:
            return self._publish_now(payload)

    def _publish_now(self, payload: dict[str, Any]) -> bool:
        if self._due is not None:
            self._due_at = self._due()
        state: dict[str, Any] = {
            "cards": payload,
            "chats": self.service.chat_list(),
        }
        if self._gate is not None:
            state["mail"] = self._gate.token()
        encoded = json.dumps(
            state,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        chats = json.dumps(
            state["chats"],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        with self._condition:
            if encoded == self._encoded:
                return False
            self._payload = payload
            self._encoded = encoded
            self.version += 1
            if chats != self._chats:
                self._chats = chats
                self._chats_version = self.version
            self._condition.notify_all()
        return True

    def snapshot(self) -> dict[str, Any]:
        with self._condition:
            return self._payload

    def bump(self) -> int:
        with self._condition:
            self.version += 1
            self._condition.notify_all()
            return self.version

    def republish(self) -> bool:
        with self._publishing:
            return self._publish_now(self._payload)

    def events(self, *, after: int, keepalive: float = KEEPALIVE_SECONDS) -> Iterator[str]:
        if not isinstance(after, int) or isinstance(after, bool) or after < 0:
            raise ValueError("event cursor is invalid")
        cursor = after
        while True:
            with self._condition:
                if self.version <= cursor and not self._stop.is_set():
                    self._condition.wait(keepalive)
                if self._stop.is_set():
                    return
                idle = self.version <= cursor
                if not idle:
                    changed = self._chats_version > cursor
                    cursor = self.version
                    data = '{"cards":true,"chats":%s,"mail":true}' % ("true" if changed else "false")
            yield KEEPALIVE_FRAME if idle else f"id: {cursor}\nevent: refresh\ndata: {data}\n\n"

    def _run(self, wait_first: bool = False) -> None:
        if wait_first:
            self._stop.wait(self.interval_seconds)
        while not self._stop.is_set():
            with contextlib.suppress(Exception):
                self.check_once()
            self._stop.wait(self.interval_seconds)

    def start(self) -> None:
        with self._condition:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
        with contextlib.suppress(Exception):
            self.check_once()
        with self._condition:
            self._thread = threading.Thread(
                target=self._run,
                kwargs={"wait_first": True},
                name="quarterdeck-card-checker",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._condition:
            self._condition.notify_all()
        thread = self._thread
        if thread is not None:
            thread.join()
        self._thread = None
