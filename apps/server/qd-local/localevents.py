import json
import threading
import time
from collections.abc import Callable, Iterator

from localstore import LocalStore, StreamEvent
from localwire import Json

KEEPALIVE_SECONDS = 20.0
KEEPALIVE_FRAME = b": keepalive\n\n"
KINDS = ("refresh", "preferences", "fleets", "answer", "media", "reset_required")


def event_data(event: StreamEvent) -> Json:
    head, _, tail = event.entity_id.partition(":")
    if event.kind == "refresh":
        scopes = head.split("+")
        return {"cards": "card" in scopes, "chats": "chat" in scopes, "mail": False}
    if event.kind == "preferences":
        return {head: tail}
    if event.kind == "answer":
        return {"requestKey": head, "answerState": tail}
    if event.kind == "media":
        return {"sha256": event.entity_id}
    return {}


def frame(seq: int, kind: str, data: Json) -> bytes:
    packed = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"id: {seq}\nevent: {kind}\ndata: {packed}\n\n".encode()


class EventFeed:
    def __init__(
        self,
        store: LocalStore,
        keepalive: float = KEEPALIVE_SECONDS,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._keepalive = keepalive
        self._monotonic = monotonic

    def _resumed(self, last_event_id: str) -> int | None:
        if not last_event_id.isascii() or not last_event_id.isdigit():
            return None
        if len(last_event_id) > 18:
            return None
        known = self._store.event(int(last_event_id))
        if known is None or known.boot_epoch != self._store.boot_epoch:
            return None
        return known.seq

    def frames(
        self, last_event_id: str | None, stop: threading.Event
    ) -> Iterator[bytes]:
        cursor = self._store.newest_seq()
        opening: list[bytes] = []
        if last_event_id is not None:
            resumed = self._resumed(last_event_id)
            if resumed is None:
                opening.append(frame(cursor, "reset_required", {}))
            else:
                cursor = resumed
        return self._flow(opening, cursor, stop)

    def _flow(
        self, opening: list[bytes], cursor: int, stop: threading.Event
    ) -> Iterator[bytes]:
        yield from opening
        deadline = self._monotonic() + self._keepalive
        while not stop.is_set():
            events = self._store.events_after(cursor)
            if events:
                for event in events:
                    cursor = event.seq
                    yield frame(event.seq, event.kind, event_data(event))
                continue
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                deadline = self._monotonic() + self._keepalive
                yield KEEPALIVE_FRAME
                continue
            self._store.wait_beyond(cursor, remaining, stop)
