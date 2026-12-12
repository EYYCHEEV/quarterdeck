import importlib
import json
import os
import pathlib
import sys
import unittest
import urllib.parse
from collections.abc import Iterator, Mapping
from typing import Any
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]

from comp2_uplink_support import LEDGER_A, LEDGER_B, MACHINE, FakeLedgerSockets, fleet_document, write_fleet

from qd_cli.httpwire import HttpBody, Secret
from qd_cli.uplink import HttpUplinkServer, KeyRing, Uplink, UplinkConfig

QD_WEB_TESTS = HERE.parents[2] / "apps" / "server" / "qd-web" / "tests"
LEDGERS = {"main": LEDGER_A, "side": LEDGER_B}
DRAIN_SECONDS = 5.0


class HubStream:
    def __init__(self, frames: Iterator[str], hub: Any) -> None:
        self.frames = frames
        self.hub = hub

    def __iter__(self) -> Iterator[object]:
        for frame in self.frames:
            yield from (json.loads(line[6:]) for line in frame.splitlines() if line.startswith("data: "))

    def close(self) -> None:
        self.hub.drain(DRAIN_SECONDS)


class QdWeb(HttpUplinkServer):
    def __init__(self, bots: Any, hub: Any, bearer: str, clock: Any) -> None:
        super().__init__("https://example.test", Secret(bearer), self.route)
        self.bots = bots
        self.hub = hub
        self.clock = clock
        self.started = clock.now
        self.outage = False
        self.pushes: list[tuple[int, str, str]] = []

    def route(self, method: str, url: str, headers: Mapping[str, str], body: HttpBody) -> tuple[int, bytes]:
        moment, fleet = int(self.clock.now - self.started), json.loads(body)["snapshot"]["fleet"]
        if self.outage:
            self.pushes.append((moment, fleet, "outage"))
            return 503, b""
        reply = self.bots.handle(method, urllib.parse.urlsplit(url).path, headers, body)
        self.pushes.append((moment, fleet, reply.payload["outcome"]))
        return reply.status, json.dumps(reply.payload).encode("utf-8")

    def open_commands(self) -> HubStream:
        frames = self.bots.commands({"Authorization": self.token.bearer()})
        next(frames)
        return HubStream(frames, self.hub)


class QdWebCase(unittest.TestCase):
    qd_web: Any

    @classmethod
    def setUpClass(cls) -> None:
        for patch in (mock.patch.object(sys, "path", [str(QD_WEB_TESTS), *sys.path]), mock.patch.dict(os.environ)):
            patch.start()
            cls.addClassCleanup(patch.stop)
        cls.qd_web = importlib.import_module("v2_support")

    def setUp(self) -> None:
        web = self.qd_web
        self.clock = web.Clock()
        self.root = web.folder(self)
        self.store, self.notices = web.open_store(self, self.clock, self.root)
        hub = web.v2_live.CommandHub()
        bots = web.bot_routes.BotRoutes(
            self.store,
            web.v2_media.MediaFiles(self.root / "blobs"),
            hub,
            backend=web.v2_media.backend_from({}, self.store.catalog, self.root),
            addressed=lambda _seat, _message: False,
            clock=self.clock,
        )
        _, bearer = self.store.mint_credential("machine", label=MACHINE, machine_uid=MACHINE)
        self.server = QdWeb(bots, hub, bearer, self.clock)
        self.fleets_root = self.root / "sfleet" / "fleets"
        self.sockets = FakeLedgerSockets()
        for fleet, ledger_id in LEDGERS.items():
            write_fleet(self.fleets_root, fleet, fleet_document(ledger_id, fleet=fleet))

    def connect(self, **settings: float) -> int:
        self.uplink = Uplink(
            UplinkConfig(MACHINE, self.fleets_root, **settings),
            self.server,
            KeyRing(self.root / "keys"),
            self.sockets,
            clock=self.clock,
            monotonic=self.clock,
        )
        self.uplink.rotate()
        self.addCleanup(self.uplink.attach().close)
        self.tick()
        return int(self.uplink.config.heartbeat_seconds)

    def tick(self, seconds: int = 0) -> None:
        self.clock.now += seconds
        self.uplink.scan()
        self.uplink.push()

    def idle(self, seconds: int) -> None:
        for _ in range(seconds):
            self.tick(1)

    def machine(self) -> dict[str, Any]:
        (machine,) = self.store.fleets()["machines"]
        return machine

    def both(self, moment: int, outcome: str) -> list[tuple[int, str, str]]:
        return [(moment, fleet, outcome) for fleet in LEDGERS]


class IdleHeartbeatTest(QdWebCase):
    def test_an_idle_connected_machine_stays_connected_and_current_on_the_real_server(self) -> None:
        store = self.qd_web.v2_store
        beat = self.connect()
        self.assertLess(beat, store.STALE_AFTER)
        settled = (self.machine()["ledgers"], list(self.notices), self.store.pending_commands())
        self.assertEqual([ledger["ledgerId"] for ledger in settled[0]], list(LEDGERS.values()))
        idle_seconds = 4 * store.STALE_AFTER
        states, heard = set(), []
        for _ in range(idle_seconds):
            self.tick(1)
            machine = self.machine()
            states.add((machine["machineState"], *(ledger["ledgerState"] for ledger in machine["ledgers"])))
            heard.append(machine["heardAt"])
        beats = range(beat, idle_seconds + 1, beat)
        self.assertEqual(states, {("connected", "current", "current")})
        self.assertEqual(
            list(dict.fromkeys(heard)), [store.iso_time(int(self.qd_web.START) + moment) for moment in (0, *beats)]
        )
        self.assertEqual(
            self.server.pushes,
            self.both(0, "bind") + [push for moment in beats for push in self.both(moment, "refresh")],
        )
        self.assertEqual((self.machine()["ledgers"], self.notices, self.store.pending_commands()), settled)
        self.assertEqual(self.sockets.calls, [])
        self.assertTrue(all(fleet["synced"] for fleet in self.uplink.status()["fleets"]))

    def test_a_changed_snapshot_is_pushed_at_once_and_restarts_only_its_own_heartbeat(self) -> None:
        beat = self.connect(heartbeat_seconds=10.0)
        changed_at = 4
        self.idle(changed_at - 1)
        write_fleet(self.fleets_root, "main", fleet_document(LEDGER_A, seq=11, fleet="main"))
        self.idle(2 * beat - changed_at + 1)
        self.assertEqual(
            self.server.pushes,
            [
                *self.both(0, "bind"),
                (changed_at, "main", "advance"),
                (beat, "side", "refresh"),
                (changed_at + beat, "main", "refresh"),
                (2 * beat, "side", "refresh"),
            ],
        )
        self.assertEqual([ledger["seq"] for ledger in self.machine()["ledgers"]], [11, 10])

    def test_a_heartbeat_the_server_never_took_is_sent_again_without_waiting_another_interval(self) -> None:
        beat = self.connect()
        self.idle(beat - 1)
        self.server.outage = True
        self.idle(1)
        heard_before_the_outage = self.machine()["heardAt"]
        self.assertFalse(any(fleet["synced"] for fleet in self.uplink.status()["fleets"]))
        self.server.outage = False
        self.idle(beat + 1)
        retried_at = beat + 1
        self.assertEqual(
            self.server.pushes,
            [
                *self.both(0, "bind"),
                *self.both(beat, "outage"),
                *self.both(retried_at, "refresh"),
                *self.both(retried_at + beat, "refresh"),
            ],
        )
        self.assertGreater(self.machine()["heardAt"], heard_before_the_outage)
        self.assertEqual(self.machine()["machineState"], "connected")


if __name__ == "__main__":
    unittest.main()
