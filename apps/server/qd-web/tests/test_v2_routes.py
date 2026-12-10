import functools
import hashlib
import importlib
import io
import json
import sys
import threading
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
support: Any = importlib.import_module("v2_support")
hosted: Any = importlib.import_module("test_v2_http")
LEDGER = support.LEDGER
CARD_PATH = f"/captain/cards/{support.CARD_ID}/answer"
MESSAGE = "m1@example.test"


class StaleError(Exception):
    pass


class Sessions:
    def __init__(self, clock: Any) -> None:
        self.clock = clock
        self.fresh = True
        self.refuse: Exception | None = None
        self.posts: list[tuple[object, str]] = []

    def authenticate(self, request: object) -> object:
        if self.refuse is not None:
            raise self.refuse
        return request

    def admit_post(self, _request: object) -> None:
        if self.refuse is not None:
            raise self.refuse

    def authorize_post(self, request: object, csrf: str, /) -> object:
        if self.refuse is not None:
            raise self.refuse
        self.posts.append((request, csrf))
        return request

    def issue_csrf(self, _owner: object) -> str:
        return "csrf-next"

    def fresh_until(self, _owner: object) -> float:
        return float(self.clock()) + (600.0 if self.fresh else -1.0)


class RouteCase(unittest.TestCase):
    signed = True
    wait_seconds = 0.0

    def setUp(self) -> None:
        self.clock = support.Clock()
        self.root = support.folder(self)
        self.store, self.heard = support.open_store(self, self.clock, self.root)
        self.media = support.v2_media.MediaFiles(self.root / "blobs")
        self.hub = support.v2_live.CommandHub()
        self.known = {("bot-a", MESSAGE)}
        self.bots = support.bot_routes.BotRoutes(
            self.store,
            self.media,
            self.hub,
            backend=support.v2_media.backend_from({}, self.store.catalog, self.root),
            addressed=lambda seat, message: (seat, message) in self.known,
            clock=self.clock,
        )
        self.machine = support.enrol(self.store, "m-1")
        self.seat = support.seat(self.store, "bot-a")
        self.sessions = Sessions(self.clock)
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.verdict: str | None = "applied"
        self.dropped: list[str] = []
        self.captain = support.captain_v2.CaptainRoutes(
            self.store,
            self.sessions,
            support.command_signer() if self.signed else None,
            dispatch=self.dispatch,
            disconnect=self.dropped.append,
            as_post=lambda request: ("as-post", request),
            stale=StaleError,
            seat_cards=lambda: [("card-bot-b-7", 1_796_847_600)],
            clock=self.clock,
            wait_seconds=self.wait_seconds,
        )

    def dispatch(self, machine_uid: str, data: Any) -> int:
        self.sent.append((machine_uid, dict(data)))
        header = data["command"]["header"]
        if self.verdict is not None and header["command_kind"] != "fetch_proof":
            self.store.record_receipt(
                machine_uid,
                support.answer_receipt(
                    header["request_key"],
                    self.verdict,
                    kind=header["command_kind"],
                    raw_card_id=data["command"]["payload"].get("raw_card_id"),
                ),
            )
        return 1

    def bot(self, method: str, path: str, bearer: str | None, body: Any = None) -> Any:
        headers = {} if bearer is None else support.bearer_headers(bearer)
        raw = b"" if body is None else json.dumps(body).encode()
        return self.bots.handle(method, path, headers, raw)

    def ask(self, method: str, path: str, body: Any = None, who: str = "one") -> Any:
        raw = b"" if body is None else json.dumps(body).encode()
        return self.captain.handle(method, path, raw, who)

    def sync(self, seq: int = 5, **more: Any) -> Any:
        document = {
            "session_nonce": "nonce-one",
            "snapshot": support.snapshot(seq, **more),
        }
        return self.bot("POST", "/bot/fleet/snapshot", self.machine, document)

    def answer(self, key: str = "req-0001", **changes: Any) -> Any:
        body = {
            "rev": 3,
            "offerHash": support.OFFER,
            "pick": "A",
            "note": "Go ahead",
            "requestKey": key,
            "csrf": "csrf-now",
        }
        body.update(changes)
        return self.ask("POST", CARD_PATH, body)


class BotAccessTests(RouteCase):
    def test_no_bearer_or_an_unknown_bearer_is_401(self) -> None:
        for bearer in (None, "qdb_unknown"):
            reply = self.bot("POST", "/bot/fleet/snapshot", bearer, {})
            self.assertEqual((reply.status, reply.payload), (401, {"error": "credential"}))

    def test_a_seat_cannot_speak_for_a_machine_and_a_machine_not_for_a_seat(
        self,
    ) -> None:
        self.assertEqual(self.bot("POST", "/bot/fleet/snapshot", self.seat, {}).status, 403)
        self.assertEqual(self.bot("POST", "/bot/fleet/answer-receipt", self.seat, {}).status, 403)
        self.assertEqual(self.bot("POST", "/bot/chat/receipt", self.machine, {}).status, 403)
        with self.assertRaises(support.v2_live.RouteRefusedError):
            self.bots.commands(support.bearer_headers(self.seat))

    def test_an_unknown_path_is_404_and_a_wrong_method_is_405(self) -> None:
        self.assertEqual(self.bot("POST", "/bot/elsewhere", self.machine, {}).status, 404)
        reply = self.bot("GET", "/bot/fleet/snapshot", self.machine)
        self.assertEqual((reply.status, dict(reply.headers)["Allow"]), (405, "POST"))

    def test_a_body_that_is_not_a_json_object_is_400(self) -> None:
        headers = support.bearer_headers(self.machine)
        for raw in (b"[]", b"{", b"\xff"):
            self.assertEqual(
                self.bots.handle("POST", "/bot/fleet/snapshot", headers, raw).status,
                400,
            )
        plain = dict(headers, **{"Content-Type": "text/plain"})
        self.assertEqual(self.bots.handle("POST", "/bot/fleet/snapshot", plain, b"{}").status, 400)


class SnapshotRouteTests(RouteCase):
    def test_a_snapshot_is_acknowledged_with_the_highest_seen_position(self) -> None:
        reply = self.sync(5)
        self.assertEqual(reply.status, 200)
        self.assertEqual(
            reply.payload,
            {
                "outcome": "bind",
                "reason": "",
                "ledgerId": LEDGER,
                "ledgerState": "current",
                "highestSeen": {"epoch": 3, "seq": 5},
                "fences": [],
            },
        )

    def test_a_malformed_snapshot_is_400(self) -> None:
        bad = {
            "session_nonce": "nonce-one",
            "snapshot": dict(support.snapshot(5), digest="0" * 64),
        }
        self.assertEqual(self.bot("POST", "/bot/fleet/snapshot", self.machine, bad).status, 400)
        extra = {
            "session_nonce": "nonce-one",
            "snapshot": support.snapshot(5),
            "more": 1,
        }
        self.assertEqual(self.bot("POST", "/bot/fleet/snapshot", self.machine, extra).status, 400)

    def test_the_command_stream_marks_the_machine_connected_while_it_is_open(
        self,
    ) -> None:
        self.store.stream_closed("m-1")
        self.clock.now += 60
        frames = self.bots.commands(support.bearer_headers(self.machine))
        self.assertEqual(next(frames), ": keepalive\n\n")
        machine = self.store.fleets()["machines"][0]
        self.assertEqual(machine["machineState"], "connected")
        self.hub.publish("m-1", "fence", {"a": 1})
        self.assertEqual(next(frames), 'event: fence\ndata: {"a":1}\n\n')
        frames.close()
        self.clock.now += 60
        self.assertEqual(self.store.fleets()["machines"][0]["machineState"], "offline")


class ChatReceiptTests(RouteCase):
    def receipt(self, state: str, **changes: Any) -> dict[str, Any]:
        document = {
            "format": "chat-receipt/1",
            "kind": "receipt",
            "id": f"receipt-{state}-{MESSAGE}",
            "seat_id": "bot-a",
            "msg_id": MESSAGE,
            "state": state,
            "gen": 1,
            "at_unix": 5,
        }
        document.update(changes)
        return document

    def test_delivered_then_read_is_recorded_at_the_server_time(self) -> None:
        first = self.bot("POST", "/bot/chat/receipt", self.seat, self.receipt("delivered"))
        self.assertEqual(first.payload, {"ok": True, "state": "delivered"})
        self.clock.now += 5
        second = self.bot("POST", "/bot/chat/receipt", self.seat, self.receipt("read"))
        self.assertEqual(second.payload, {"ok": True, "state": "read"})
        marks = self.store.chat_marks("bot-a")[MESSAGE]
        self.assertEqual(
            (marks.delivered_at, marks.read_at),
            (int(support.START), int(support.START) + 5),
        )
        self.assertIn(("chats", {"seatId": "bot-a"}), self.heard)

    def test_a_late_delivered_after_read_stays_read(self) -> None:
        self.bot("POST", "/bot/chat/receipt", self.seat, self.receipt("read"))
        late = self.bot("POST", "/bot/chat/receipt", self.seat, self.receipt("delivered"))
        self.assertEqual(late.payload, {"ok": True, "state": "read"})

    def test_a_receipt_for_another_seat_or_an_unknown_message_is_refused(self) -> None:
        other = self.receipt("read", seat_id="bot-b")
        self.assertEqual(self.bot("POST", "/bot/chat/receipt", self.seat, other).status, 403)
        unknown = self.receipt("read", msg_id="m9@example.test", id="receipt-read-m9@example.test")
        self.assertEqual(self.bot("POST", "/bot/chat/receipt", self.seat, unknown).status, 404)
        self.assertEqual(self.store.chat_marks("bot-a"), {})

    def test_a_receipt_that_is_not_exactly_the_agreed_shape_is_400(self) -> None:
        cases = {
            "extra": self.receipt("read", extra=1),
            "answered": self.receipt("answered"),
            "wrong id": self.receipt("read", id="receipt-read-other"),
            "wrong format": self.receipt("read", format="chat-receipt/2"),
            "text gen": self.receipt("read", gen="1"),
        }
        for name, document in cases.items():
            with self.subTest(name):
                self.assertEqual(
                    self.bot("POST", "/bot/chat/receipt", self.seat, document).status,
                    400,
                )


class MediaRouteTests(RouteCase):
    def upload(self, bearer: str, data: bytes, query: str = "") -> Any:
        return self.bots.upload(support.bearer_headers(bearer), query, io.BytesIO(data), len(data))

    def head(self, bearer: str, sha256: str) -> Any:
        return self.bot("HEAD", f"/bot/media/{sha256}", bearer)

    def test_a_seat_picture_is_stored_without_its_location_data(self) -> None:
        reply = self.upload(self.seat, support.JPEG)
        self.assertEqual(reply.status, 200)
        stored = self.media.path(reply.payload["sha256"]).read_bytes()
        self.assertNotIn(b"LOCATION", stored)
        self.assertEqual(hashlib.sha256(stored).hexdigest(), reply.payload["sha256"])
        self.assertEqual(
            (reply.payload["mime"], reply.payload["realm"], reply.payload["size"]),
            ("image/jpeg", "seat:bot-a", len(stored)),
        )

    def test_a_head_never_tells_another_realm_that_a_blob_exists(self) -> None:
        sha256 = self.upload(self.seat, b"notes for bot-a\n").payload["sha256"]
        other = support.seat(self.store, "bot-b")
        own = self.head(self.seat, sha256)
        self.assertEqual((own.status, dict(own.headers)["Content-Length"]), (200, "16"))
        absent = self.head(other, "c" * 64)
        for reply in (self.head(other, sha256), self.head(self.machine, sha256)):
            self.assertEqual((reply.status, reply.payload), (absent.status, absent.payload))
        self.assertEqual(absent.status, 404)

    def test_a_proof_is_stored_byte_for_byte_and_settles_its_fetch(self) -> None:
        self.sync()
        payload = {"ask_id": "a42", "proof_sha256": support.PROOF}
        support.record(self.store, "fetch_proof", "req-0002", payload, int(support.START) + 30)
        wrong = self.upload(self.machine, b"other bytes", "request_key=req-0002")
        self.assertEqual((wrong.status, wrong.payload), (422, {"error": "proof_mismatch"}))
        self.assertIsNone(self.store.blob(hashlib.sha256(b"other bytes").hexdigest(), f"fleet:{LEDGER}"))
        self.assertEqual(list((self.root / "blobs" / "tmp").iterdir()), [])
        reply = self.upload(self.machine, support.PROOF_BYTES, "request_key=req-0002")
        self.assertEqual(
            (reply.status, reply.payload["answerState"], reply.payload["realm"]),
            (200, "applied", f"fleet:{LEDGER}"),
        )
        self.assertEqual(self.media.path(support.PROOF).read_bytes(), support.PROOF_BYTES)
        self.assertEqual(self.head(self.machine, support.PROOF).status, 200)
        self.assertEqual(self.head(self.seat, support.PROOF).status, 404)

    def test_a_machine_upload_must_name_a_fetch_or_a_ledger_it_owns(self) -> None:
        self.sync()
        support.enrol(self.store, "m-2")
        self.assertEqual(self.upload(self.machine, b"x").status, 400)
        self.assertEqual(self.upload(self.machine, b"x", "request_key=req-0404").status, 403)
        self.assertEqual(self.upload(self.machine, b"x", f"ledger_id={support.SIBLING}").status, 403)
        self.assertEqual(self.upload(self.machine, b"x", f"ledger_id={LEDGER}").status, 200)
        self.assertEqual(self.upload(self.seat, b"x", f"ledger_id={LEDGER}").status, 400)

    def test_an_unknown_request_key_looks_like_one_of_another_machine(self) -> None:
        self.sync()
        other = support.enrol(self.store, "m-2")
        payload = {"ask_id": "a42", "proof_sha256": support.PROOF}
        support.record(self.store, "fetch_proof", "req-0002", payload, int(support.START) + 30)
        theirs = self.upload(other, support.PROOF_BYTES, "request_key=req-0002")
        unknown = self.upload(other, support.PROOF_BYTES, "request_key=req-0404")
        self.assertEqual((theirs.status, theirs.payload), (403, {"error": "forbidden"}))
        self.assertEqual((unknown.status, unknown.payload), (theirs.status, theirs.payload))
        self.assertIsNone(self.store.blob(support.PROOF, f"fleet:{LEDGER}"))

    def test_a_body_longer_than_it_says_or_over_the_limit_is_refused(self) -> None:
        limit = support.media_rules.MAX_MEDIA_BYTES
        reply = self.bots.upload(support.bearer_headers(self.seat), "", io.BytesIO(b""), limit + 1)
        self.assertEqual(reply.status, 413)
        short = self.bots.upload(support.bearer_headers(self.seat), "", io.BytesIO(b"abc"), 10)
        self.assertEqual(short.status, 400)


class CaptainReadTests(RouteCase):
    def test_meta_names_the_mode_the_policy_and_the_theme(self) -> None:
        self.sync()
        reply = self.ask("GET", "/captain/api/meta")
        self.assertEqual(reply.status, 200)
        body = reply.payload
        self.assertEqual(
            (body["mode"], body["auth"], body["oneWayPolicy"], body["preferences"]),
            ("hosted", "oidc-cookie", "signed-hosted", {"theme": "system"}),
        )
        self.assertEqual(body["machines"][0]["ledgers"][0]["ledgerState"], "current")
        self.assertEqual(body["csrf"], "csrf-next")

    def test_the_theme_set_in_one_session_is_read_in_another(self) -> None:
        saved = self.ask(
            "PUT",
            "/captain/api/preferences",
            {"theme": "dark", "csrf": "csrf-now"},
            who="one",
        )
        self.assertEqual(saved.payload["preferences"], {"theme": "dark"})
        self.assertEqual(self.sessions.posts, [(("as-post", "one"), "csrf-now")])
        read = self.ask("GET", "/captain/api/preferences", who="two")
        self.assertEqual(
            (read.payload["preferences"], read.payload["updatedAt"]),
            ({"theme": "dark"}, int(support.START)),
        )
        self.assertEqual(
            self.ask("GET", "/captain/api/meta", who="two").payload["preferences"],
            {"theme": "dark"},
        )
        self.assertIn(("preferences", {"theme": "dark"}), self.heard)

    def test_a_theme_outside_the_three_is_400_and_saves_nothing(self) -> None:
        for body in (
            {"theme": "sepia", "csrf": "t"},
            {"theme": 1, "csrf": "t"},
            {"theme": "dark"},
            {"theme": "dark", "csrf": "t", "more": 1},
        ):
            with (
                self.subTest(body),
                self.assertRaises(support.v2_live.RouteRefusedError) as raised,
            ):
                self.ask("PUT", "/captain/api/preferences", body)
            self.assertEqual(raised.exception.status, 400)
        self.assertEqual(self.store.theme(), ("system", None))

    def test_a_refused_session_is_told_nothing_about_the_body(self) -> None:
        self.sessions.refuse = PermissionError("no")
        for body in ({"theme": "sepia", "csrf": "t"}, {"theme": "dark"}, None):
            with self.subTest(body), self.assertRaises(PermissionError):
                self.ask("PUT", "/captain/api/preferences", body)
        for path in (
            CARD_PATH,
            support.ASK_PATH + "/rank",
            "/captain/api/credentials",
            "/captain/api/machines/m-1/fence",
        ):
            with self.subTest(path), self.assertRaises(PermissionError):
                self.ask("POST", path, {"unexpected": 1})
        self.assertEqual(self.store.theme(), ("system", None))

    def test_fleets_join_fleet_cards_and_seat_cards_in_one_queue(self) -> None:
        self.sync()
        body = self.ask("GET", "/captain/fleets").payload
        self.assertEqual(
            [(entry["kind"], entry["actionable"]) for entry in body["queue"]],
            [("fleet", True), ("seat", True)],
        )
        self.assertEqual(body["cards"][0]["id"], support.CARD_ID)
        self.assertEqual(body["projects"][0]["counts"]["waiting"], 1)

    def test_a_refused_session_stops_every_route(self) -> None:
        self.sessions.refuse = PermissionError("no")
        for method, path in (("GET", "/captain/api/meta"), ("GET", "/captain/fleets")):
            with self.assertRaises(PermissionError):
                self.ask(method, path)
        with self.assertRaises(PermissionError):
            self.answer()
        self.assertEqual(self.sent, [])


class CaptainCommandTests(RouteCase):
    def setUp(self) -> None:
        super().setUp()
        self.sync()

    def refused(self, call: Any) -> Any:
        with self.assertRaises(support.v2_live.RouteRefusedError) as raised:
            call()
        return raised.exception.reply()

    def test_an_answer_goes_out_signed_and_comes_back_applied(self) -> None:
        reply = self.answer()
        self.assertEqual(
            reply.payload,
            {
                "requestKey": "req-0001",
                "answerState": "applied",
                "detail": {},
                "csrf": "csrf-next",
            },
        )
        ((machine, data),) = self.sent
        envelope = data["command"]
        public = support.signer.public_key(support.SEED)
        self.assertEqual(machine, "m-1")
        self.assertTrue(support.signer.verify_command(public, envelope))
        self.assertEqual(data["note"], "Go ahead")
        self.assertEqual(
            envelope["payload"],
            dict(
                support.resolve_payload(),
                note_sha256=hashlib.sha256(b"Go ahead").hexdigest(),
            ),
        )
        self.assertEqual(envelope["header"]["expires_at_unix"], int(support.START) + 30)
        card = self.store.fleets()["cards"][0]
        self.assertEqual((card["answerState"], card["answer"]["requestKey"]), ("applied", "req-0001"))

    def test_the_same_request_again_answers_the_same_without_a_second_send(
        self,
    ) -> None:
        first = self.answer().payload
        second = self.answer().payload
        self.assertEqual(first, second)
        self.assertEqual(len(self.sent), 1)

    def test_the_same_key_with_another_pick_is_409_key_conflict(self) -> None:
        self.answer()
        reply = self.refused(lambda: self.answer(pick="B"))
        self.assertEqual((reply.status, reply.payload), (409, {"error": "key_conflict"}))

    def test_an_answer_to_an_older_offer_is_409_with_the_current_rev(self) -> None:
        for change in ({"rev": 2}, {"offerHash": "e" * 64}):
            reply = self.refused(lambda change=change: self.answer(**change))
            self.assertEqual(
                (reply.status, reply.payload),
                (409, {"error": "hold_superseded", "currentRev": 3}),
            )
        self.assertEqual(self.sent, [])

    def test_a_machine_that_says_superseded_is_409_too(self) -> None:
        self.verdict = "superseded"
        reply = self.refused(self.answer)
        self.assertEqual((reply.status, reply.payload["error"]), (409, "hold_superseded"))

    def test_a_ledger_that_is_not_current_takes_no_answer(self) -> None:
        support.enrol(self.store, "m-2")
        self.store.ingest_snapshot("m-2", "nonce-two", support.snapshot(9))
        reply = self.refused(self.answer)
        self.assertEqual(
            (reply.status, reply.payload),
            (409, {"error": "ledger_not_current", "ledgerState": "claimed_twice"}),
        )
        self.assertEqual(self.sent, [])
        self.assertEqual(self.store.pending_commands(), [])

    def test_an_answer_needs_a_fresh_sign_in(self) -> None:
        self.sessions.fresh = False
        with self.assertRaises(StaleError):
            self.answer()
        self.assertEqual(self.sent, [])

    def test_an_unknown_card_or_option_or_a_bad_body_sends_nothing(self) -> None:
        self.assertEqual(self.refused(lambda: self.answer(pick="Z")).status, 400)
        self.assertEqual(self.refused(lambda: self.answer(requestKey="short")).status, 400)
        self.assertEqual(self.refused(lambda: self.answer(note="x" * 4001)).status, 400)
        missing = CARD_PATH.replace("card-a42-3", "card-a99-1")
        body = {
            "rev": 3,
            "offerHash": support.OFFER,
            "pick": "A",
            "note": "",
            "requestKey": "req-0001",
            "csrf": "t",
        }
        self.assertEqual(self.refused(lambda: self.ask("POST", missing, body)).status, 404)
        self.assertEqual(self.sent, [])

    def test_a_silent_machine_leaves_the_answer_unknown_until_the_fence_settles_it(
        self,
    ) -> None:
        self.verdict = None
        reply = self.answer()
        self.assertEqual((reply.status, reply.payload["answerState"]), (200, "unknown"))
        self.assertEqual(self.store.fleets()["cards"][0]["answer"]["answerState"], "unknown")
        self.clock.now += 31
        heard: list[str] = []
        frames = self.bots.commands(support.bearer_headers(self.machine))
        next(frames)
        self.bots.sweep()
        heard.append(next(frames))
        frames.close()
        self.assertTrue(heard[0].startswith("event: fence\n"))
        fence = json.loads(heard[0].split("data: ", 1)[1])
        self.assertTrue(support.signer.verify_command(support.signer.public_key(support.SEED), fence))
        voided = support.answer_receipt("req-0001", "voided")
        self.assertEqual(
            self.bot("POST", "/bot/fleet/answer-receipt", self.machine, voided).payload,
            {"ok": True, "answerState": "voided"},
        )
        self.assertEqual(self.answer().payload["answerState"], "voided")
        self.assertEqual(len(self.sent), 1)

    def test_a_rank_edit_is_sent_as_its_own_signed_kind(self) -> None:
        reply = self.ask(
            "POST",
            support.ASK_PATH + "/rank",
            {"captainRank": 0, "requestKey": "req-0003", "csrf": "t"},
        )
        self.assertEqual(reply.payload["answerState"], "applied")
        envelope = self.sent[0][1]["command"]
        self.assertEqual(
            (envelope["header"]["command_kind"], envelope["payload"]),
            ("rank_edit", {"ask_id": "a42", "captain_rank": 0}),
        )

    def test_a_proof_fetch_names_only_a_listed_proof_and_skips_one_already_here(
        self,
    ) -> None:
        path = support.ASK_PATH + "/fetch-proof"
        unlisted = {"proofSha256": "c" * 64, "requestKey": "req-0004", "csrf": "t"}
        self.assertEqual(self.refused(lambda: self.ask("POST", path, unlisted)).status, 404)
        wanted = {"proofSha256": support.PROOF, "requestKey": "req-0005", "csrf": "t"}
        asked = self.ask("POST", path, wanted)
        self.assertEqual(asked.payload["answerState"], "unknown")
        self.assertEqual(self.sent[0][1]["command"]["header"]["command_kind"], "fetch_proof")
        self.store.put_blob(
            support.PROOF,
            "text/plain; charset=utf-8",
            20,
            f"fleet:{LEDGER}",
            self.media.path(support.PROOF),
            request_key="req-0005",
        )
        again = dict(wanted, requestKey="req-0006")
        here = self.ask("POST", path, again)
        self.assertEqual(
            (here.payload["answerState"], here.payload["detail"]),
            ("applied", {"sha256": support.PROOF, "available": True}),
        )
        self.assertEqual(len(self.sent), 1)

    def test_a_replayed_answer_comes_from_the_state_file_when_the_projection_is_gone(
        self,
    ) -> None:
        first = self.answer().payload
        self.store.drop_projection()
        self.assertEqual(self.answer().payload, first)
        reply = self.refused(lambda: self.answer(pick="B"))
        self.assertEqual((reply.status, reply.payload), (409, {"error": "key_conflict"}))
        self.assertEqual(len(self.sent), 1)

    def test_an_answer_while_the_projection_is_empty_is_409_not_404(self) -> None:
        self.store.drop_projection()
        reply = self.refused(self.answer)
        self.assertEqual(
            (reply.status, reply.payload),
            (409, {"error": "ledger_not_current", "ledgerState": "syncing"}),
        )
        self.assertEqual(self.sent, [])

    def test_a_request_key_of_every_allowed_length_is_signed(self) -> None:
        path = support.ASK_PATH + "/rank"
        for length in (8, 74, 75, 80):
            body = {"captainRank": length, "requestKey": "k" * length, "csrf": "t"}
            with self.subTest(length=length):
                ranked = self.ask("POST", path, body)
                self.assertEqual(ranked.payload["answerState"], "applied")
        self.verdict = None
        longest = "a" * 80
        self.assertEqual(self.answer(longest).payload["answerState"], "unknown")
        fence = self.store.pending(longest).fence
        self.assertEqual(fence["header"]["request_key"], "fence-" + longest)
        self.assertTrue(support.signer.verify_command(support.signer.public_key(support.SEED), fence))
        self.assertEqual(self.refused(lambda: self.answer("b" * 81)).status, 400)
        self.assertEqual(len(self.sent), 5)

    def test_a_request_key_used_on_one_ledger_or_epoch_conflicts_on_another(
        self,
    ) -> None:
        self.sync(5, ledger=support.SIBLING)
        body = {"captainRank": 0, "requestKey": "req-0003", "csrf": "t"}
        first = self.ask("POST", support.ASK_PATH + "/rank", body)
        self.assertEqual(first.payload["answerState"], "applied")
        sibling = f"/captain/asks/{support.SIBLING}:3:a42/rank"
        later = f"/captain/asks/{LEDGER}:4:a42/rank"
        for path in (sibling, later):
            reply = self.refused(lambda path=path: self.ask("POST", path, body))
            self.assertEqual((reply.status, reply.payload), (409, {"error": "key_conflict"}))
        other_kind = self.refused(lambda: self.answer("req-0003"))
        self.assertEqual((other_kind.status, other_kind.payload), (409, {"error": "key_conflict"}))
        self.assertEqual(len(self.sent), 1)

    def test_after_the_owner_is_fenced_the_new_owner_takes_answers(self) -> None:
        self.verdict = None
        self.assertEqual(self.answer().payload["answerState"], "unknown")
        other = support.enrol(self.store, "m-2")
        self.store.ingest_snapshot("m-2", "nonce-two", support.snapshot(5))
        fenced = self.ask("POST", "/captain/api/machines/m-1/fence", {"csrf": "t"})
        self.assertEqual(fenced.payload["movedLedgers"], 1)
        refreshed = self.store.ingest_snapshot("m-2", "nonce-two", support.snapshot(5))
        self.assertEqual((refreshed.fences, refreshed.ledger_state), ((), "current"))
        self.assertEqual(self.answer().payload["answerState"], "unverifiable")
        tombstone = support.answer_receipt("req-0001", "voided")
        self.assertEqual(
            self.bot("POST", "/bot/fleet/answer-receipt", other, tombstone).payload,
            {"ok": True, "answerState": "voided"},
        )
        self.assertEqual(self.answer().payload["answerState"], "voided")
        self.verdict = "applied"
        again = self.answer("req-0002")
        self.assertEqual(again.payload["answerState"], "applied")
        self.assertEqual([machine for machine, _ in self.sent], ["m-1", "m-2"])

    def test_a_handed_on_ledger_takes_no_answer_until_its_new_owner_reports(self) -> None:
        support.enrol(self.store, "m-2")
        self.store.ingest_snapshot("m-2", "nonce-two", support.snapshot(5))
        self.ask("POST", "/captain/api/machines/m-1/fence", {"csrf": "t"})
        reply = self.refused(self.answer)
        self.assertEqual(
            (reply.status, reply.payload),
            (409, {"error": "ledger_not_current", "ledgerState": "syncing"}),
        )
        self.assertEqual(self.sent, [])
        self.assertEqual(self.store.pending_commands(), [])
        same = self.store.ingest_snapshot("m-2", "nonce-two", support.snapshot(5))
        self.assertEqual((same.outcome, same.ledger_state), ("refresh", "current"))
        self.assertEqual(self.answer().payload["answerState"], "applied")
        self.assertEqual([machine for machine, _ in self.sent], ["m-2"])

    def test_a_retry_before_the_machine_answers_is_the_same_unknown_and_another_pick_a_conflict(self) -> None:
        self.verdict = None
        first = self.answer().payload
        self.assertEqual((first["answerState"], self.answer().payload), ("unknown", first))
        reply = self.refused(lambda: self.answer(pick="B"))
        self.assertEqual((reply.status, reply.payload), (409, {"error": "key_conflict"}))
        self.assertEqual(len(self.sent), 1)

    def test_a_retry_that_meets_the_receipt_on_its_way_answers_with_it(self) -> None:
        self.verdict = None
        self.assertEqual(self.answer().payload["answerState"], "unknown")
        known = self.store.known

        def answered_meanwhile(request_key: str) -> Any:
            held = known(request_key)
            self.store.record_receipt("m-1", support.answer_receipt(request_key, "applied"))
            return held

        with mock.patch.object(self.store, "known", answered_meanwhile):
            self.assertEqual(self.answer().payload["answerState"], "applied")
        self.assertEqual(len(self.sent), 1)


class DoubleClickTests(RouteCase):
    wait_seconds = 5.0

    def setUp(self) -> None:
        super().setUp()
        self.sync()

    def dispatch(self, machine_uid: str, data: Any) -> int:
        sent = super().dispatch(machine_uid, data)
        header = data["command"]["header"]
        if header["command_kind"] == "fetch_proof":
            self.store.put_blob(
                support.PROOF,
                "text/plain; charset=utf-8",
                20,
                f"fleet:{LEDGER}",
                self.media.path(support.PROOF),
                request_key=header["request_key"],
            )
        self.captain.notice()
        return sent

    def together(self, *clicks: Callable[[], Any]) -> list[tuple[int, Any]]:
        gate = threading.Barrier(len(clicks))
        known = self.store.known

        def unseen(request_key: str) -> Any:
            held = known(request_key)
            gate.wait(5)
            return held

        def answered(click: Callable[[], Any]) -> tuple[int, Any]:
            try:
                reply = click()
            except support.v2_live.RouteRefusedError as refused:
                reply = refused.reply()
            return reply.status, reply.payload

        with mock.patch.object(self.store, "known", unseen), ThreadPoolExecutor(len(clicks)) as pool:
            return list(pool.map(answered, clicks))

    def test_a_double_click_answers_both_requests_the_same_and_sends_once(self) -> None:
        applied = {"requestKey": "req-0001", "answerState": "applied", "detail": {}, "csrf": "csrf-next"}
        self.assertEqual(self.together(self.answer, self.answer), [(200, applied)] * 2)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.store.pending_commands(), [])

    def test_two_picks_racing_on_one_key_send_one_and_refuse_the_other(self) -> None:
        replies = self.together(self.answer, lambda: self.answer(pick="B"))
        self.assertEqual(sorted(status for status, _ in replies), [200, 409])
        self.assertIn((409, {"error": "key_conflict"}), replies)
        self.assertEqual(len(self.sent), 1)

    def test_a_doubled_rank_edit_or_proof_fetch_answers_both_the_same_and_sends_once(self) -> None:
        fetched = {"sha256": support.PROOF, "available": True}
        cases = {
            "rank": ({"captainRank": 0, "requestKey": "req-0003", "csrf": "t"}, {}),
            "fetch-proof": ({"proofSha256": support.PROOF, "requestKey": "req-0005", "csrf": "t"}, fetched),
        }
        for sent, (action, (body, detail)) in enumerate(cases.items(), start=1):
            with self.subTest(action):
                expected = {
                    "requestKey": body["requestKey"],
                    "answerState": "applied",
                    "detail": detail,
                    "csrf": "csrf-next",
                }
                path = f"{support.ASK_PATH}/{action}"
                click = functools.partial(self.ask, "POST", path, body)
                self.assertEqual(self.together(click, click), [(200, expected)] * 2)
                self.assertEqual(len(self.sent), sent)


class DoubleClickHttpTests(hosted.HostedCase):
    def setUp(self) -> None:
        super().setUp()
        machine = support.enrol(self.store, "m-1")
        document = {"session_nonce": "nonce-one", "snapshot": support.snapshot(5)}
        synced = self.hosted.bots.handle(
            "POST",
            "/bot/fleet/snapshot",
            support.bearer_headers(machine),
            json.dumps(document).encode(),
        )
        self.assertEqual(synced.status, 200)
        self.serve()

    def test_two_posts_at_once_with_one_key_are_both_200_and_another_pick_is_409(self) -> None:
        body = {"rev": 3, "offerHash": support.OFFER, "pick": "A", "note": "", "requestKey": "req-0001", "csrf": "t"}
        gate = threading.Barrier(2)
        known = self.store.known

        def unseen(request_key: str) -> Any:
            held = known(request_key)
            gate.wait(5)
            return held

        def click(_turn: int) -> Any:
            return self.captain("POST", CARD_PATH, body)

        with mock.patch.object(self.store, "known", unseen), ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(click, range(2)))
        unknown = {"requestKey": "req-0001", "answerState": "unknown", "detail": {}, "csrf": "csrf-next"}
        self.assertEqual(replies, [(200, unknown)] * 2)
        self.assertEqual(len(self.store.pending_commands()), 1)
        self.assertEqual(self.captain("POST", CARD_PATH, body), (200, unknown))
        other = self.captain("POST", CARD_PATH, dict(body, pick="B"))
        self.assertEqual(other, (409, {"error": "key_conflict"}))


class SilentMachineTests(RouteCase):
    def state(self) -> tuple[str, str]:
        machine = self.store.fleets()["machines"][0]
        return machine["machineState"], machine["ledgers"][0]["ledgerState"]

    def test_the_keepalives_the_server_sends_are_not_word_from_the_machine(self) -> None:
        self.sync()
        ticking = functools.partial(self.hub.frames, keepalive=0.01)
        with mock.patch.object(self.hub, "frames", ticking):
            frames = self.bots.commands(support.bearer_headers(self.machine))
        self.addCleanup(frames.close)
        self.assertEqual(next(frames), ": keepalive\n\n")
        seen = [self.state()]
        for seconds in (50, 150):
            self.clock.now += seconds
            self.assertEqual([next(frames), next(frames)], [": keepalive\n\n"] * 2)
            seen.append(self.state())
        self.assertEqual(seen, [("connected", "current"), ("stale", "stale"), ("offline", "offline")])
        self.assertEqual(self.sync().payload["ledgerState"], "current")
        self.assertEqual(self.state(), ("connected", "current"))

    def test_a_machine_that_drops_and_times_out_inside_one_sweep_is_announced_offline(self) -> None:
        self.sync()
        self.bots.sweep()
        self.clock.now += 1
        self.store.stream_closed("m-1")
        self.clock.now += support.v2_store.STREAM_GRACE + 1
        self.heard.clear()
        self.bots.sweep()
        self.assertEqual((self.state(), self.heard), (("offline", "offline"), [("fleets", {})]))


class ReadOnlyTests(RouteCase):
    signed = False

    def test_without_a_signing_seed_decisions_are_read_only(self) -> None:
        self.sync()
        self.assertEqual(self.ask("GET", "/captain/api/meta").payload["oneWayPolicy"], "read-only")
        with self.assertRaises(support.v2_live.RouteRefusedError) as raised:
            self.answer()
        reply = raised.exception.reply()
        self.assertEqual((reply.status, reply.payload), (403, {"error": "read_only_decisions"}))
        self.assertEqual(self.store.pending_commands(), [])


class OperatorTests(RouteCase):
    def test_a_minted_bearer_is_shown_once_and_can_be_revoked(self) -> None:
        body = {
            "kind": "plain",
            "label": "Bot C",
            "seatId": "bot-c",
            "pushTier": "A",
            "csrf": "t",
        }
        minted = self.ask("POST", "/captain/api/credentials", body).payload
        self.assertEqual(self.store.authenticate(minted["token"]).seat_id, "bot-c")
        listed = self.ask("GET", "/captain/api/credentials").payload["credentials"]
        self.assertNotIn(minted["token"], json.dumps(listed))
        self.assertIn("bot-c", [entry["seatId"] for entry in listed])
        path = f"/captain/api/credentials/{minted['credentialId']}/revoke"
        self.assertTrue(self.ask("POST", path, {"csrf": "t"}).payload["revoked"])
        self.assertIsNone(self.store.authenticate(minted["token"]))

    def test_minting_and_fencing_need_a_fresh_sign_in(self) -> None:
        self.sessions.fresh = False
        body = {"kind": "plain", "label": "Bot C", "seatId": "bot-c", "csrf": "t"}
        with self.assertRaises(StaleError):
            self.ask("POST", "/captain/api/credentials", body)
        with self.assertRaises(StaleError):
            self.ask("POST", "/captain/api/machines/m-1/fence", {"csrf": "t"})
        self.assertIsNotNone(self.store.authenticate(self.machine))

    def test_a_fence_revokes_the_machine_and_drops_its_stream(self) -> None:
        self.sync()
        reply = self.ask("POST", "/captain/api/machines/m-1/fence", {"csrf": "t"})
        self.assertEqual(reply.payload["revokedCredentials"], 1)
        self.assertEqual(self.dropped, ["m-1"])
        self.assertEqual(self.sync().status, 401)

    def test_an_epoch_is_assigned_only_to_a_known_ledger(self) -> None:
        self.sync()
        path = f"/captain/api/ledgers/{LEDGER}/assign-epoch"
        self.assertEqual(
            self.ask("POST", path, {"csrf": "t"}).payload,
            {"ledgerId": LEDGER, "assignedEpoch": 4, "csrf": "csrf-next"},
        )
        unknown = f"/captain/api/ledgers/{support.SIBLING}/assign-epoch"
        with self.assertRaises(support.v2_live.RouteRefusedError) as raised:
            self.ask("POST", unknown, {"csrf": "t"})
        self.assertEqual(raised.exception.status, 404)


class ContractTests(RouteCase):
    def setUp(self) -> None:
        super().setUp()
        server = support.lane_paths.SERVER
        if server is None:
            self.skipTest("the contract file is not in the lane tree")
        self.server = Path(server)
        text = (self.server / "api" / "home-v2" / "contract.json").read_text(encoding="utf-8")
        self.contract = json.loads(text)

    def test_every_hosted_route_of_the_contract_is_served(self) -> None:
        chat = importlib.import_module("webapp")
        legacy = {"/captain/cards", "/captain/api/chats", "/captain/events"}
        for method, template in self.contract["routes"]:
            path = (
                template.replace("{seat_id}", "bot-a")
                .replace("{sha256}", "a" * 64)
                .replace("/cards/{id}", f"/cards/{support.CARD_ID}")
                .replace("/asks/{id}", f"/asks/{LEDGER}:3:a42")
            )
            with self.subTest(route=template):
                allowed = self.captain.allowed(path) or self.bots.allowed(path)
                if allowed is not None:
                    self.assertIn(method, allowed.split(", "))
                elif path == "/captain/media":
                    self.assertEqual(method, "POST")
                elif path.startswith("/captain/media/") or path in legacy:
                    self.assertEqual(method, "GET")
                else:
                    seat = chat.CHAT_SEAT_PATH.fullmatch(path) is not None
                    post = chat.CHAT_SEAT_POST.fullmatch(path) is not None
                    self.assertTrue((seat and method == "GET") or (post and method == "POST"))

    def test_the_answers_carry_exactly_the_agreed_keys(self) -> None:
        shapes = self.contract["shapes"]
        self.sync()
        meta = self.ask("GET", "/captain/api/meta").payload
        fleets = self.ask("GET", "/captain/fleets").payload
        self.assertEqual(set(meta), set(shapes["meta"]))
        self.assertEqual(set(fleets), set(shapes["fleets"]))
        machine = fleets["machines"][0]
        self.assertEqual(set(machine), set(shapes["machine"]))
        self.assertEqual(set(machine["ledgers"][0]), set(shapes["ledger"]["required"]))
        self.assertEqual(set(fleets["asks"][0]), set(shapes["ask"]))
        self.assertEqual(set(fleets["projects"][0]), set(shapes["project"]))
        self.assertEqual(set(fleets["projects"][0]["counts"]), set(shapes["projectCounts"]))
        self.assertEqual(set(fleets["queue"][0]), set(shapes["queueEntry"]))
        card = fleets["cards"][0]
        self.assertEqual(set(card), set(shapes["fleetCard"]))
        self.assertEqual(set(card["origin"]), set(shapes["origin"]))
        self.assertEqual(set(card["proof"][0]), set(shapes["proof"]))
        answered = self.answer().payload
        self.assertEqual(set(answered), set(shapes["commandReply"]))
        self.assertEqual(set(self.store.fleets()["cards"][0]["answer"]), set(shapes["answer"]))
        saved = self.ask("PUT", "/captain/api/preferences", {"theme": "light", "csrf": "t"}).payload
        self.assertEqual(set(saved), set(shapes["preferencesReply"]))

    def test_a_ledger_carries_the_waiter_alert_only_while_the_waiter_is_down(self) -> None:
        shape = self.contract["shapes"]["ledger"]
        stated = {"commander_waiter": "up", "since": "2026-12-09T21:00:00Z"}
        self.sync(health=stated)
        healthy = self.ask("GET", "/captain/fleets").payload["machines"][0]["ledgers"][0]
        self.assertEqual(set(healthy), set(shape["required"]))
        self.sync(6, health={**stated, "commander_waiter": "down"})
        down = self.ask("GET", "/captain/fleets").payload["machines"][0]["ledgers"][0]
        self.assertEqual(set(down), set(shape["required"]) | set(shape["optional"]))
        self.assertEqual(down["waiterDown"], {"since": stated["since"]})

    def test_the_vocabularies_match_the_store(self) -> None:
        store = support.v2_store
        self.assertEqual(tuple(self.contract["themes"]), store.THEMES)
        self.assertEqual(tuple(self.contract["machineStates"]), store.MACHINE_STATES)
        self.assertEqual(set(self.contract["ledgerStatePrecedence"]), set(store.LEDGER_STATES))
        self.assertEqual(set(self.contract["terminalAnswerStates"]), set(store.TERMINAL_STATES))
        self.assertEqual(self.contract["mediaCsp"], support.media_rules.MEDIA_CSP)
        self.assertEqual(tuple(self.contract["features"]), support.captain_v2.FEATURES)

    def test_the_media_rules_are_the_same_bytes_in_both_home_stores(self) -> None:
        local = self.server / "qd-local"
        for name in ("media_rules.py", "picture_clean.py"):
            with self.subTest(name):
                hosted = (self.server / "qd-web" / name).read_bytes()
                self.assertEqual((local / name).read_bytes(), hosted)


if __name__ == "__main__":
    unittest.main()
