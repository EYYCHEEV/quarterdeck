import contextlib
import io
import json
import mimetypes
import os
import pathlib
import queue
import shutil
import tempfile
import threading
import unittest
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TypeVar
from unittest import mock

import support
from qd_cli import cli
from qd_cli.contracts import canonical_json
from qd_cli.envelope import chat_envelope, notice_envelope
from qd_cli.fsutil import sha256_hex
from qd_cli.home import FROM_SEAT, TO_SEAT, HomeDeferredError, HomeRefusedError, HomeStoreError, StoredMedia
from qd_cli.journal import OFFER, TURN_CLOSE, TURN_OPEN
from qd_cli.reply import owed
from qd_cli.seat_dir import PUBLISH_SUFFIX, FaultHook, no_fault, publish_order
from qd_cli.sendq import FLUSH_LOCK, read_queue

EPOCH = support.EPOCH
NOW = EPOCH + 60
SEAT = "bot-a"
MEDIA = "media"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(64))
WEBM = b"\x1a\x45\xdf\xa3" + bytes(60)
MP4 = b"\x00\x00\x00\x18ftypmp42" + bytes(52)
PAGE = b"<!doctype html><title>proof</title>"
SimulatedCrash = support.SimulatedCrash
Result = TypeVar("Result")


def promptly(action: Callable[[], Result], timeout: float = 5.0) -> Result:
    finished: queue.Queue[Result] = queue.Queue()
    threading.Thread(target=lambda: finished.put(action()), daemon=True).start()
    try:
        return finished.get(timeout=timeout)
    except queue.Empty:
        raise AssertionError("the call blocked or failed") from None


class CrashAt:
    def __init__(self, point: str, skip: int = 0) -> None:
        self.point = point
        self.skip = skip

    def __call__(self, name: str) -> None:
        if name != self.point:
            return
        if self.skip == 0:
            raise SimulatedCrash(name)
        self.skip -= 1


class Recorder:
    def __init__(self) -> None:
        self.seen: list[str] = []

    def __call__(self, name: str) -> None:
        self.seen.append(name)


class PassAt:
    def __init__(self, point: str, action: Callable[[], object]) -> None:
        self.point = point
        self.pending: list[Callable[[], object]] = [action]

    def __call__(self, name: str) -> None:
        if name == self.point and self.pending:
            self.pending.pop()()


def chat(msg_id: str, text: str = "Can you check the door file?", sent_at: int = EPOCH) -> dict[str, object]:
    return chat_envelope(msg_id, "captain", text, sent_at)


def notice(msg_id: str, summary: str = "Decision needed for a42", urgent: bool = True) -> dict[str, object]:
    return notice_envelope(msg_id, summary, urgent, EPOCH, "main", "a42", "hold_opened", support.LEDGER)


def stored_as_sent(name: str, data: bytes) -> StoredMedia:
    mime = mimetypes.guess_type(name, strict=True)[0] or "application/octet-stream"
    return StoredMedia(sha256=sha256_hex(data), mime=mime, size_bytes=len(data))


class FakeHome:
    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []
        self.media: list[tuple[str, bytes]] = []
        self.calls: list[str] = []
        self.inbound: list[dict[str, object]] = []
        self.fetches = 0
        self.down = False
        self.failing: set[str] = set()
        self.refusing: set[str] = set()
        self.deferring: set[str] = set()
        self.store: Callable[[str, bytes], StoredMedia] = stored_as_sent
        self.fault: FaultHook = no_fault

    def judge(self, *names: str) -> None:
        if self.down or self.failing.intersection(names):
            raise HomeStoreError("the home store is down")
        if self.refusing.intersection(names):
            raise HomeRefusedError("the home store refused the item")
        if self.deferring.intersection(names):
            raise HomeDeferredError("the home store set the item aside for now")

    def fetch(self) -> list[dict[str, object]]:
        self.fetches += 1
        self.judge("fetch")
        return [dict(item) for item in self.inbound]

    def send(self, item: Mapping[str, object]) -> None:
        self.judge(str(item.get("kind")), str(item.get("id")))
        self.fault("home:send:before")
        self.calls.append(f"send:{item.get('id')}")
        self.sent.append(json.loads(canonical_json(dict(item))))
        self.fault("home:send:applied")

    def put_media(self, name: str, path: pathlib.Path) -> StoredMedia:
        self.judge(MEDIA, name)
        data = path.read_bytes()
        self.calls.append(f"media:{name}")
        self.media.append((name, data))
        self.fault("home:media:stored")
        return self.store(name, data)

    def sent_kinds(self, kind: str) -> list[dict[str, object]]:
        return [item for item in self.sent if item["kind"] == kind]


@dataclass(frozen=True)
class Ran:
    code: int
    out: dict[str, object]
    err: str


class SeatCase(unittest.TestCase):
    def setUp(self) -> None:
        self.fresh_seat()

    def fresh_seat(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="qd-comp2-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.world = support.World(self.tmp, seat_id=SEAT)
        self.seat, self.journal = self.world.seat, self.world.journal
        self.home = FakeHome()

    def use_fault(self, fault: FaultHook = no_fault) -> None:
        self.world.reopen(fault)
        self.seat, self.journal = self.world.seat, self.world.journal
        self.home.fault = fault

    def deliver(self, *envelopes: dict[str, object]) -> None:
        for envelope in envelopes:
            self.seat.publish_spool(envelope)

    def open_turn(self, turn: str = "t1") -> None:
        self.journal.append(TURN_OPEN, self.seat.read_gen(), turn)

    def close_turn(self, turn: str = "t1") -> None:
        self.journal.append(TURN_CLOSE, self.seat.read_gen(), turn)

    def offer(self, msg_id: str, turn: str = "t1", inv: str = "i1") -> None:
        self.journal.append(OFFER, self.seat.read_gen(), turn, inv, msg_id)

    def offered(self, *envelopes: dict[str, object]) -> None:
        self.deliver(*envelopes)
        self.open_turn()
        for envelope in envelopes:
            self.offer(str(envelope["id"]))

    def lines(self, verb: str = "") -> list[str]:
        return [line for line in self.world.lines() if not verb or line.split(" ")[0] == verb]

    def queued(self, kind: str = "") -> list[dict[str, object]]:
        return [item.raw for item in read_queue(self.seat)[0] if not kind or item.kind == kind]

    def names(self, directory: pathlib.Path) -> list[str]:
        try:
            return sorted((name for name in os.listdir(directory) if name != FLUSH_LOCK), key=publish_order)
        except FileNotFoundError:
            return []

    def refused(self) -> list[dict[str, object]]:
        kept = [name for name in self.names(self.seat.refused) if name.endswith(PUBLISH_SUFFIX)]
        return [json.loads((self.seat.refused / name).read_text(encoding="utf-8")) for name in kept]

    def refused_ids(self) -> list[object]:
        return [item["id"] for item in self.refused()]

    def leftovers(self) -> list[str]:
        return [name for name in self.names(self.seat.queue) if not name.endswith(PUBLISH_SUFFIX)]

    def spool_ids(self) -> list[str]:
        return self.world.spool_ids()

    def outbox(self) -> list[dict[str, object]]:
        return self.world.outbox()

    def owed(self) -> list[str]:
        return owed(self.seat, self.journal)

    def attachment(self, name: str, data: bytes) -> pathlib.Path:
        path = self.tmp / name
        path.write_bytes(data)
        return path

    def qd_without_the_fake_home(self, command: str, *args: str) -> Ran:
        out, err = io.StringIO(), io.StringIO()
        argv = [command, "--seat", SEAT, "--seat-dir", str(self.seat.path), *args]
        with (
            mock.patch.dict(os.environ, {"HOME": str(self.tmp)}, clear=True),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = cli.main(argv)
        printed = out.getvalue()
        return Ran(code=code, out=json.loads(printed) if printed else {}, err=err.getvalue())

    def qd(self, command: str, *args: str) -> Ran:
        with mock.patch.object(cli, "home_of", return_value=self.home):
            return self.qd_without_the_fake_home(command, *args)

    def bridge_dir(self) -> pathlib.Path:
        bridge = self.tmp / "bridge"
        for name in (TO_SEAT, FROM_SEAT):
            (bridge / name).mkdir(parents=True, exist_ok=True)
        return bridge
