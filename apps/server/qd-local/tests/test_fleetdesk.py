import hashlib
import json
import os
import sys
import threading
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fleetbridge import SockFailedError

import support

TOKEN = "hold-token-7f3a9c1e5b2d4f60"
CARD_ID = f"fleet:{support.LEDGER_A}:3:card-a42-3"
ASK_ID = f"{support.LEDGER_A}:3:a42"
KEY = "request-key-0001"
SINCE = "2026-12-10T08:00:00Z"


class DeskCase(unittest.TestCase):
    read_only = False

    def setUp(self) -> None:
        self.home = support.Home(read_only=self.read_only)
        self.addCleanup(self.home.close)
        self.home.login()
        self.card = support.card()
        self.fleet_dir = self._project()

    def _project(self, **changes: Any) -> Path:
        asks = changes.pop("asks", [support.ask(held=self.card)])
        document = support.snapshot(asks=asks, **changes)
        fleet_dir = support.write_projection(self.home.sfleet, "main", document)
        self.home.fleet.tick()
        return fleet_dir

    def _tokens(self) -> None:
        row = {
            "raw_card_id": "card-a42-3",
            "rev": 3,
            "offer_hash": self.card["offer_hash"],
            "hold_token": TOKEN,
        }
        support.write_tokens(self.fleet_dir, {"tokens": [row]})

    def _answer(
        self,
        pick: str = "A",
        key: str = KEY,
        *,
        rev: int = 3,
        note: str = "",
        card_id: str = CARD_ID,
        offer_hash: str | None = None,
    ) -> support.Reply:
        body = {
            "rev": rev,
            "offerHash": self.card["offer_hash"] if offer_hash is None else offer_hash,
            "pick": pick,
            "note": note,
            "requestKey": key,
        }
        return self.home.call("POST", f"/captain/cards/{card_id}/answer", body)

    def _fleets(self) -> dict[str, Any]:
        reply = self.home.call("GET", "/captain/fleets")
        self.assertEqual(reply.status, 200)
        fleets: dict[str, Any] = reply.json
        return fleets

    def _plan(self, *replies: dict[str, Any] | Exception) -> None:
        self.home.transport.replies = list(replies)


class ViewTest(DeskCase):
    def test_asks_cards_projects_and_machines_are_built_from_the_projection(
        self,
    ) -> None:
        fleets = self._fleets()
        ask = fleets["asks"][0]
        self.assertEqual(ask["id"], ASK_ID)
        self.assertEqual((ask["askId"], ask["ledgerId"]), ("a42", support.LEDGER_A))
        self.assertEqual(ask["sort"], [1, 1, -2, 1796847000])
        self.assertEqual((ask["cardId"], ask["ledgerState"]), (CARD_ID, "current"))
        self.assertEqual((ask["stageName"], ask["waitingOn"]), ("review", "captain"))
        card = fleets["cards"][0]
        self.assertEqual((card["id"], card["answerState"]), (CARD_ID, "pending"))
        self.assertEqual((card["rev"], card["offerHash"]), (3, self.card["offer_hash"]))
        self.assertIsNone(card["answer"])
        self.assertEqual(card["origin"]["commander"], "bot-a")
        self.assertEqual(card["origin"]["commanderHome"], "local")
        self.assertEqual(card["origin"]["rawCardId"], "card-a42-3")
        self.assertEqual(card["origin"]["askId"], "a42")
        self.assertEqual(card["options"][0]["door"], "one_way")
        machine = fleets["machines"][0]
        self.assertEqual(machine["machineState"], "connected")
        self.assertEqual(machine["machineUid"], card["origin"]["machineUid"])
        self.assertEqual(
            machine["ledgers"],
            [
                {
                    "ledgerId": support.LEDGER_A,
                    "fleet": "main",
                    "ledgerState": "current",
                    "epoch": 3,
                    "seq": 10,
                    "actionableCount": 1,
                }
            ],
        )
        self.assertEqual(
            fleets["projects"],
            [
                {
                    "project": "workstation",
                    "counts": {"active": 0, "waiting": 1, "stalled": 0, "done": 0},
                    "lanes": [ASK_ID],
                }
            ],
        )

    def test_the_machine_uid_is_kept_in_a_private_file(self) -> None:
        first = self._fleets()["machines"][0]["machineUid"]
        path = self.home.home / "machine.json"
        self.assertEqual(json.loads(path.read_text())["machineUid"], first)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.home.reopen()
        self.home.login()
        self.assertEqual(self._fleets()["machines"][0]["machineUid"], first)

    def test_the_queue_is_sorted_by_the_exported_tuple_then_ask_and_ledger(
        self,
    ) -> None:
        self.home.register("bot-b")
        seat_card = {
            "op": "card",
            "seat_id": "bot-b",
            "card_id": "q1",
            "title": "Pick a colour",
            "body": "Which one?",
            "options": [{"key": "A", "label": "Red"}, {"key": "B", "label": "Blue"}],
            "sent_at_unix": 1_700_000_000,
        }
        self.assertTrue(self.home.seat(seat_card)["ok"])
        asks = [
            support.ask("b2", held=support.card("card-b2-1"), sort=[1, 1, 0, 50]),
            support.ask("b1", held=support.card("card-b1-1"), sort=[1, 1, 0, 50]),
            support.ask("z9", held=support.card("card-z9-1"), sort=[0, 9, 9, 9]),
            support.ask("w1", held=support.card("card-w1-1"), waiting_on="worker"),
            support.ask("n1", lifecycle="active", waiting_on="none"),
            support.ask("r1", held=support.card("card-r1-1"), sort=[1, 0, 5, 1]),
            support.ask("m1", held=support.card("card-m1-1"), sort=[1, 1, -3, 1]),
        ]
        self._project(asks=asks, seq=11)
        fleets = self._fleets()
        order = [entry["askId"] or entry["cardId"] for entry in fleets["queue"]]
        prefix = f"{support.LEDGER_A}:3:"
        self.assertEqual(
            order,
            [
                prefix + "z9",
                prefix + "r1",
                prefix + "m1",
                prefix + "b1",
                prefix + "b2",
                "seat:bot-b:q1",
            ],
        )
        seat_entry = fleets["queue"][-1]
        self.assertEqual(
            seat_entry,
            {
                "cardId": "seat:bot-b:q1",
                "kind": "seat",
                "sort": [1, 1, 0, 1_700_000_000],
                "askId": None,
                "ledgerId": None,
                "actionable": True,
            },
        )
        self.assertTrue(all(entry["actionable"] for entry in fleets["queue"]))
        self.assertEqual(fleets["machines"][0]["ledgers"][0]["actionableCount"], 5)
        self.assertEqual(len(fleets["cards"]), 6)
        counts = fleets["projects"][0]["counts"]
        self.assertEqual(counts, {"active": 1, "waiting": 6, "stalled": 0, "done": 0})

    def test_asks_that_tie_on_the_tuple_are_ordered_by_their_own_id_before_the_ledger(
        self,
    ) -> None:
        tied = [1, 1, -2, 1796847000]
        self._project(asks=[support.ask("a42", held=self.card, sort=tied)], seq=11)
        other = support.ask("a12", held=support.card("card-a12-1"), sort=tied)
        document = support.snapshot(support.LEDGER_B, fleet="other", asks=[other])
        support.write_projection(self.home.sfleet, "other", document)
        self.home.fleet.tick()
        order = [(entry["askId"].rsplit(":", 1)[-1], entry["ledgerId"]) for entry in self._fleets()["queue"]]
        self.assertEqual(order, [("a12", support.LEDGER_B), ("a42", support.LEDGER_A)])

    def test_a_ledger_that_is_not_current_has_nothing_actionable(self) -> None:
        self._project(lifecycle="paused", seq=11)
        fleets = self._fleets()
        self.assertEqual(fleets["queue"][0]["actionable"], False)
        ledger = fleets["machines"][0]["ledgers"][0]
        self.assertEqual((ledger["ledgerState"], ledger["actionableCount"]), ("down", 0))
        self.assertEqual(fleets["cards"][0]["ledgerState"], "down")

    def test_a_second_claim_of_a_ledger_shows_once_and_is_never_actionable(
        self,
    ) -> None:
        support.write_projection(self.home.sfleet, "copy", support.snapshot())
        self.home.fleet.tick()
        fleets = self._fleets()
        states = [row["ledgerState"] for row in fleets["machines"][0]["ledgers"]]
        self.assertEqual(states, ["claimed_twice", "claimed_twice"])
        self.assertEqual(len(fleets["asks"]), 1)
        self.assertEqual(fleets["queue"][0]["actionable"], False)

    def test_a_tick_adds_a_fleets_event_only_on_change(self) -> None:
        before = self.home.store.newest_seq()
        self.home.fleet.tick()
        self.assertEqual(self.home.store.newest_seq(), before)
        self._project(seq=11)
        newest = self.home.store.event(self.home.store.newest_seq())
        self.assertIsNotNone(newest)
        if newest is not None:
            self.assertEqual(newest.kind, "fleets")


class WaiterTest(DeskCase):
    def setUp(self) -> None:
        super().setUp()
        self.home.register("bot-a")
        self.home.register("bot-b")

    def _ledger(self) -> dict[str, Any]:
        ledger: dict[str, Any] = self._fleets()["machines"][0]["ledgers"][0]
        return ledger

    def _served(self) -> bytes:
        replies = [self.home.call("GET", target) for target in ("/captain/fleets", "/captain/api/chats")]
        self.assertEqual([reply.status for reply in replies], [200, 200])
        return b"".join(reply.body for reply in replies)

    def test_a_down_waiter_is_named_on_its_ledger_with_the_projection_since(self) -> None:
        self.assertNotIn("waiterDown", self._ledger())
        self._project(waiter="down", since=SINCE, seq=11)
        self.assertEqual(self._ledger()["waiterDown"], {"since": SINCE})
        self._project(seq=12)
        self.assertNotIn("waiterDown", self._ledger())

    def test_an_up_or_unconfirmed_waiter_is_never_named(self) -> None:
        for seq, waiter in enumerate(("up", "unconfirmed"), 11):
            with self.subTest(waiter=waiter):
                self._project(waiter=waiter, since=SINCE, seq=seq)
                self.assertEqual(self._ledger()["seq"], seq)
                self.assertNotIn(b"waiter", self._served())

    def test_a_restart_hides_a_down_waiter_in_its_grace_and_after_it(self) -> None:
        grace = self.home.clock() + 30
        self._project(lifecycle="restarting", grace_until=grace, waiter="down", since=SINCE, seq=11)
        self.assertEqual(self._ledger()["ledgerState"], "restarting")
        self.assertNotIn(b"waiter", self._served())
        self.home.clock.advance(30)
        self.assertEqual(self._ledger()["ledgerState"], "down")
        self.assertNotIn(b"waiter", self._served())

    def test_a_down_waiter_is_named_only_while_its_fleet_runs(self) -> None:
        for seq, lifecycle in enumerate(("down", "paused", "moved"), 11):
            with self.subTest(lifecycle=lifecycle):
                self._project(lifecycle=lifecycle, waiter="down", since=SINCE, seq=seq)
                self.assertEqual(self._ledger()["ledgerState"], "down")
                self.assertNotIn(b"waiter", self._served())
        self._project(waiter="down", since=SINCE, seq=14)
        ledger = self._ledger()
        self.assertEqual((ledger["ledgerState"], ledger["waiterDown"]), ("current", {"since": SINCE}))
        self.assertIn(b'"waiterDown":{"since":"' + SINCE.encode("ascii") + b'"}', self._served())

    def test_a_projection_with_no_health_or_a_bad_one_is_current_and_names_no_waiter(self) -> None:
        bad: tuple[object, ...] = (
            None,
            "down",
            ["down"],
            {},
            {"commander_waiter": "down"},
            {"commander_waiter": "down", "since": 7},
            {"commander_waiter": "down", "since": None},
            {"commander_waiter": ["down"], "since": SINCE},
        )
        documents = [{**support.snapshot(seq=seq), "health": health} for seq, health in enumerate(bad, 11)]
        bare = support.snapshot(seq=11 + len(bad))
        documents.append({key: value for key, value in bare.items() if key != "health"})
        for document in documents:
            with self.subTest(health=document.get("health", "absent")):
                support.write_projection(self.home.sfleet, "main", support.sealed(document))
                self.home.fleet.tick()
                ledger = self._ledger()
                self.assertEqual((ledger["ledgerState"], ledger["seq"]), ("current", document["seq"]))
                self.assertNotIn(b"waiter", self._served())


class NotCurrentTest(DeskCase):
    def test_answer_rank_and_fetch_proof_need_a_current_ledger(self) -> None:
        self._project(lifecycle="restarting", grace_until=self.home.clock() + 60, seq=11)
        rank = {"captainRank": 2, "requestKey": KEY}
        proof = {"proofSha256": "a" * 64, "requestKey": KEY}
        replies = (
            self._answer(),
            self.home.call("POST", f"/captain/asks/{ASK_ID}/rank", rank),
            self.home.call("POST", f"/captain/asks/{ASK_ID}/fetch-proof", proof),
        )
        for reply in replies:
            self.assertEqual(reply.status, 409)
            self.assertEqual(
                reply.json,
                {"error": "ledger_not_current", "ledgerState": "restarting"},
            )
        self.assertEqual(self.home.transport.calls, [])

    def test_every_other_state_refuses_too(self) -> None:
        self._project(lifecycle="down", seq=11)
        self.assertEqual(self._answer().json["ledgerState"], "down")
        document = {**support.snapshot(seq=12), "seq": 13}
        support.write_projection(self.home.sfleet, "main", document)
        self.assertEqual(self._answer().json["ledgerState"], "mismatch")
        (self.fleet_dir / "projection" / "fleet-1.json").unlink()
        self.assertEqual(self._answer().json["ledgerState"], "mismatch")
        self.assertEqual(self.home.transport.calls, [])

    def test_an_unknown_ledger_ask_or_card_is_not_found(self) -> None:
        other = CARD_ID.replace(support.LEDGER_A, support.LEDGER_B)
        self.assertEqual(self._answer(card_id=other).status, 404)
        gone = f"fleet:{support.LEDGER_A}:3:card-zz-1"
        self.assertEqual(self._answer(card_id=gone).status, 404)
        old_epoch = f"fleet:{support.LEDGER_A}:2:card-a42-3"
        self.assertEqual(self._answer(card_id=old_epoch).status, 404)
        rank = {"captainRank": 2, "requestKey": KEY}
        target = f"/captain/asks/{support.LEDGER_A}:3:zz/rank"
        self.assertEqual(self.home.call("POST", target, rank).status, 404)
        self.assertEqual(self.home.transport.calls, [])


class AnswerTest(DeskCase):
    def test_an_answer_goes_to_the_fleet_socket_and_is_recorded(self) -> None:
        self._tokens()
        self._plan({"result": "applied"})
        reply = self._answer(note="ship it")
        self.assertEqual(reply.status, 200)
        self.assertEqual(
            reply.json,
            {
                "requestKey": KEY,
                "answerState": "applied",
                "detail": {},
                "csrf": self.home.csrf,
            },
        )
        self.assertEqual(
            self.home.transport.calls,
            [
                {
                    "op": "card_resolve",
                    "ledger_id": support.LEDGER_A,
                    "epoch": 3,
                    "ask_id": "a42",
                    "raw_card_id": "card-a42-3",
                    "expected_rev": 3,
                    "expected_offer_hash": self.card["offer_hash"],
                    "local_hold_token": TOKEN,
                    "option_key": "A",
                    "note": "ship it",
                    "note_sha256": hashlib.sha256(b"ship it").hexdigest(),
                    "request_key": KEY,
                }
            ],
        )
        card = self._fleets()["cards"][0]
        self.assertEqual(card["answerState"], "applied")
        self.assertEqual(card["answer"]["requestKey"], KEY)
        self.assertEqual(card["answer"]["commandKind"], "card_resolve")
        self.assertEqual(card["answer"]["at"], int(self.home.clock()))
        self.assertEqual(self._fleets()["queue"], [])
        newest = self.home.store.event(self.home.store.newest_seq())
        self.assertIsNotNone(newest)
        if newest is not None:
            self.assertEqual((newest.kind, newest.entity_id), ("answer", KEY + ":applied"))

    def test_a_missing_token_is_sent_as_null(self) -> None:
        self._plan({"result": "applied"})
        self._answer()
        self.assertIsNone(self.home.transport.calls[0]["local_hold_token"])
        self.assertIn("local_hold_token", self.home.transport.calls[0])

    def test_the_more_input_note_reaches_the_fleet_socket_word_for_word(self) -> None:
        note = "Use the staging bucket first.\nDo not touch prod \u2713"
        held = (
            ("plan_propose", support.card(), "A"),
            ("needs_human", support.card("card-a42-4", 4, door="two_way"), "B"),
        )
        for number, (kind, card, pick) in enumerate(held):
            with self.subTest(kind):
                self.card = card
                self._project(seq=10 + number)
                self._plan({"result": "applied"})
                card_id = f"fleet:{support.LEDGER_A}:3:{card['raw_card_id']}"
                reply = self._answer(pick, f"request-key-2{number:03d}", rev=card["rev"], note=note, card_id=card_id)
                self.assertEqual((reply.status, reply.json["answerState"]), (200, "applied"))
                sent = self.home.transport.calls[-1]
                self.assertEqual((sent["op"], sent["raw_card_id"]), ("card_resolve", card["raw_card_id"]))
                self.assertEqual((sent["option_key"], sent["note"]), (pick, note))
                self.assertEqual(sent["note_sha256"], hashlib.sha256(note.encode("utf-8")).hexdigest())

    def test_a_refusal_keeps_the_reason_the_fleet_gave(self) -> None:
        refusal = {"ok": False, "error": "actor_refused", "result": "rejected", "detail": {"reason": "actor_refused"}}
        self._plan(refusal)
        reply = self._answer()
        self.assertEqual((reply.status, reply.json["answerState"]), (200, "rejected"))
        self.assertEqual(reply.json["detail"], {"result": "rejected", "reason": "actor_refused"})
        self.assertEqual(self._fleets()["cards"][0]["answer"]["detail"], reply.json["detail"])

    def test_a_one_way_answer_is_refused_when_the_token_file_cannot_be_trusted(
        self,
    ) -> None:
        path = self.fleet_dir / "projection" / "hold-tokens.json"
        os.mkfifo(path, 0o600)
        reply = support.promptly(self._answer, path)
        self.assertEqual((reply.status, reply.json), (503, {"error": "unavailable"}))
        self.assertEqual(self.home.transport.calls, [])
        self.assertIsNone(self.home.store.card(CARD_ID))
        self._plan({"result": "applied"})
        two_way = support.promptly(lambda: self._answer("B", "request-key-0002"), path)
        self.assertEqual(two_way.json["answerState"], "applied")
        self.assertIsNone(self.home.transport.calls[0]["local_hold_token"])

    def test_the_same_key_and_payload_replays_without_a_second_call(self) -> None:
        self._plan({"result": "applied"})
        first = self._answer()
        again = self._answer()
        self.assertEqual(again.json, first.json)
        self.assertEqual(len(self.home.transport.calls), 1)

    def test_the_same_key_with_another_payload_is_a_conflict(self) -> None:
        self._plan({"result": "applied"})
        self._answer()
        for reply in (self._answer("B"), self._answer(note="changed")):
            self.assertEqual((reply.status, reply.json), (409, {"error": "key_conflict"}))
        self.assertEqual(len(self.home.transport.calls), 1)

    def test_a_conflict_named_by_the_fleet_is_a_409(self) -> None:
        self._plan({"result": "key_conflict"})
        reply = self._answer()
        self.assertEqual((reply.status, reply.json), (409, {"error": "key_conflict"}))
        self.assertEqual(self._answer().status, 409)
        self.assertEqual(len(self.home.transport.calls), 1)

    def test_a_terminal_outcome_survives_a_restart(self) -> None:
        self._plan({"result": "applied"})
        first = self._answer().json
        self.home.reopen()
        self.home.login()
        self.home.fleet.tick()
        again = self._answer().json
        self.assertEqual(again["answerState"], first["answerState"])
        self.assertEqual(self.home.transport.calls[1:], [])
        self.assertEqual(self._fleets()["cards"][0]["answerState"], "applied")

    def test_an_old_rev_or_offer_is_superseded_before_any_call(self) -> None:
        for reply in (self._answer(rev=2), self._answer(offer_hash="0" * 64)):
            self.assertEqual(reply.status, 409)
            self.assertEqual(reply.json, {"error": "hold_superseded", "currentRev": 3})
        self.assertEqual(self.home.transport.calls, [])
        self.assertEqual(self._fleets()["cards"][0]["answerState"], "pending")

    def test_a_superseded_reply_is_a_409_and_is_recorded(self) -> None:
        self._plan({"result": "hold_superseded", "current_rev": 4})
        reply = self._answer()
        self.assertEqual(reply.status, 409)
        self.assertEqual(reply.json, {"error": "hold_superseded", "currentRev": 4})
        stored = self.home.store.card(CARD_ID)
        self.assertIsNotNone(stored)
        if stored is not None:
            self.assertEqual(stored.state, "superseded")
        self.assertEqual(self._answer().json, reply.json)
        self.assertEqual(len(self.home.transport.calls), 1)
        self.card = support.card(rev=4)
        self._project(seq=11)
        shown = self._fleets()["cards"][0]
        self.assertEqual((shown["rev"], shown["answerState"]), (4, "pending"))
        self._plan({"result": "applied"})
        fresh = self._answer(key="request-key-0002", rev=4)
        self.assertEqual(fresh.json["answerState"], "applied")

    def test_already_resolved_names_the_first_resolver(self) -> None:
        self._plan({"result": "already_resolved", "by": "cli", "option": "B", "at": "14:05"})
        reply = self._answer()
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.json["answerState"], "already_resolved")
        self.assertEqual(reply.json["detail"], {"by": "cli", "option": "B", "at": "14:05"})
        self.assertEqual(self._fleets()["cards"][0]["answerState"], "already_resolved")

    def test_a_second_key_on_an_applied_card_is_already_resolved_locally(self) -> None:
        self._plan({"result": "applied"})
        self._answer()
        reply = self._answer("B", "request-key-0002")
        self.assertEqual(reply.json["answerState"], "already_resolved")
        self.assertEqual(reply.json["detail"]["option"], "A")
        self.assertEqual(len(self.home.transport.calls), 1)
        self.assertEqual(self._answer().json["answerState"], "applied")

    def test_expired_voided_and_other_results_are_reported_as_such(self) -> None:
        results = (
            ("expired", "expired"),
            ("voided", "voided"),
            ("refused_by_policy", "rejected"),
        )
        for number, (result, state) in enumerate(results):
            self._plan({"result": result})
            reply = self._answer(key=f"request-key-1{number:03d}")
            self.assertEqual((reply.status, reply.json["answerState"]), (200, state))

    def test_a_dropped_connection_is_fenced_and_the_fence_result_recorded(self) -> None:
        self._plan(SockFailedError("dropped"), {"result": "voided"})
        reply = self._answer()
        self.assertEqual((reply.status, reply.json["answerState"]), (200, "voided"))
        self.assertEqual(
            self.home.transport.calls[1],
            {
                "op": "card_resolve_fence",
                "target_request_key": KEY,
                "void_if_absent": True,
            },
        )
        self._plan(SockFailedError("dropped"), {"result": "applied"})
        late = self._answer(key="request-key-0002")
        self.assertEqual(late.json["answerState"], "applied")
        self.assertEqual(len(self.home.transport.calls), 4)

    def test_an_unknown_outcome_is_settled_by_a_fence_on_retry(self) -> None:
        self._plan(SockFailedError("dropped"), SockFailedError("dropped"))
        reply = self._answer()
        self.assertEqual((reply.status, reply.json["answerState"]), (200, "unknown"))
        self.assertEqual(self._fleets()["cards"][0]["answerState"], "unknown")
        self.assertEqual([entry["cardId"] for entry in self._fleets()["queue"]], [CARD_ID])
        self._plan({"result": "applied"})
        settled = self._answer()
        self.assertEqual(settled.json["answerState"], "applied")
        self.assertEqual(self.home.transport.calls[-1]["op"], "card_resolve_fence")
        self.assertEqual([call["op"] for call in self.home.transport.calls].count("card_resolve"), 1)

    def test_an_open_card_stays_in_the_queue_until_an_answer_resolves_it(self) -> None:
        results = (
            ("voided", "voided"),
            ("expired", "expired"),
            ("refused_by_policy", "rejected"),
        )
        for number, (result, state) in enumerate(results):
            with self.subTest(state):
                self._plan({"result": result})
                self._answer(key=f"request-key-3{number:03d}")
                fleets = self._fleets()
                ledger = fleets["machines"][0]["ledgers"][0]
                self.assertEqual(fleets["cards"][0]["answerState"], state)
                self.assertEqual([entry["cardId"] for entry in fleets["queue"]], [CARD_ID])
                self.assertEqual((fleets["queue"][0]["actionable"], ledger["actionableCount"]), (True, 1))
        self._plan({"result": "applied"})
        self._answer(key="request-key-3999")
        fleets = self._fleets()
        self.assertEqual(fleets["queue"], [])
        self.assertEqual(fleets["machines"][0]["ledgers"][0]["actionableCount"], 0)

    def test_a_pick_that_is_no_option_or_a_bad_field_is_refused(self) -> None:
        self.assertEqual(self._answer("Z").status, 400)
        self.assertEqual(self._answer(key="short").status, 400)
        self.assertEqual(self._answer(note="x" * 4001).status, 400)
        body = {
            "rev": "3",
            "offerHash": self.card["offer_hash"],
            "pick": "A",
            "note": "",
            "requestKey": KEY,
        }
        target = f"/captain/cards/{CARD_ID}/answer"
        self.assertEqual(self.home.call("POST", target, body).status, 400)
        self.assertEqual(self.home.transport.calls, [])


class HoldTokenLeakTest(DeskCase):
    def _everything(self) -> bytes:
        self.home.store._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        seen = [path.read_bytes() for path in self.home.home.rglob("*") if path.is_file()]
        for table in ("cards", "stream_events", "messages", "preferences", "kv"):
            rows = self.home.store._db.execute(f"SELECT * FROM {table}").fetchall()
            seen.append(json.dumps(rows).encode("utf-8"))
        return b"\n".join(seen)

    def test_the_hold_token_reaches_only_the_fleet_socket(self) -> None:
        self._tokens()
        echoed = {"result": "hold_superseded", "current_rev": 3, "hold_token": TOKEN}
        self._plan(
            echoed,
            {"result": TOKEN, "local_hold_token": TOKEN},
            {"result": "expired", "by": TOKEN, "option": {"t": TOKEN}},
            SockFailedError(TOKEN),
            {"result": "applied", "detail": TOKEN},
        )
        replies = [self._answer(key=f"request-key-2{number:03d}") for number in range(4)]
        self.assertEqual(
            [call.get("local_hold_token") for call in self.home.transport.calls],
            [TOKEN, TOKEN, TOKEN, TOKEN, None],
        )
        replies.append(self.home.call("GET", "/captain/fleets"))
        replies.append(self.home.call("GET", "/captain/cards"))
        replies.append(self.home.call("GET", "/captain/api/meta"))
        for reply in replies:
            self.assertNotIn(TOKEN.encode(), reply.body)
            self.assertNotIn(TOKEN, json.dumps(reply.headers))
        self.assertNotIn(TOKEN.encode(), self._everything())
        frames = self.home.feed.frames("1", threading.Event())
        heard = b"".join(next(frames) for _ in range(4))
        self.assertIn(b"event: answer", heard)
        self.assertNotIn(TOKEN.encode(), heard)


class ReadOnlyTest(DeskCase):
    read_only = True

    def test_the_policy_is_read_only(self) -> None:
        meta = self.home.call("GET", "/captain/api/meta").json
        self.assertEqual(meta["oneWayPolicy"], "read-only")

    def test_a_one_way_option_is_refused_without_a_call(self) -> None:
        self._tokens()
        reply = self._answer("A")
        self.assertEqual(reply.status, 403)
        self.assertEqual(reply.json, {"error": "read_only_decisions"})
        self.assertEqual(self.home.transport.calls, [])
        self.assertIsNone(self.home.store.card(CARD_ID))

    def test_a_two_way_option_still_works(self) -> None:
        self._plan({"result": "applied"})
        reply = self._answer("B")
        self.assertEqual((reply.status, reply.json["answerState"]), (200, "applied"))
        self.assertEqual(self.home.transport.calls[0]["option_key"], "B")

    def test_an_option_without_a_door_takes_the_door_of_its_ask(self) -> None:
        options = [{"key": "A", "label": "Go"}]
        self.card = {**support.card(), "options": options}
        self._project(seq=11)
        self.assertEqual(self._answer("A").status, 403)


class PolicyTest(DeskCase):
    def test_the_default_policy_is_deterministic_local(self) -> None:
        meta = self.home.call("GET", "/captain/api/meta").json
        self.assertEqual(meta["oneWayPolicy"], "deterministic-local")


class RankTest(DeskCase):
    def _rank(self, rank: Any = 2, key: str = KEY) -> support.Reply:
        body = {"captainRank": rank, "requestKey": key}
        return self.home.call("POST", f"/captain/asks/{ASK_ID}/rank", body)

    def test_a_rank_edit_goes_to_the_fleet_socket(self) -> None:
        self._plan({"result": "applied"})
        reply = self._rank()
        self.assertEqual(reply.status, 200)
        self.assertEqual(
            reply.json,
            {
                "requestKey": KEY,
                "answerState": "applied",
                "detail": {},
                "csrf": self.home.csrf,
            },
        )
        self.assertEqual(
            self.home.transport.calls,
            [
                {
                    "op": "rank_edit",
                    "ledger_id": support.LEDGER_A,
                    "epoch": 3,
                    "ask_id": "a42",
                    "captain_rank": 2,
                    "request_key": KEY,
                }
            ],
        )

    def test_a_dropped_rank_edit_is_fenced(self) -> None:
        self._plan(SockFailedError("dropped"), {"result": "voided"})
        self.assertEqual(self._rank().json["answerState"], "voided")
        self._plan(SockFailedError("dropped"), SockFailedError("dropped"))
        self.assertEqual(self._rank(key="request-key-0002").json["answerState"], "unknown")

    def test_a_conflict_or_a_bad_rank_is_refused(self) -> None:
        self._plan({"result": "key_conflict"})
        self.assertEqual(self._rank().status, 409)
        for rank in ("2", 2.5, True, None, 2**40):
            self.assertEqual(self._rank(rank).status, 400)
        self.assertEqual(len(self.home.transport.calls), 1)


class FetchProofTest(DeskCase):
    def setUp(self) -> None:
        super().setUp()
        self.data = support.png()
        self.sha256 = hashlib.sha256(self.data).hexdigest()
        self.card = support.card(proofs=[support.proof(self.data)])
        self._project(seq=11)
        self.proofs = self.fleet_dir / "bucket" / "tasks" / "a42" / "proofs"
        self.proofs.mkdir(parents=True)

    def _fetch(self, sha256: str | None = None, key: str = KEY) -> support.Reply:
        body = {"proofSha256": sha256 or self.sha256, "requestKey": key}
        return self.home.call("POST", f"/captain/asks/{ASK_ID}/fetch-proof", body)

    def test_a_listed_proof_is_stored_byte_exact_without_the_fleet_socket(self) -> None:
        (self.proofs / f"shot-{self.sha256[:12]}.png").write_bytes(self.data)
        self.assertFalse(self._fleets()["cards"][0]["proof"][0]["available"])
        reply = self._fetch()
        self.assertEqual(reply.status, 200)
        self.assertEqual(
            reply.json,
            {
                "requestKey": KEY,
                "answerState": "applied",
                "detail": {"sha256": self.sha256, "available": True},
                "csrf": self.home.csrf,
            },
        )
        self.assertEqual(self.home.transport.calls, [])
        self.assertTrue(self.home.store.has_grant(self.sha256, f"fleet:{support.LEDGER_A}"))
        self.assertTrue(self._fleets()["cards"][0]["proof"][0]["available"])
        served = self.home.call("GET", f"/captain/media/{self.sha256}?realm=fleet%3A{support.LEDGER_A}")
        self.assertEqual(served.content(), self.data)
        self.assertEqual(self._fetch(key="request-key-0002").json["answerState"], "applied")

    def test_a_fetched_proof_is_attached_and_the_seat_then_holds_it(self) -> None:
        self.home.register("bot-a")
        self.home.register("bot-b")
        (self.proofs / f"shot-{self.sha256[:12]}.png").write_bytes(self.data)
        body = {"text": "See the proof", "clientId": "c1", "attachments": [{"sha256": self.sha256, "name": "shot.png"}]}
        target = "/captain/api/chat/bot-a/send"
        unheld = self.home.call("POST", target, body)
        self.assertEqual((unheld.status, unheld.json), (422, {"error": "attachment"}))
        self.assertEqual(self._fetch().json["answerState"], "applied")
        sent = self.home.call("POST", target, body)
        self.assertEqual((sent.status, [item["sha256"] for item in sent.json["attachments"]]), (200, [self.sha256]))
        self.assertTrue(self.home.store.has_grant(self.sha256, "seat:bot-a"))
        self.assertFalse(self.home.store.has_grant(self.sha256, "seat:bot-b"))
        self.assertFalse(self.home.store.has_grant(self.sha256, "captain"))

    def test_a_file_under_a_fleet_name_no_ledger_backs_is_not_attached(self) -> None:
        self.home.register("bot-a")
        self.home.store.add_blob(self.sha256, "image/png", len(self.data), f"fleet:{support.LEDGER_B}")
        body = {"text": "See the proof", "clientId": "c1", "attachments": [{"sha256": self.sha256, "name": "shot.png"}]}
        refused = self.home.call("POST", "/captain/api/chat/bot-a/send", body)
        self.assertEqual((refused.status, refused.json), (422, {"error": "attachment"}))
        self.assertFalse(self.home.store.has_grant(self.sha256, "seat:bot-a"))

    def test_a_proof_that_is_not_in_the_manifest_is_not_found(self) -> None:
        other = hashlib.sha256(b"other").hexdigest()
        (self.proofs / f"x-{other[:12]}.txt").write_bytes(b"other")
        reply = self._fetch(other)
        self.assertEqual((reply.status, reply.json), (404, {"error": "not_found"}))
        self.assertIsNone(self.home.store.blob(other))

    def test_an_absent_or_altered_file_is_rejected(self) -> None:
        absent = self._fetch()
        self.assertEqual(absent.json["answerState"], "rejected")
        self.assertEqual(absent.json["detail"], {"reason": "absent"})
        (self.proofs / f"shot-{self.sha256[:12]}.png").write_bytes(self.data + b"x")
        altered = self._fetch(key="request-key-0002")
        self.assertEqual(altered.json["answerState"], "rejected")
        self.assertEqual(altered.json["detail"], {"reason": "proof_mismatch"})
        self.assertIsNone(self.home.store.blob(self.sha256))
        self.assertFalse(self._fleets()["cards"][0]["proof"][0]["available"])
        self.assertEqual(self.home.transport.calls, [])

    def test_a_fifo_in_place_of_the_proof_is_rejected_without_waiting(self) -> None:
        path = self.proofs / f"shot-{self.sha256[:12]}.png"
        os.mkfifo(path, 0o600)
        reply = support.promptly(self._fetch, path)
        self.assertEqual(
            (reply.json["answerState"], reply.json["detail"]),
            ("rejected", {"reason": "absent"}),
        )
        self.assertIsNone(self.home.store.blob(self.sha256))

    def test_a_path_in_place_of_a_hash_is_refused(self) -> None:
        for value in ("../../../etc/hosts", "/etc/hosts", "a" * 63, 5):
            body = {"proofSha256": value, "requestKey": KEY}
            target = f"/captain/asks/{ASK_ID}/fetch-proof"
            self.assertEqual(self.home.call("POST", target, body).status, 400)
        extra = {"proofSha256": self.sha256, "requestKey": KEY, "path": "/etc/hosts"}
        target = f"/captain/asks/{ASK_ID}/fetch-proof"
        self.assertEqual(self.home.call("POST", target, extra).status, 400)


class SeatCardTest(DeskCase):
    def setUp(self) -> None:
        super().setUp()
        self.home.register("bot-b")
        request = {
            "op": "card",
            "seat_id": "bot-b",
            "card_id": "q1",
            "title": "Pick a colour",
            "body": "Which one?",
            "options": [{"key": "A", "label": "Red"}, {"key": "B", "label": "Blue"}],
            "sent_at_unix": 1_700_000_000,
        }
        self.assertEqual(self.home.seat(request), {"ok": True, "card_id": "seat:bot-b:q1"})
        self.assertEqual(self.home.seat(request)["ok"], True)

    def _pick(self, pick: str, key: str = KEY, note: str = "") -> support.Reply:
        return self._answer(pick, key, rev=1, note=note, card_id="seat:bot-b:q1", offer_hash="")

    def test_the_card_is_listed_once(self) -> None:
        cards = self.home.call("GET", "/captain/cards").json["cards"]
        self.assertEqual(
            cards,
            [
                {
                    "id": "seat:bot-b:q1",
                    "answerState": "pending",
                    "seatId": "bot-b",
                    "sentAt": 1_700_000_000,
                    "sort": [1, 1, 0, 1_700_000_000],
                    "title": "Pick a colour",
                    "body": "Which one?",
                    "options": [
                        {"key": "A", "label": "Red"},
                        {"key": "B", "label": "Blue"},
                    ],
                }
            ],
        )

    def test_an_answer_marks_the_card_and_tells_the_seat(self) -> None:
        reply = self._pick("B", note="the darker one")
        self.assertEqual((reply.status, reply.json["answerState"]), (200, "applied"))
        cards = self.home.call("GET", "/captain/cards").json["cards"]
        self.assertEqual(cards[0]["answerState"], "applied")
        inbox = self.home.seat({"op": "inbox", "seat_id": "bot-b"})["messages"]
        self.assertEqual(len(inbox), 1)
        self.assertIn("B (Blue)", inbox[0]["text"])
        self.assertIn("Pick a colour", inbox[0]["text"])
        self.assertIn("the darker one", inbox[0]["text"])
        self.assertEqual(self.home.transport.calls, [])
        self.assertEqual(self._pick("B", note="the darker one").json, reply.json)
        self.assertEqual(self._pick("A").status, 409)
        late = self._pick("A", "request-key-0002")
        self.assertEqual(late.json["answerState"], "already_resolved")
        self.assertEqual(late.json["detail"]["option"], "B")
        inbox = self.home.seat({"op": "inbox", "seat_id": "bot-b"})["messages"]
        self.assertEqual(len(inbox), 1)
        seat_queue = [e for e in self._fleets()["queue"] if e["kind"] == "seat"]
        self.assertEqual(seat_queue, [])

    def test_an_unknown_pick_or_card_is_refused(self) -> None:
        self.assertEqual(self._pick("Z").status, 400)
        reply = self._answer("A", card_id="seat:bot-b:q2", rev=1)
        self.assertEqual(reply.status, 404)

    def test_a_note_that_cannot_be_stored_as_text_is_refused_and_leaves_the_card_open(self) -> None:
        for note in ("before\x00after", "half a \ud83d pair"):
            with self.subTest(note=note):
                reply = self._pick("B", note=note)
                self.assertEqual((reply.status, reply.json), (400, {"error": "bad_request"}))
        self.assertEqual(self.home.call("GET", "/captain/cards").json["cards"][0]["answerState"], "pending")
        self.assertEqual(self.home.seat({"op": "inbox", "seat_id": "bot-b"})["messages"], [])


if __name__ == "__main__":
    unittest.main()
