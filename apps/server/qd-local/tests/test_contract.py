import hashlib
import re
import sys
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from localguard import SESSION_COOKIE
from localroutes import BODIES, ROUTES, SESSION
from localwire import FEATURES, THEMES
from media_rules import MEDIA_CSP

import support

CARD_ID = f"fleet:{support.LEDGER_A}:3:card-a42-3"
ASK_ID = f"{support.LEDGER_A}:3:a42"
REQUESTS = {
    "preferences": ("PUT", "/captain/api/preferences"),
    "answer": ("POST", "/captain/cards/{id}/answer"),
    "rank": ("POST", "/captain/asks/{id}/rank"),
    "fetchProof": ("POST", "/captain/asks/{id}/fetch-proof"),
    "send": ("POST", "/captain/api/chat/{seat_id}/send"),
    "forward": ("POST", "/captain/api/chat/{seat_id}/forward"),
}


class ContractCase(unittest.TestCase):
    def setUp(self) -> None:
        self.contract = support.contract()
        self.shapes = self.contract["shapes"]
        self.home = support.Home()
        self.addCleanup(self.home.close)
        self.home.register("bot-a")
        self.home.register("bot-b")
        self.home.login()
        self.data = b"proof log\n"
        held = support.card(proofs=[support.proof(self.data)])
        document = support.snapshot(asks=[support.ask(held=held)])
        self.offer_hash = held["offer_hash"]
        support.write_projection(self.home.sfleet, "main", document)
        self.home.fleet.tick()

    def _keys(self, value: Any, shape: str) -> None:
        wanted = self.shapes[shape]
        if isinstance(wanted, list):
            self.assertEqual(sorted(value), sorted(wanted), shape)
            return
        required, optional = set(wanted["required"]), set(wanted["optional"])
        self.assertLessEqual(required, set(value), shape)
        self.assertLessEqual(set(value), required | optional, shape)

    def _get(self, target: str) -> Any:
        reply = self.home.call("GET", target)
        self.assertEqual(reply.status, 200, target)
        return reply.json


class StaticTest(ContractCase):
    def test_the_served_route_table_is_the_contract_table(self) -> None:
        listed = [tuple(route) for route in self.contract["routes"]]
        self.assertEqual(list(ROUTES), listed)
        self.assertNotIn(SESSION, listed)

    def test_every_contract_route_is_answered(self) -> None:
        fills = {"{id}": CARD_ID, "{seat_id}": "bot-a", "{sha256}": "a" * 64}
        for method, template in self.contract["routes"]:
            target = template
            for name, value in fills.items():
                target = target.replace(name, value)
            if "/asks/" in target:
                target = target.replace(CARD_ID, ASK_ID)
            reply = self.home.call(method, target, None if method == "GET" else {})
            with self.subTest(target=target):
                self.assertNotIn(reply.status, (405, 421, 401))
                if reply.status == 404:
                    self.assertIn("/captain/media/", target)

    def test_request_key_sets_match(self) -> None:
        for name, route in REQUESTS.items():
            wanted = self.contract["requests"][name]
            required, optional = BODIES[route]
            if isinstance(wanted, list):
                self.assertEqual((set(required), set(optional)), (set(wanted), set()))
            else:
                self.assertEqual(set(required), set(wanted["required"]), name)
                self.assertEqual(set(optional), set(wanted["optional"]), name)
        self.assertEqual(len(BODIES), len(REQUESTS) + 1)

    def test_vocabularies_match(self) -> None:
        self.assertEqual(list(FEATURES), self.contract["features"])
        self.assertEqual(list(THEMES), self.contract["themes"])
        self.assertEqual(MEDIA_CSP, self.contract["mediaCsp"])
        self.assertEqual(self.contract["auth"]["local"], "loopback-cookie")
        self.assertIn("local", self.contract["modes"])
        self.assertEqual(SESSION_COOKIE, "qd-local-session")

    def test_error_codes_carry_the_contract_status(self) -> None:
        errors = self.contract["errors"]
        self.home.say("bot-a", "one", "k1")
        seen = {
            "session": self.home.call("GET", "/captain/api/meta", session=False),
            "not_found": self.home.call("GET", "/captain/media/" + "0" * 64),
            "misdirected": self.home.raw("GET", "/", [("Host", "example.test")]),
            "forbidden": self.home.call("GET", "/captain/api/meta", headers={"Sec-Fetch-Site": "cross-site"}),
            "bad_request": self.home.call("PUT", "/captain/api/preferences", {"theme": "blue"}),
            "key_conflict": self.home.call("POST", "/captain/api/chat/bot-a/send", {"text": "two", "clientId": "k1"}),
            "too_large": self.home.call(
                "PUT",
                "/captain/api/preferences",
                {"theme": "dark"},
                headers={"Content-Length": "9999999"},
            ),
        }
        for code, reply in seen.items():
            self.assertEqual((reply.status, reply.json["error"]), (errors[code], code))


class ErrorCodeTest(unittest.TestCase):
    def test_every_refusal_in_the_source_uses_a_contract_status(self) -> None:
        errors = support.contract()["errors"]
        raised = re.compile(r'RefusedError\(\s*(\d{3}),\s*"([a-z_]+)"')
        local_only = {"quote": 422, "method_not_allowed": 405}
        found: dict[str, set[int]] = {}
        for path in sorted(support.SOURCE.glob("*.py")):
            for status, code in raised.findall(path.read_text(encoding="utf-8")):
                found.setdefault(code, set()).add(int(status))
        self.assertGreater(len(found), 10)
        for code, statuses in found.items():
            wanted = errors.get(code, local_only.get(code))
            self.assertEqual(statuses, {wanted}, code)


class ShapeTest(ContractCase):
    def test_meta(self) -> None:
        meta = self._get("/captain/api/meta")
        self._keys(meta, "meta")
        self.assertEqual((meta["mode"], meta["auth"]), ("local", "loopback-cookie"))
        self.assertIn(meta["oneWayPolicy"], self.contract["oneWayPolicies"])
        self.assertEqual(meta["features"], self.contract["features"])
        self.assertEqual(meta["csrf"], self.home.csrf)
        self._keys(meta["preferences"], "preferences")
        self.assertEqual(len(meta["machines"]), 1)
        machine = meta["machines"][0]
        self._keys(machine, "machine")
        self.assertIn(machine["machineState"], self.contract["machineStates"])
        self.assertIsNotNone(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", machine["heardAt"]))
        self.assertIsNotNone(re.fullmatch(r"[0-9a-f-]{36}", machine["machineUid"]))
        self.assertNotIn(".", machine["label"])
        for ledger in machine["ledgers"]:
            self._keys(ledger, "ledger")
            self.assertIn(ledger["ledgerState"], self.contract["ledgerStatePrecedence"])

    def test_preferences_reply(self) -> None:
        self._keys(self._get("/captain/api/preferences"), "preferencesReply")
        reply = self.home.call("PUT", "/captain/api/preferences", {"theme": "dark"})
        self._keys(reply.json, "preferencesReply")
        self._keys(reply.json["preferences"], "preferences")
        self.assertIn(reply.json["preferences"]["theme"], self.contract["themes"])

    def test_fleets_asks_cards_projects_and_queue(self) -> None:
        self.home.seat(
            {
                "op": "card",
                "seat_id": "bot-a",
                "card_id": "q1",
                "title": "Pick",
                "body": "Which?",
                "options": [{"key": "A", "label": "Yes"}],
                "sent_at_unix": 5,
            }
        )
        fleets = self._get("/captain/fleets")
        self._keys(fleets, "fleets")
        self.assertEqual(fleets["csrf"], self.home.csrf)
        self._keys(fleets["machines"][0], "machine")
        ask = fleets["asks"][0]
        self._keys(ask, "ask")
        self.assertIsNotNone(re.fullmatch(self.contract["askIdPattern"], ask["id"]))
        self.assertEqual(len(ask["sort"]), 4)
        project = fleets["projects"][0]
        self._keys(project, "project")
        self._keys(project["counts"], "projectCounts")
        self.assertEqual(len(fleets["queue"]), 2)
        for entry in fleets["queue"]:
            self._keys(entry, "queueEntry")
            self.assertIn(entry["kind"], ("fleet", "seat"))
        card = fleets["cards"][0]
        self._keys(card, "fleetCard")
        self._keys(card["origin"], "origin")
        self._keys(card["proof"][0], "proof")
        self.assertIsNotNone(re.fullmatch(self.contract["fleetCardIdPattern"], card["id"]))
        self.assertIn(card["answerState"], self.contract["answerStates"])
        self.assertIsInstance(card["origin"]["commander"], str)

    def test_a_recorded_answer_and_the_command_replies(self) -> None:
        self.home.transport.replies = [{"result": "applied"}, {"result": "applied"}]
        body = {
            "rev": 3,
            "offerHash": self.offer_hash,
            "pick": "A",
            "note": "",
            "requestKey": "request-key-0001",
        }
        answered = self.home.call("POST", f"/captain/cards/{CARD_ID}/answer", body)
        self.assertEqual(answered.status, 200)
        self._keys(answered.json, "commandReply")
        self.assertIsNotNone(re.fullmatch(self.contract["requestKeyPattern"], answered.json["requestKey"]))
        card = self._get("/captain/fleets")["cards"][0]
        self._keys(card["answer"], "answer")
        self.assertIn(card["answer"]["answerState"], self.contract["terminalAnswerStates"])
        rank = {"captainRank": 1, "requestKey": "request-key-0002"}
        ranked = self.home.call("POST", f"/captain/asks/{ASK_ID}/rank", rank)
        self._keys(ranked.json, "commandReply")
        proof = {
            "proofSha256": hashlib.sha256(self.data).hexdigest(),
            "requestKey": "request-key-0003",
        }
        fetched = self.home.call("POST", f"/captain/asks/{ASK_ID}/fetch-proof", proof)
        self._keys(fetched.json, "commandReply")
        self.assertIn(fetched.json["answerState"], self.contract["answerStates"])

    def test_seat_cards(self) -> None:
        body = self._get("/captain/cards")
        self.assertEqual(sorted(body), ["cards", "csrf"])

    def test_chat_rows_threads_and_messages(self) -> None:
        blob = self.home.upload("bot-a", self.data, "log.txt")
        files = [{"sha256": blob["sha256"], "name": "log.txt"}]
        first = self.home.say("bot-a", "hello there", "c1", attachments=files)
        self.home.receipt("bot-a", first["id"], "delivered")
        self.home.bot_reply(
            "bot-a",
            "r1",
            "hello back",
            [first["id"]],
            quote={"id": first["id"], "text": "hello"},
        )
        forward = {"fromSeatId": "bot-a", "messageId": first["id"], "clientId": "f1"}
        self.home.call("POST", "/captain/api/chat/bot-b/forward", forward)
        self.home.clock.advance(4000)
        self.home.say("bot-a", "anyone?", "c2")
        self.home.clock.advance(4000)
        rows = self._get("/captain/api/chats")
        self.assertIsInstance(rows, list)
        self.assertEqual(len(rows), 2)
        alerts = set()
        for row in rows:
            self._keys(row, "chatRow")
            self.assertEqual(sorted(row["bot"]), ["id", "name"])
            self.assertIsInstance(row["rev"], int)
            self.assertIsInstance(row["unread"], bool)
            alerts |= set(row) & {"quiet", "undelivered", "deliveredUnread"}
            for name in set(row) & {"quiet", "undelivered", "deliveredUnread"}:
                self.assertEqual(list(row[name]), ["since"])
        self.assertEqual(alerts, {"quiet", "undelivered"})
        seen = set()
        for seat_id in ("bot-a", "bot-b"):
            thread = self._get(f"/captain/api/chat/{seat_id}")
            self._keys(thread, "chatThread")
            self.assertIsNone(thread["working"])
            self.assertEqual(thread["features"], self.contract["features"])
            for message in thread["messages"]:
                self._keys(message, "chatMessage")
                seen |= set(message)
                self.assertEqual((message["refs"], message["files"]), ([], []))
                if "receipt" in message:
                    self._keys(message["receipt"], "receipt")
                    self.assertIn(message["receipt"]["state"], self.contract["receiptStates"])
                if "forwardedFrom" in message:
                    self._keys(message["forwardedFrom"], "forwardedFrom")
                for attachment in message.get("attachments", []):
                    self._keys(attachment, "attachment")
        optional = set(self.shapes["chatMessage"]["optional"])
        self.assertEqual(seen & optional, optional)

    def test_a_down_waiter_is_an_optional_key_of_the_ledger_and_the_chat_row(self) -> None:
        document = support.snapshot(seq=11, waiter="down")
        support.write_projection(self.home.sfleet, "main", document)
        self.home.fleet.tick()
        ledgers = [
            self._get("/captain/fleets")["machines"][0]["ledgers"][0],
            self._get("/captain/api/meta")["machines"][0]["ledgers"][0],
        ]
        for ledger in ledgers:
            self._keys(ledger, "ledger")
            self.assertEqual(list(ledger["waiterDown"]), ["since"])
        rows = {row["bot"]["id"]: row for row in self._get("/captain/api/chats")}
        for row in rows.values():
            self._keys(row, "chatRow")
        self.assertEqual(list(rows["bot-a"]["waiterDown"]), ["since"])
        self.assertIsInstance(rows["bot-a"]["waiterDown"]["since"], str)
        self.assertNotIn("waiterDown", rows["bot-b"])

    def test_a_sent_message_has_the_message_shape_plus_the_csrf_token(self) -> None:
        sent = self.home.say("bot-a", "hello", "c1")
        self.assertEqual(sent.pop("csrf"), self.home.csrf)
        self._keys(sent, "chatMessage")


if __name__ == "__main__":
    unittest.main()
