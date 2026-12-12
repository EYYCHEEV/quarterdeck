import importlib
import json
import sys
import unittest
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
support: Any = importlib.import_module("v2_support")
hosted_case: Any = importlib.import_module("test_v2_http")
chat: Any = importlib.import_module("test_chat_server")
LEDGER = support.LEDGER
SIBLING = support.SIBLING
SINCE = "2026-12-09T21:00:00Z"
LATER = "2026-12-09T22:30:00Z"
COMMANDER = {"home": "hosted", "seat_id": "bot-b"}
CHATS_PATH = "/captain/api/chats"
FLEETS_PATH = "/captain/fleets"
NOT_DOWN: tuple[dict[str, Any], ...] = (
    {"commander_notice": "ok", "commander_waiter": "up", "since": SINCE, "writer": "up"},
    {"commander_notice": "ok", "commander_waiter": "unconfirmed", "since": SINCE, "writer": "up"},
    {"writer": "up"},
    {},
    {"commander_waiter": "down"},
    {"commander_waiter": "down", "since": None},
    {"commander_waiter": "down", "since": 1_800_000_000},
    {"commander_waiter": ["down"], "since": SINCE},
    {"commander_waiter": True, "since": SINCE},
)


def health(waiter: str = "down", since: str = SINCE) -> dict[str, str]:
    return {"commander_notice": "ok", "commander_waiter": waiter, "since": since, "writer": "up"}


class StoreWaiterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = support.Clock()
        self.store, self.heard = support.open_store(self, self.clock)
        support.enrol(self.store, "m-1")

    def take(self, seq: int, **more: Any) -> Any:
        document = support.snapshot(seq, **{"commander": COMMANDER, **more})
        return self.store.ingest_snapshot("m-1", "nonce-one", document)

    def ledgers(self) -> dict[str, dict[str, Any]]:
        return {
            ledger["ledgerId"]: ledger for machine in self.store.fleets()["machines"] for ledger in machine["ledgers"]
        }

    def test_a_down_waiter_shows_on_its_ledger_with_the_time_the_fleet_gave(self) -> None:
        self.take(5, health=health())
        ledger = self.ledgers()[LEDGER]
        self.assertEqual((ledger["waiterDown"], ledger["ledgerState"]), ({"since": SINCE}, "current"))
        self.assertEqual(self.store.waiters_down(), {"bot-b": SINCE})

    def test_anything_but_a_down_waiter_with_a_time_is_taken_and_shows_nothing(self) -> None:
        for seq, stated in enumerate(NOT_DOWN, start=5):
            with self.subTest(health=stated):
                taken = self.take(seq, health=stated)
                self.assertIn(taken.outcome, ("bind", "advance"))
                self.assertEqual(taken.ledger_state, "current")
                self.assertNotIn("waiter", json.dumps(self.store.fleets()))
                self.assertEqual(self.store.waiters_down(), {})

    def test_the_alert_goes_when_the_waiter_is_back(self) -> None:
        self.take(5, health=health())
        self.take(6, health=health("up", LATER))
        self.assertNotIn("waiterDown", self.ledgers()[LEDGER])
        self.assertEqual(self.store.waiters_down(), {})

    def test_a_restart_shows_nothing_inside_its_grace_or_after_it(self) -> None:
        until = hosted_case.zulu(self.clock.now + 60)
        self.take(5, lifecycle="restarting", grace_until=until, health=health())
        for seconds, state in ((59, "restarting"), (1, "down")):
            self.clock.now += seconds
            with self.subTest(state):
                self.assertEqual(self.ledgers()[LEDGER]["ledgerState"], state)
                self.assertNotIn("waiter", json.dumps(self.store.fleets()))
                self.assertEqual(self.store.waiters_down(), {})

    def test_a_fleet_that_is_down_or_paused_shows_nothing_and_a_running_one_shows(self) -> None:
        for seq, lifecycle in enumerate(("down", "paused", "moved", "restarting"), start=5):
            with self.subTest(lifecycle):
                self.assertEqual(self.take(seq, lifecycle=lifecycle, health=health()).ledger_state, "down")
                self.assertNotIn("waiter", json.dumps(self.store.fleets()))
                self.assertEqual(self.store.waiters_down(), {})
        self.assertEqual(self.take(9, health=health()).ledger_state, "current")
        self.assertEqual(self.ledgers()[LEDGER]["waiterDown"], {"since": SINCE})
        self.assertEqual(self.store.waiters_down(), {"bot-b": SINCE})

    def test_the_rule_names_a_dead_waiter_only_for_a_running_fleet(self) -> None:
        rule = support.v2_store.waiter_down_since
        self.assertEqual(rule("running", health()), SINCE)
        for lifecycle in (*sorted(support.v2_store.LIFECYCLES - {"running"}), None):
            with self.subTest(lifecycle):
                self.assertIsNone(rule(lifecycle, health()))
        for stated in NOT_DOWN:
            with self.subTest(health=stated):
                self.assertIsNone(rule("running", stated))

    def test_each_ledger_answers_for_its_own_waiter(self) -> None:
        self.take(5, health=health())
        theirs = {"home": "hosted", "seat_id": "bot-c"}
        other = support.snapshot(5, ledger=SIBLING, commander=theirs, health=health("up"))
        self.store.ingest_snapshot("m-1", "nonce-one", other)
        ledgers = self.ledgers()
        self.assertEqual(ledgers[LEDGER]["waiterDown"], {"since": SINCE})
        self.assertNotIn("waiterDown", ledgers[SIBLING])
        self.assertEqual(self.store.waiters_down(), {"bot-b": SINCE})

    def test_a_snapshot_that_changes_only_the_health_announces_the_fleets(self) -> None:
        self.take(5, health=health("up"))
        for seq, stated in ((6, health()), (7, health("up", LATER))):
            with self.subTest(seq=seq):
                self.heard.clear()
                self.assertEqual(self.take(seq, health=stated).outcome, "advance")
                self.assertIn(("fleets", {}), self.heard)


class WaiterCase(hosted_case.HostedCase):
    def setUp(self) -> None:
        super().setUp()
        self.machine = support.enrol(self.store, "m-1")
        self.seq = 4

    def sync(self, **more: Any) -> None:
        self.seq += 1
        snapshot = support.snapshot(self.seq, **{"commander": COMMANDER, **more})
        reply = self.hosted.bots.handle(
            "POST",
            "/bot/fleet/snapshot",
            support.bearer_headers(self.machine),
            json.dumps({"session_nonce": "nonce-one", "snapshot": snapshot}).encode(),
        )
        self.assertEqual(reply.status, 200, reply.payload)

    def served(self, path: str) -> bytes:
        response = self.app.handle(chat.request("GET", path))
        self.assertEqual(response.status, 200)
        return bytes(response.body)

    def ledger(self) -> Any:
        return json.loads(self.served(FLEETS_PATH))["machines"][0]["ledgers"][0]


class RouteWaiterTests(WaiterCase):
    def test_a_down_waiter_shows_on_the_ledger_and_on_the_commanders_chat_row(self) -> None:
        self.sync(health=health())
        self.assertEqual(self.ledger()["waiterDown"], {"since": SINCE})
        self.assertEqual(self.row("bot-b")["waiterDown"], {"since": SINCE})
        self.assertNotIn("waiterDown", self.row("bot-c"))

    def test_anything_but_a_down_waiter_is_not_named_in_what_is_served(self) -> None:
        self.sync(health=health())
        for stated in NOT_DOWN:
            with self.subTest(health=stated):
                self.sync(health=stated)
                for path in (CHATS_PATH, FLEETS_PATH):
                    self.assertNotIn(b"waiter", self.served(path))

    def test_the_row_rev_changes_with_the_alert_and_the_thread_keeps_the_same_rev(self) -> None:
        self.sync(health=health("up"))
        calm = self.row("bot-b")
        other = self.row("bot-c")
        thread = self.thread("bot-b")
        self.assertEqual(thread["rev"], calm["rev"])
        self.sync(health=health())
        down = self.row("bot-b")
        self.assertNotEqual(down["rev"], calm["rev"])
        self.assertEqual(down, {**calm, "rev": down["rev"], "waiterDown": {"since": SINCE}})
        self.assertEqual(self.row("bot-c"), other)
        shown = self.thread("bot-b")
        self.assertEqual(shown["rev"], down["rev"])
        self.assertEqual({**shown, "rev": thread["rev"]}, thread)
        self.sync(health=health("down", LATER))
        self.assertNotIn(self.row("bot-b")["rev"], (calm["rev"], down["rev"]))
        self.sync(health=health("up"))
        self.assertEqual(self.row("bot-b"), calm)

    def test_a_restart_shows_no_alert_inside_its_grace_or_after_it(self) -> None:
        until = hosted_case.zulu(self.clock.now + 60)
        self.sync(lifecycle="restarting", grace_until=until, health=health())
        for seconds, state in ((59, "restarting"), (1, "down")):
            self.clock.now += seconds
            with self.subTest(state):
                self.assertEqual(self.ledger()["ledgerState"], state)
                for path in (CHATS_PATH, FLEETS_PATH):
                    self.assertNotIn(b"waiter", self.served(path))

    def test_a_fleet_that_is_down_or_paused_shows_no_alert_until_it_runs_again(self) -> None:
        for lifecycle in ("down", "paused"):
            with self.subTest(lifecycle):
                self.sync(lifecycle=lifecycle, health=health())
                self.assertEqual(self.ledger()["ledgerState"], "down")
                for path in (CHATS_PATH, FLEETS_PATH):
                    self.assertNotIn(b"waiter", self.served(path))
        self.sync(health=health())
        self.assertEqual(self.ledger()["waiterDown"], {"since": SINCE})
        self.assertEqual(self.row("bot-b")["waiterDown"], {"since": SINCE})

    def test_a_health_only_snapshot_reaches_the_captain_stream_as_a_fleets_event(self) -> None:
        self.sync(health=health("up"))
        version = self.updates.version
        self.sync(health=health())
        frames = self.hosted.events.events(after=version)
        self.addCleanup(frames.close)
        self.assertEqual(next(frames), f"id: {version + 1}\nevent: fleets\ndata: {{}}\n\n")

    def test_the_alert_is_a_key_the_home_contract_allows(self) -> None:
        server = support.lane_paths.SERVER
        if server is None:
            self.skipTest("the contract file is not in the lane tree")
        text = (Path(server) / "api" / "home-v2" / "contract.json").read_text(encoding="utf-8")
        shapes = json.loads(text)["shapes"]
        self.sync(health=health())
        self.assertEqual(set(self.ledger()), set(shapes["ledger"]["required"]) | {"waiterDown"})
        self.assertIn("waiterDown", shapes["ledger"]["optional"])
        self.assertEqual(set(self.row("bot-b")), set(shapes["chatRow"]["required"]) | {"waiterDown"})
        self.assertIn("waiterDown", shapes["chatRow"]["optional"])


class UnlistedCommanderTests(WaiterCase):
    bots = ("bot-c",)

    def test_a_commander_with_no_chat_row_gets_none_invented(self) -> None:
        self.sync(health=health())
        self.assertEqual(self.ledger()["waiterDown"], {"since": SINCE})
        rows = json.loads(self.served(CHATS_PATH))
        self.assertEqual(sorted(row["bot"]["id"] for row in rows), ["bot-a", "bot-c"])
        self.assertNotIn(b"waiter", self.served(CHATS_PATH))


if __name__ == "__main__":
    unittest.main()
