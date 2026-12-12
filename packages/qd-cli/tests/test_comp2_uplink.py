import base64
import contextlib
import io
import itertools
import json
import os
import pathlib
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Iterable, Mapping
from unittest import mock

sys.path[:0] = [str(pathlib.Path(__file__).resolve().parent), str(pathlib.Path(__file__).resolve().parents[1])]

from comp2_uplink_support import (
    EPOCH,
    KEY_ID,
    LEDGER_A,
    LEDGER_B,
    MACHINE,
    SERVER_NONCE,
    FakeLedger,
    FakeLedgerSockets,
    FakeServer,
    LineSocketServer,
    LoopbackHttp,
    Signer,
    card_of,
    digested,
    fleet_document,
    ledger_reply,
    promptly,
    proof_entry,
    refused_reply,
    resolve_payload,
    snapshot_ack,
    sse_frame,
    write_atomic,
    write_fleet,
    write_hold_token,
    write_pin,
    writer_problem,
)

from qd_cli import cli, command_verify, sockline, uplink
from qd_cli.command_verify import ALG_ED25519, KEY_FILE_FORMAT
from qd_cli.contracts import canonical_json, default_contracts_dir
from qd_cli.fsutil import sha256_hex
from qd_cli.httpwire import Secret
from qd_cli.media_upload import MediaFacts
from qd_cli.uplink import (
    CARD_RESOLVE,
    FENCE,
    FETCH_PROOF,
    RANK_EDIT,
    CommandRejectedError,
    HttpUplinkServer,
    KeyRing,
    LinkDownError,
    ServerRefusedError,
    SseStream,
    Uplink,
    UplinkConfig,
    new_nonce,
    read_status,
    verify_command,
)
from qd_cli.wire import WireConfigError

QD = pathlib.Path(__file__).resolve().parents[1] / "bin" / "qd"
RFC_8032_VECTORS = (
    (
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "",
        (
            "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46b"
            "d25bf5f0595bbe24655141438e7a100b"
        ),
    ),
    (
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "72",
        (
            "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c"
            "387b2eaeb4302aeeb00d291612bb0c00"
        ),
    ),
    (
        "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
        "af82",
        (
            "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc659"
            "4a7c15e9716ed28dc027beceea1ec40a"
        ),
    ),
)
HOLD = "hold-7f3a"
TOKEN = "machine-token-for-tests"
ED25519_BASE = "5866666666666666666666666666666666666666666666666666666666666666"
LOW_ORDER_POINTS = (
    "0100000000000000000000000000000000000000000000000000000000000000",
    "ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
    "0000000000000000000000000000000000000000000000000000000000000000",
    "0000000000000000000000000000000000000000000000000000000000000080",
    "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc05",
    "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc85",
    "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a",
    "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac03fa",
    "0100000000000000000000000000000000000000000000000000000000000080",
    "edffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
    "eeffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
)
SMALL = MediaFacts(sha256_hex(b"ok"), 2, "text/plain")
REFUSING_STATUSES = (400, 401, 403, 404, 409, 413, 422, 429, 500, 502, 503)
WEBM = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\x82\x84webm" + bytes(range(256)) * 300
PAGE = b"<!doctype html><html><body>pytest 99/99 passed</body></html>\n"
TRANSPORT_HEADERS = frozenset({"accept-encoding", "host"})
ANSWER_KEYS = {
    "answer_state",
    "ask_id",
    "command_kind",
    "detail",
    "epoch",
    "ledger_id",
    "raw_card_id",
    "recorded_at_unix",
    "request_key",
}


def flipped(data: bytes, index: int = 0) -> bytes:
    return data[:index] + bytes([data[index] ^ 1]) + data[index + 1 :]


def contract(name: str) -> dict[str, object]:
    document = json.loads((default_contracts_dir() / name).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def writer(request: dict[str, object]) -> dict[str, object]:
    problem = writer_problem(request)
    if problem is not None:
        return refused_reply(problem)
    if request["op"] == FENCE:
        return ledger_reply("voided", request, target_request_key=request["target_request_key"])
    return ledger_reply("applied", request)


def ed25519_verify(public: bytes, message: bytes, signature: bytes) -> bool:
    return command_verify.verify_signature(ALG_ED25519, public, message, signature)


class Ed25519Test(unittest.TestCase):
    def test_rfc_8032_golden_vectors_verify(self) -> None:
        for public_hex, message_hex, signature_hex in RFC_8032_VECTORS:
            with self.subTest(message=message_hex):
                public, message = bytes.fromhex(public_hex), bytes.fromhex(message_hex)
                self.assertTrue(ed25519_verify(public, message, bytes.fromhex(signature_hex)))

    def test_a_tampered_signature_message_or_key_is_rejected(self) -> None:
        for public_hex, message_hex, signature_hex in RFC_8032_VECTORS:
            public, message = bytes.fromhex(public_hex), bytes.fromhex(message_hex)
            signature = bytes.fromhex(signature_hex)
            with self.subTest(message=message_hex):
                for index in (0, 31, 32, 63):
                    self.assertFalse(ed25519_verify(public, message, flipped(signature, index)))
                self.assertFalse(ed25519_verify(public, message + b"\x00", signature))
                self.assertFalse(ed25519_verify(flipped(public), message, signature))

    def test_malformed_and_non_canonical_inputs_are_rejected(self) -> None:
        public, signature = (bytes.fromhex(RFC_8032_VECTORS[0][index]) for index in (0, 2))
        response = int.from_bytes(signature[32:], "little") + command_verify.GROUP_ORDER
        self.assertFalse(ed25519_verify(public, b"", signature[:32] + response.to_bytes(32, "little")))
        self.assertFalse(ed25519_verify(public, b"", signature[:63]))
        self.assertFalse(ed25519_verify(public, b"", signature + b"\x00"))
        self.assertFalse(ed25519_verify(public[:31], b"", signature))
        self.assertFalse(ed25519_verify(public + b"\x00", b"", signature))
        self.assertFalse(ed25519_verify(b"\xff" * 32, b"", signature))
        self.assertFalse(ed25519_verify(public, b"", b"\xff" * 32 + signature[32:]))

    def test_the_test_signer_agrees_with_the_verifier_for_each_algorithm(self) -> None:
        for alg in (command_verify.ALG_COMPOSITE, ALG_ED25519):
            with self.subTest(alg=alg):
                signer = Signer(alg=alg)
                signature = signer.sign(b"canonical header")
                other = Signer(b"another signer", alg).public
                self.assertTrue(command_verify.verify_signature(alg, signer.public, b"canonical header", signature))
                self.assertFalse(command_verify.verify_signature(alg, signer.public, b"canonical headeR", signature))
                self.assertFalse(command_verify.verify_signature(alg, other, b"canonical header", signature))

    def test_a_low_order_public_key_is_never_trusted(self) -> None:
        forged = bytes.fromhex(ED25519_BASE) + (1).to_bytes(32, "little")
        for encoded in LOW_ORDER_POINTS:
            with self.subTest(public=encoded):
                public = bytes.fromhex(encoded)
                accepted = [number for number in range(64) if ed25519_verify(public, bytes([number]), forged)]
                self.assertEqual(accepted, [])
                self.assertFalse(command_verify.validate_public_key(ALG_ED25519, public))


class UplinkCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="qd2-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.fleets_root = self.tmp / "sfleet" / "fleets"
        self.keys_dir = self.tmp / "keys"
        self.state_dir = self.tmp / "state"
        self.signer = Signer()
        self.signer.pin(self.keys_dir)
        self.server = FakeServer()
        self.sockets = FakeLedgerSockets(self.server.events)
        self.now = float(EPOCH)
        counter = itertools.count(1)
        self.uplink = Uplink(
            UplinkConfig(MACHINE, self.fleets_root, state_dir=self.state_dir, tick_seconds=0.01),
            self.server,
            KeyRing(self.keys_dir),
            self.sockets,
            clock=lambda: self.now,
            nonce=lambda: f"nonce-{next(counter):04d}",
        )
        self.doc_a = fleet_document(LEDGER_A, fleet="main")
        self.doc_b = fleet_document(LEDGER_B, fleet="side")
        self.root_a = write_fleet(self.fleets_root, "main", self.doc_a)
        self.root_b = write_fleet(self.fleets_root, "side", self.doc_b)

    def sync(self) -> None:
        self.uplink.rotate()
        self.uplink.scan()
        self.uplink.push()

    def step(self, seconds: float = 0.0) -> None:
        self.now += seconds
        self.uplink.scan()
        self.uplink.push()

    def run_until(self, ready: Callable[[], bool], timeout: float = 5.0) -> None:
        stop = threading.Event()
        worker = threading.Thread(target=self.uplink.run, args=(stop,), daemon=True)
        worker.start()
        deadline = time.monotonic() + timeout
        while not ready() and time.monotonic() < deadline and worker.is_alive():
            time.sleep(0.005)
        alive = worker.is_alive()
        stop.set()
        worker.join(timeout)
        self.assertFalse(worker.is_alive())
        self.assertTrue(alive)
        self.assertTrue(ready())

    def resolve(
        self, request_key: str = "rk-1", document: Mapping[str, object] | None = None, note: str = ""
    ) -> dict[str, object]:
        chosen = document or self.doc_a
        return self.signer.command(
            CARD_RESOLVE, resolve_payload(chosen, note=note), request_key, ledger_id=str(chosen["ledger_id"])
        )

    def fence(self, target: str, ledger_id: str = LEDGER_A) -> dict[str, object]:
        payload: dict[str, object] = {"target_request_key": target, "void_if_absent": True}
        return self.signer.command(FENCE, payload, f"fence-{target}", ledger_id=ledger_id, expires_at_unix=None)

    def uploaded(self) -> str:
        return canonical_json([self.server.events, self.server.snapshots, self.server.receipts])

    def pushed_ledgers(self) -> list[object]:
        return [event[2] for event in self.server.snapshot_events()]

    def fleets(self) -> dict[str, dict[str, object]]:
        listed = self.uplink.status()["fleets"]
        assert isinstance(listed, list)
        return {str(item["fleet"]): item for item in listed}

    def assert_nothing_ran(self) -> None:
        self.assertEqual((self.sockets.calls, self.server.receipts, self.server.media), ([], [], []))


class SessionTest(UplinkCase):
    def test_the_command_stream_opens_before_any_snapshot_and_every_fleet_is_pushed(self) -> None:
        self.run_until(lambda: len(self.server.snapshot_events()) >= 2)
        self.assertEqual(self.server.events[0], ("open",))
        self.assertEqual(
            sorted(self.server.snapshot_events()),
            [("snapshot", "nonce-0001", LEDGER_A, 3, 10), ("snapshot", "nonce-0001", LEDGER_B, 3, 10)],
        )
        self.assertTrue(self.server.streams[0].closed.is_set())

    def test_reconnect_takes_a_fresh_nonce_reopens_the_stream_first_and_pushes_again(self) -> None:
        def drop_once() -> bool:
            if len(self.server.snapshot_events()) == 2:
                self.server.streams[0].close()
            return len(self.server.snapshot_events()) >= 4

        with mock.patch.object(uplink, "BACKOFF_MIN_SECONDS", 0.01):
            self.uplink.backoff = 0.01
            self.run_until(drop_once)
        self.assertEqual(self.server.nonces(), ["nonce-0001", "nonce-0002"])
        opened = [index for index, event in enumerate(self.server.events) if event == ("open",)]
        again = [index for index, event in enumerate(self.server.events) if event[1:2] == ("nonce-0002",)]
        self.assertEqual(len(opened), 2)
        self.assertLess(opened[1], min(again))
        self.assertEqual(
            sorted(self.server.events[index][1:3] for index in again),
            [("nonce-0002", LEDGER_A), ("nonce-0002", LEDGER_B)],
        )

    def test_an_unreachable_server_backs_off_without_exiting_and_then_connects(self) -> None:
        self.server.down = True
        seen_down: list[str] = []

        def recover() -> bool:
            if self.uplink.link_error:
                seen_down.append(self.uplink.link_error)
                self.server.down = False
            return len(self.server.snapshot_events()) >= 2

        with mock.patch.object(uplink, "BACKOFF_MIN_SECONDS", 0.01):
            self.uplink.backoff = 0.01
            self.run_until(recover)
        self.assertIn("not reachable", seen_down[0])
        self.assertEqual(sorted(self.pushed_ledgers()), [LEDGER_A, LEDGER_B])
        self.assertEqual(len(self.server.nonces()), 1)

    def test_a_wrapped_command_on_the_stream_is_run_and_its_receipt_posted(self) -> None:
        fed: list[bool] = []

        def feed() -> bool:
            if self.server.streams and len(self.server.snapshot_events()) >= 2 and not fed:
                fed.append(True)
                self.server.streams[0].items.put({"command": self.resolve(note="Go"), "note": "Go"})
            return self.server.receipt_seen.is_set()

        self.run_until(feed)
        self.assertEqual(self.server.receipt_states(), [("rk-1", "applied")])
        self.assertEqual(
            [(fleet, request["op"], request["note"]) for fleet, request in self.sockets.calls],
            [("main", CARD_RESOLVE, "Go")],
        )

    def test_a_refused_receipt_or_a_dead_socket_never_ends_the_running_uplink(self) -> None:
        self.server.refused_receipts = {"rk-1"}
        self.sockets.down = {"side"}
        fed: list[bool] = []

        def feed() -> bool:
            if self.server.streams and len(self.server.snapshot_events()) >= 2 and not fed:
                fed.append(True)
                for raw in (
                    {"command": self.resolve("rk-1"), "note": ""},
                    {"command": self.resolve("rk-2", self.doc_b), "note": ""},
                    {"command": self.resolve("rk-3"), "note": ""},
                ):
                    self.server.streams[0].items.put(raw)
            return sum(self.uplink.status()["outcomes"].values()) >= 3

        self.run_until(feed)
        self.assertEqual(self.server.receipt_states(), [("rk-3", "applied")])
        self.assertEqual(self.uplink.outcomes, {"applied": 1, "server_refused": 1, "socket_down": 1})


class NonceRotationTest(UplinkCase):
    def push_seq(self, seq: int, epoch: int = 3) -> bool:
        write_fleet(self.fleets_root, "main", fleet_document(LEDGER_A, epoch=epoch, seq=seq))
        rotated = self.uplink.scan()
        self.uplink.push()
        return rotated

    def test_a_fresh_nonce_fits_the_servers_rule_and_never_repeats(self) -> None:
        made = [new_nonce() for _ in range(64)]
        self.assertEqual(len(set(made)), 64)
        self.assertEqual([nonce for nonce in made if SERVER_NONCE.fullmatch(nonce) is None], [])

    def test_the_nonce_holds_while_the_ledger_only_moves_forward(self) -> None:
        self.sync()
        self.assertFalse(self.push_seq(11))
        self.assertFalse(self.push_seq(11))
        self.assertFalse(self.push_seq(1, epoch=4))
        self.assertEqual(self.server.nonces(), ["nonce-0001"])
        self.assertEqual(
            [event[3:5] for event in self.server.snapshot_events() if event[2] == LEDGER_A], [(3, 10), (3, 11), (4, 1)]
        )

    def test_a_seq_decrease_rotates_the_nonce_before_the_rewound_snapshot_goes_up(self) -> None:
        self.sync()
        self.assertTrue(self.push_seq(9))
        self.assertEqual(self.uplink.session_nonce, "nonce-0002")
        self.assertIn(("snapshot", "nonce-0002", LEDGER_A, 3, 9), self.server.events)
        self.assertNotIn(("snapshot", "nonce-0001", LEDGER_A, 3, 9), self.server.events)
        self.assertIn(("snapshot", "nonce-0002", LEDGER_B, 3, 10), self.server.events)

    def test_an_epoch_decrease_rotates_the_nonce_even_with_a_higher_seq(self) -> None:
        self.sync()
        self.assertTrue(self.push_seq(999, epoch=2))
        self.assertEqual(self.uplink.session_nonce, "nonce-0002")
        self.assertFalse(self.push_seq(1000, epoch=2))
        self.assertEqual(self.uplink.session_nonce, "nonce-0002")

    def test_every_decrease_takes_another_fresh_nonce(self) -> None:
        self.sync()
        seen = {self.uplink.session_nonce}
        for seq in (9, 8, 7):
            self.assertTrue(self.push_seq(seq))
            self.assertNotIn(self.uplink.session_nonce, seen)
            seen.add(self.uplink.session_nonce)

    def test_the_running_uplink_reopens_the_stream_with_the_rotated_nonce(self) -> None:
        rewound = ("snapshot", "nonce-0002", LEDGER_A, 3, 2)

        def rewind_once() -> bool:
            if len(self.server.snapshot_events()) == 2:
                write_fleet(self.fleets_root, "main", fleet_document(LEDGER_A, seq=2))
            return rewound in self.server.events

        self.run_until(rewind_once)
        opened = [index for index, event in enumerate(self.server.events) if event == ("open",)]
        self.assertEqual(len(opened), 2)
        self.assertLess(opened[1], self.server.events.index(rewound))
        self.assertTrue(self.server.streams[0].closed.is_set())


class SnapshotTest(UplinkCase):
    def test_the_uploaded_snapshot_is_the_public_projection_byte_for_byte(self) -> None:
        self.sync()
        pushed = {str(snapshot["ledger_id"]): snapshot for _, snapshot in self.server.snapshots}
        on_disk = json.loads((self.root_a / "projection" / "fleet-1.json").read_text(encoding="utf-8"))
        self.assertEqual(canonical_json(pushed[LEDGER_A]), canonical_json(on_disk))

    def test_a_refused_snapshot_is_not_counted_as_pushed_and_goes_up_again(self) -> None:
        self.server.refused_ledgers = {LEDGER_A}
        self.sync()
        main = self.fleets()["main"]
        self.assertEqual((main["synced"], main["error"]), (False, "the snapshot was refused: HTTP 503"))
        self.server.refused_ledgers = set()
        self.step(1)
        self.assertEqual(self.pushed_ledgers(), [LEDGER_A, LEDGER_B, LEDGER_A])
        main = self.fleets()["main"]
        self.assertEqual((main["synced"], main["error"]), (True, ""))

    def test_an_unchanged_snapshot_is_posted_once_per_session(self) -> None:
        self.sync()
        for _ in range(3):
            self.step(30)
        self.assertEqual(self.pushed_ledgers(), [LEDGER_A, LEDGER_B])
        write_fleet(self.fleets_root, "side", fleet_document(LEDGER_B, fleet="side", seq=11))
        self.step()
        self.assertEqual(self.pushed_ledgers(), [LEDGER_A, LEDGER_B, LEDGER_B])


class FrameTest(UplinkCase):
    def setUp(self) -> None:
        super().setUp()
        self.sync()

    def test_the_wrapped_command_frame_runs_and_carries_the_captains_note(self) -> None:
        for number, note in enumerate(("Ship it today", "Zażółć ✓\nsecond line", "")):
            with self.subTest(note=note):
                command = self.resolve(f"rk-{number}", note=note)
                self.assertEqual(self.uplink.handle({"command": command, "note": note}), "applied")
                fleet, request = self.sockets.calls[-1]
                self.assertEqual((fleet, request["command"], request["note"]), ("main", command, note))
                self.assertEqual(self.server.receipt_states()[-1], (f"rk-{number}", "applied"))

    def test_a_bare_fence_frame_is_settled(self) -> None:
        fence = self.fence("rk-1")
        self.assertEqual(self.uplink.handle(fence), "voided")
        self.assertEqual(self.sockets.calls[0][1]["command"], fence)
        self.assertEqual(self.server.receipt_states(), [("rk-1", "voided")])

    def test_a_bare_command_envelope_runs_with_an_empty_note(self) -> None:
        self.assertEqual(self.uplink.handle(self.resolve()), "applied")
        self.assertEqual(self.sockets.calls[0][1]["note"], "")

    def test_a_wrapper_around_anything_but_one_envelope_is_dropped(self) -> None:
        command = self.resolve()
        for raw in (
            {"command": "not an envelope", "note": ""},
            {"command": None, "note": ""},
            {"command": [command], "note": ""},
            {"command": {"command": command}, "note": ""},
            {"note": "only a note"},
            [command],
            "command",
            None,
        ):
            with self.subTest(raw=raw):
                self.assertEqual(self.uplink.handle(raw), "malformed")
        self.assert_nothing_ran()

    def test_a_note_that_does_not_match_the_signed_hash_is_refused_before_the_socket(self) -> None:
        for signed_note, sent_note in (("Go", "Go away"), ("", "slipped in"), ("Go", "go"), ("Go", "Go ")):
            with self.subTest(signed=signed_note, sent=sent_note):
                frame = {"command": self.resolve(note=signed_note), "note": sent_note}
                self.assertEqual(self.uplink.handle(frame), "note_hash_mismatch")
        self.assert_nothing_ran()
        self.assertEqual(self.uplink.outcomes, {"note_hash_mismatch": 4})


class FenceTest(UplinkCase):
    def test_a_fence_from_the_snapshot_ack_is_verified_forwarded_and_receipted(self) -> None:
        fence = self.fence("rk-1")
        self.server.fences = {LEDGER_A: [fence]}
        self.sync()
        self.assertEqual(
            self.sockets.calls,
            [("main", {"command": fence, "op": FENCE, "target_request_key": "rk-1", "void_if_absent": True})],
        )
        self.assertEqual(
            self.server.receipts,
            [
                {
                    "answer_state": "voided",
                    "ask_id": "",
                    "command_kind": FENCE,
                    "detail": {},
                    "epoch": 3,
                    "ledger_id": LEDGER_A,
                    "raw_card_id": "",
                    "recorded_at_unix": EPOCH,
                    "request_key": "rk-1",
                }
            ],
        )
        main = self.fleets()["main"]
        self.assertEqual((main["pending_fences"], main["synced"]), (0, True))

    def test_a_fence_for_an_already_applied_request_reports_the_recorded_result(self) -> None:
        self.sync()
        self.assertEqual(self.uplink.handle(self.resolve("rk-1")), "applied")
        self.server.fences = {LEDGER_A: [self.fence("rk-1")]}
        self.sync()
        self.assertEqual(self.server.receipt_states(), [("rk-1", "applied"), ("rk-1", "applied")])

    def test_a_fence_listed_twice_is_settled_once(self) -> None:
        self.server.fences = {LEDGER_A: [self.fence("rk-1"), self.fence("rk-1")]}
        self.sync()
        self.assertEqual(self.sockets.ops(), [("main", FENCE)])
        self.assertEqual(self.server.receipt_states(), [("rk-1", "voided")])

    def test_a_tampered_or_misrouted_fence_is_never_forwarded(self) -> None:
        tampered = self.fence("rk-1")
        tampered["payload"] = {"target_request_key": "rk-2", "void_if_absent": True}
        forged = {**self.fence("rk-3"), "signature_hex": "00" * 64}
        applying = self.signer.command(
            FENCE, {"target_request_key": "rk-4", "void_if_absent": False}, "fence-rk-4", expires_at_unix=None
        )
        primary = self.resolve("rk-5")
        listed = [tampered, forged, applying, primary, self.fence("rk-6", LEDGER_B), "not an envelope"]
        self.server.fences = {LEDGER_A: listed}
        self.sync()
        self.assertEqual((self.sockets.calls, self.server.receipts), ([], []))
        self.assertEqual(
            self.uplink.outcomes,
            {
                "payload_mismatch": 1,
                "bad_signature": 1,
                "fence_not_void_only": 1,
                "not_a_fence_for_this_ledger": 2,
                "malformed": 1,
            },
        )
        self.assertTrue(self.fleets()["main"]["synced"])

    def test_an_ack_without_a_fence_list_settles_nothing(self) -> None:
        for ack in ({}, {"fences": None}, {"fences": {"rk-1": self.fence("rk-1")}}, {"fences": "rk-1"}):
            with self.subTest(ack=ack), mock.patch.object(self.server, "post_snapshot", return_value=ack):
                self.sync()
                self.assertEqual(self.sockets.calls, [])
                self.assertTrue(self.fleets()["main"]["synced"])

    def test_a_fence_on_the_live_stream_waits_for_a_dead_socket_and_settles_later(self) -> None:
        self.sync()
        self.sockets.down = {"main"}
        self.assertEqual(self.uplink.handle(self.fence("rk-1")), "socket_down")
        self.assertEqual(self.uplink.handle(self.fence("rk-1")), "socket_down")
        self.assertEqual(self.server.receipts, [])
        self.assertEqual(self.fleets()["main"]["pending_fences"], 1)
        self.sockets.down = set()
        self.uplink.push()
        self.assertEqual(self.server.receipt_states(), [("rk-1", "voided")])

    def test_a_link_lost_while_reporting_a_fence_keeps_it_for_the_next_session(self) -> None:
        self.server.fences = {LEDGER_A: [self.fence("rk-1")]}

        def lose_link(_receipt: Mapping[str, object]) -> None:
            raise LinkDownError("the server is not reachable")

        with mock.patch.object(self.server, "post_answer_receipt", lose_link), self.assertRaises(LinkDownError):
            self.sync()
        self.assertEqual(self.fleets()["main"]["pending_fences"], 1)
        self.sync()
        self.assertEqual(self.server.receipt_states(), [("rk-1", "voided")])
        self.assertEqual(self.fleets()["main"]["pending_fences"], 0)


class KeyRingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="qd2-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.keys_dir = self.tmp / "keys"
        self.signer = Signer()
        self.pinned = self.signer.pin(self.keys_dir)
        self.keys = KeyRing(self.keys_dir)

    def repin(self, text: str) -> None:
        self.pinned.chmod(0o644)
        self.pinned.write_text(text, encoding="ascii")
        self.pinned.chmod(0o444)

    def document(self, **changes: object) -> str:
        return canonical_json({"format": KEY_FILE_FORMAT, **self.signer.entry(), **changes})

    def assert_pinned(self) -> None:
        pinned = self.keys.pinned_key(KEY_ID)
        assert pinned is not None
        self.assertEqual((pinned.key_id, pinned.alg, pinned.public_key), (KEY_ID, self.signer.alg, self.signer.public))

    def test_a_pinned_key_is_read_by_its_key_id(self) -> None:
        self.assert_pinned()
        self.assertIsNone(self.keys.pinned_key("qd-web-test-9"))
        self.assertIsNone(KeyRing(self.tmp / "absent").pinned_key(KEY_ID))

    def test_a_public_key_file_that_is_not_0444_is_not_trusted(self) -> None:
        for mode in (0o644, 0o600, 0o664, 0o400, 0o440, 0o445, 0o555):
            with self.subTest(mode=oct(mode)):
                self.pinned.chmod(mode)
                self.assertIsNone(self.keys.pinned_key(KEY_ID))
        self.pinned.chmod(0o444)
        self.assert_pinned()

    def test_a_symlinked_or_hard_linked_key_file_is_not_trusted(self) -> None:
        os.link(self.pinned, self.keys_dir / "second-name")
        self.assertIsNone(self.keys.pinned_key(KEY_ID))
        (self.keys_dir / "second-name").unlink()
        self.assert_pinned()
        real = self.keys_dir / "elsewhere"
        self.pinned.rename(real)
        self.pinned.symlink_to(real)
        self.assertIsNone(self.keys.pinned_key(KEY_ID))

    def test_a_key_file_that_is_not_one_command_key_document_is_not_trusted(self) -> None:
        good = self.signer.public.hex()
        malformed = (
            "not json\n",
            "",
            good + "\n",
            self.document(format="command-key/1"),
            self.document(key_id="qd-web-test-9"),
            self.document(alg=ALG_ED25519),
            self.document(alg="rsa"),
            self.document(public_key=good[:-2]),
            self.document(public_key=good + "00"),
            self.document(public_key=good.upper()),
            self.document(public_key=good[:-1] + "g"),
            self.document(public_key=flipped(self.signer.public, len(self.signer.public) - 1).hex()),
            self.document(note="extra"),
            canonical_json(self.signer.entry()),
            canonical_json([self.document()]),
            self.document() + " " * uplink.KEY_FILE_BYTES,
        )
        for text in malformed:
            with self.subTest(text=text[:60]):
                self.repin(text)
                self.assertIsNone(self.keys.pinned_key(KEY_ID))
        self.repin(f"  {self.document()}\n\n")
        self.assert_pinned()

    def test_a_keys_directory_that_others_can_write_or_own_is_not_trusted(self) -> None:
        for mode in (0o775, 0o757, 0o777, 0o722):
            with self.subTest(mode=oct(mode)):
                self.keys_dir.chmod(mode)
                self.assertIsNone(self.keys.pinned_key(KEY_ID))
        self.keys_dir.chmod(0o755)
        with mock.patch.object(os, "geteuid", return_value=os.geteuid() + 1):
            self.assertIsNone(self.keys.pinned_key(KEY_ID))
        self.keys_dir.chmod(0o700)
        self.assert_pinned()

    def test_a_key_id_never_reaches_outside_the_keys_directory(self) -> None:
        outside = self.tmp / "outside.pub"
        shutil.copy(self.pinned, outside)
        outside.chmod(0o444)
        nested = self.keys_dir / "nested"
        nested.mkdir()
        shutil.copy(self.pinned, nested / "inner.pub")
        (nested / "inner.pub").chmod(0o444)
        for key_id in ("../outside", "nested/inner", str(self.tmp / "outside"), "", ".", "..", None, 7, [KEY_ID]):
            with self.subTest(key_id=key_id):
                self.assertIsNone(self.keys.pinned_key(key_id))

    def test_a_fifo_in_place_of_the_public_key_never_blocks(self) -> None:
        self.pinned.unlink()
        os.mkfifo(self.pinned, 0o444)
        self.assertIsNone(promptly(lambda: self.keys.pinned_key(KEY_ID)))


class VerificationTest(UplinkCase):
    def setUp(self) -> None:
        super().setUp()
        self.sync()
        self.keys = KeyRing(self.keys_dir)

    def assert_dropped(self, command: object, reason: str) -> None:
        self.assertEqual(self.uplink.handle(command), reason)
        self.assert_nothing_ran()

    def assert_rejected(self, command: object, reason: str) -> None:
        with self.assertRaises(CommandRejectedError) as caught:
            verify_command(command, self.keys, MACHINE)
        self.assertEqual(caught.exception.reason, reason)

    def header_of(self, command: Mapping[str, object]) -> dict[str, object]:
        header = command["header"]
        assert isinstance(header, dict)
        return header

    def resigned(self, **changes: object) -> dict[str, object]:
        command = self.resolve()
        payload = command["payload"]
        assert isinstance(payload, dict)
        return self.signer.envelope({**self.header_of(command), **changes}, payload)

    def test_the_contract_golden_vector_verifies_against_the_pinned_key(self) -> None:
        signed = contract("card-resolve-1.json")["signed"]
        assert isinstance(signed, dict)
        keys_dir = self.tmp / "contract-keys"
        keys_dir.mkdir(mode=0o755)
        key_id = str(signed["header"]["key_id"])
        entry = {"alg": signed["alg"], "key_id": key_id, "public_key": signed["public_key_hex"]}
        write_pin(keys_dir / f"{key_id}.pub", {"format": KEY_FILE_FORMAT, **entry})
        envelope = {name: signed[name] for name in ("header", "payload", "signature_hex")}
        command = verify_command(envelope, KeyRing(keys_dir), "machine-host-a")
        self.assertEqual(
            (command.kind, command.request_key, command.ledger_id, command.epoch, command.expires_at_unix),
            (CARD_RESOLVE, "rk-a42-0001", "00000000-0000-4000-8000-000000000001", 3, 1796847030),
        )
        self.assertEqual((command.payload, command.envelope), (signed["payload"], envelope))
        with self.assertRaisesRegex(CommandRejectedError, "bad_signature"):
            verify_command({**envelope, "header": {**signed["header"], "epoch": 4}}, KeyRing(keys_dir), MACHINE)

    def test_the_signature_covers_the_canonical_header_and_nothing_else(self) -> None:
        command = self.resolve()
        header, payload = self.header_of(command), command["payload"]
        assert isinstance(payload, dict)
        shuffled = {
            "signature_hex": command["signature_hex"],
            "payload": dict(reversed(list(payload.items()))),
            "header": dict(reversed(list(header.items()))),
        }
        self.assertEqual(verify_command(shuffled, self.keys, MACHINE).request_key, "rk-1")
        spaced = json.dumps(header, sort_keys=True).encode("utf-8")
        both = canonical_json({"header": header, "payload": payload}).encode("utf-8")
        for label, message in (("spaced header", spaced), ("header and payload", both)):
            with self.subTest(signed=label):
                wrong_scope = {**command, "signature_hex": self.signer.sign(message).hex()}
                self.assert_rejected(wrong_scope, "bad_signature")

    def test_a_tampered_header_is_a_bad_signature_and_is_dropped_before_any_forwarding(self) -> None:
        command = self.resolve()
        header = self.header_of(command)
        changes: dict[str, object] = {
            "command_kind": RANK_EDIT,
            "epoch": 4,
            "expires_at_unix": EPOCH + 9999,
            "ledger_id": LEDGER_B,
            "machine_uid": "machine-host-b",
            "payload_sha256": sha256_hex(b"other"),
            "request_key": "rk-other",
        }
        for name, value in changes.items():
            with self.subTest(changed=name):
                self.assert_dropped({**command, "header": {**header, name: value}}, "bad_signature")
        signature = bytes.fromhex(str(command["signature_hex"]))
        for index in (0, 31, 32, 63):
            with self.subTest(flipped=index):
                self.assert_dropped({**command, "signature_hex": flipped(signature, index).hex()}, "bad_signature")

    def test_a_tampered_payload_is_dropped_even_though_the_header_still_verifies(self) -> None:
        command = self.resolve()
        payload = resolve_payload(self.doc_a)
        for label, swapped in (
            ("another option", {**payload, "option_key": "B"}),
            ("another revision", {**payload, "rev": 4}),
            ("an extra field", {**payload, "extra": 1}),
            ("a missing field", {name: value for name, value in payload.items() if name != "rev"}),
            ("nothing", {}),
        ):
            with self.subTest(payload=label):
                self.assert_dropped({**command, "payload": swapped}, "payload_mismatch")

    def test_a_payload_with_the_wrong_fields_for_its_kind_is_dropped_even_when_signed(self) -> None:
        self.assert_dropped(self.signer.command(RANK_EDIT, resolve_payload(self.doc_a), "rk-1"), "payload_mismatch")
        extra = {**resolve_payload(self.doc_a), "extra": 1}
        self.assert_dropped(self.signer.command(CARD_RESOLVE, extra, "rk-1"), "payload_mismatch")
        self.assert_dropped(self.signer.command(FETCH_PROOF, {"ask_id": "a42"}, "rk-1"), "payload_mismatch")

    def test_a_signature_from_another_or_an_unpinned_key_is_dropped(self) -> None:
        stranger = Signer(b"a signer nobody pinned")
        self.assert_dropped(stranger.command(CARD_RESOLVE, resolve_payload(self.doc_a), "rk-1"), "bad_signature")
        unknown = stranger.command(CARD_RESOLVE, resolve_payload(self.doc_a), "rk-1", key_id="qd-web-test-9")
        self.assert_dropped(unknown, "unpinned_key")
        stranger.pin(self.keys_dir, "qd-web-test-9")
        self.assertEqual(self.uplink.handle(unknown), "applied")
        mislabelled = self.signer.command(CARD_RESOLVE, resolve_payload(self.doc_a), "rk-2", key_id="qd-web-test-9")
        self.assertEqual(self.uplink.handle(mislabelled), "bad_signature")

    def test_a_key_that_stops_being_pinned_stops_being_trusted_at_once(self) -> None:
        pinned = self.keys_dir / f"{KEY_ID}.pub"
        self.assertEqual(self.uplink.handle(self.resolve("rk-1")), "applied")
        pinned.chmod(0o644)
        self.assertEqual(self.uplink.handle(self.resolve("rk-2")), "unpinned_key")
        pinned.chmod(0o444)
        self.keys_dir.chmod(0o777)
        self.assertEqual(self.uplink.handle(self.resolve("rk-3")), "unpinned_key")
        self.keys_dir.chmod(0o755)
        pinned.unlink()
        self.assertEqual(self.uplink.handle(self.resolve("rk-4")), "unpinned_key")
        self.assertEqual(self.sockets.ops(), [("main", CARD_RESOLVE)])

    def test_a_signature_that_is_not_strict_lower_case_hex_is_dropped(self) -> None:
        command = self.resolve()
        signature = str(command["signature_hex"])
        for altered in (
            signature.upper(),
            f" {signature}",
            f"{signature}\n",
            f"{signature[:64]} {signature[64:]}",
            f"{signature}00",
            signature[:-2],
            "zz",
            "",
        ):
            with self.subTest(altered=altered):
                self.assert_dropped({**command, "signature_hex": altered}, "bad_signature")
        self.assertEqual(self.uplink.handle(command), "applied")

    def test_a_command_for_another_machine_or_ledger_is_dropped(self) -> None:
        payload = resolve_payload(self.doc_a)
        self.assert_dropped(
            self.signer.command(CARD_RESOLVE, payload, "rk-1", machine_uid="machine-host-b"), "wrong_machine"
        )
        self.assert_dropped(
            self.signer.command(CARD_RESOLVE, payload, "rk-1", ledger_id="unknown-ledger"), "unknown_ledger"
        )

    def test_malformed_and_unknown_commands_are_dropped(self) -> None:
        command = self.resolve()
        header = self.header_of(command)
        self.assert_dropped("not an object", "malformed")
        self.assert_dropped({"header": header}, "malformed")
        self.assert_dropped({**command, "payload": "a42"}, "malformed")
        self.assert_dropped({**command, "signature_hex": 7}, "malformed")
        self.assert_dropped({**command, "header": {**header, "extra": 1}}, "malformed")
        self.assert_dropped(
            {**command, "header": {name: value for name, value in header.items() if name != "epoch"}}, "malformed"
        )
        self.assert_dropped(
            self.signer.command("hold_resolve", resolve_payload(self.doc_a), "rk-1"), "unknown_command_kind"
        )
        self.assert_dropped(self.resigned(command_kind=["card_resolve"]), "unknown_command_kind")

    def test_a_signed_header_with_an_unusable_key_epoch_or_expiry_is_malformed(self) -> None:
        changes: dict[str, list[object]] = {
            "request_key": ["", None, 7],
            "ledger_id": [None, 7],
            "epoch": [True, "3", 3.0, None],
            "expires_at_unix": ["soon", 1.5, True, [EPOCH]],
        }
        for name, values in changes.items():
            for value in values:
                with self.subTest(changed=name, value=value):
                    self.assert_dropped(self.resigned(**{name: value}), "malformed")

    def test_a_card_answer_without_an_expiry_verifies_and_keeps_its_facts(self) -> None:
        command = verify_command(self.resigned(expires_at_unix=None, epoch=7), self.keys, MACHINE)
        self.assertEqual((command.expires_at_unix, command.epoch, command.ledger_id), (None, 7, LEDGER_A))

    def test_an_expired_or_replayed_card_answer_is_left_to_the_ledger_to_decide(self) -> None:
        command = self.resolve("rk-1")
        self.assertEqual(self.uplink.handle(command), "applied")
        self.sockets.answer("already_resolved", at="2026-12-09T20:12:05Z", by="cli", option="A")
        self.assertEqual(self.uplink.handle(command), "applied")
        self.assertEqual([request["request_key"] for _, request in self.sockets.calls], ["rk-1", "rk-1"])
        self.assertEqual([request["command"] for _, request in self.sockets.calls], [command, command])
        self.now = float(EPOCH + 3600)
        self.sockets.answer("expired", expires_at_unix=EPOCH + 30)
        self.assertEqual(self.uplink.handle(self.resolve("rk-2")), "expired")
        self.sockets.answer("rejected", reason="epoch_mismatch", current_epoch=4)
        self.assertEqual(self.uplink.handle(self.resolve("rk-3")), "rejected")
        self.assertEqual(
            self.server.receipt_states(),
            [("rk-1", "applied"), ("rk-1", "applied"), ("rk-2", "expired"), ("rk-3", "rejected")],
        )
        self.assertEqual(self.server.receipts[-1]["detail"], {"reason": "epoch_mismatch"})


class CardResolveTest(UplinkCase):
    def setUp(self) -> None:
        super().setUp()
        self.sync()

    def test_the_matching_local_hold_token_and_the_note_ride_only_to_the_fleet_socket(self) -> None:
        write_hold_token(self.root_a, self.doc_a, HOLD)
        command = self.resolve(note="Use the first")
        self.assertEqual(self.uplink.handle({"command": command, "note": "Use the first"}), "applied")
        card = card_of(self.doc_a)
        self.assertEqual(
            self.sockets.calls,
            [
                (
                    "main",
                    {
                        "ask_id": "a42",
                        "command": command,
                        "epoch": 3,
                        "expected_offer_hash": card["offer_hash"],
                        "expected_rev": 3,
                        "ledger_id": LEDGER_A,
                        "local_hold_token": HOLD,
                        "note": "Use the first",
                        "note_sha256": sha256_hex(b"Use the first"),
                        "op": CARD_RESOLVE,
                        "option_key": "A",
                        "raw_card_id": "card-a42-3",
                        "request_key": "rk-1",
                    },
                )
            ],
        )
        self.assertEqual(
            self.server.receipts,
            [
                {
                    "answer_state": "applied",
                    "ask_id": "a42",
                    "command_kind": CARD_RESOLVE,
                    "detail": {},
                    "epoch": 3,
                    "ledger_id": LEDGER_A,
                    "raw_card_id": "card-a42-3",
                    "recorded_at_unix": EPOCH,
                    "request_key": "rk-1",
                }
            ],
        )
        self.assertNotIn(HOLD, self.uploaded())
        self.assertNotIn("Use the first", self.uploaded())

    def test_the_contract_request_reaches_the_socket_with_the_signed_command_and_the_note(self) -> None:
        sample = contract("card-resolve-1.json")
        signed, request = sample["signed"], sample["request"]
        assert isinstance(signed, dict)
        assert isinstance(request, dict)
        ledger_id = str(request["ledger_id"])
        write_fleet(self.fleets_root, "gold", fleet_document(ledger_id, fleet="gold"))
        key_id = str(signed["header"]["key_id"])
        entry = {"alg": signed["alg"], "key_id": key_id, "public_key": signed["public_key_hex"]}
        write_pin(self.keys_dir / f"{key_id}.pub", {"format": KEY_FILE_FORMAT, **entry})
        self.step()
        envelope = {name: signed[name] for name in ("header", "payload", "signature_hex")}
        self.assertEqual(self.uplink.handle({"command": envelope, "note": ""}), "applied")
        expected = {**request, "command": envelope, "local_hold_token": None, "note": ""}
        self.assertEqual(self.sockets.calls, [("gold", expected)])

    def test_a_missing_or_stale_hold_token_is_sent_as_null_and_still_forwarded(self) -> None:
        self.uplink.handle(self.resolve("rk-1"))
        write_hold_token(self.root_a, fleet_document(LEDGER_A, rev=4), HOLD)
        self.uplink.handle(self.resolve("rk-2"))
        write_atomic(self.root_a / "projection" / "hold-tokens.json", b'{"tokens":[{"hold_token":NaN}]}')
        self.uplink.handle(self.resolve("rk-3"))
        self.assertEqual([request["local_hold_token"] for _, request in self.sockets.calls], [None, None, None])
        self.assertEqual([request["request_key"] for _, request in self.sockets.calls], ["rk-1", "rk-2", "rk-3"])

    def test_a_retry_after_card_rotation_still_reaches_the_ledger_and_returns_its_record(self) -> None:
        write_hold_token(self.root_a, self.doc_a, HOLD)
        command = self.resolve("rk-1")
        self.assertEqual(self.uplink.handle(command), "applied")
        rotated = fleet_document(LEDGER_A, seq=11, rev=4)
        write_fleet(self.fleets_root, "main", rotated)
        write_hold_token(self.root_a, rotated, "hold-next")
        self.step()
        self.sockets.answer("hold_superseded", current_rev=4, current_raw_card_id="card-a42-4")
        self.assertEqual(self.uplink.handle(command), "applied")
        self.assertEqual([request["local_hold_token"] for _, request in self.sockets.calls], [HOLD, None])
        self.assertEqual([request["request_key"] for _, request in self.sockets.calls], ["rk-1", "rk-1"])
        self.assertEqual([item["answer_state"] for item in self.server.receipts], ["applied", "applied"])
        self.assertEqual(self.uplink.handle(self.resolve("rk-2")), "superseded")
        self.assertEqual(self.server.receipts[-1]["detail"], {"current_rev": 4})

    def test_rank_edit_is_forwarded_verbatim_and_receipted(self) -> None:
        payload: dict[str, object] = {"ask_id": "a42", "captain_rank": 2}
        command = self.signer.command(RANK_EDIT, payload, "rk-rank")
        self.assertEqual(self.uplink.handle({"command": command, "note": "ignored for a rank"}), "applied")
        self.assertEqual(
            self.sockets.calls,
            [
                (
                    "main",
                    {
                        "ask_id": "a42",
                        "captain_rank": 2,
                        "command": command,
                        "epoch": 3,
                        "ledger_id": LEDGER_A,
                        "op": RANK_EDIT,
                        "request_key": "rk-rank",
                    },
                )
            ],
        )
        receipt = self.server.receipts[0]
        self.assertEqual(
            (receipt["command_kind"], receipt["request_key"], receipt["answer_state"], receipt["raw_card_id"]),
            (RANK_EDIT, "rk-rank", "applied", ""),
        )

    def test_a_refused_receipt_is_counted_and_the_later_fence_reports_the_recorded_answer(self) -> None:
        self.server.refused_receipts = {"rk-1"}
        self.assertEqual(self.uplink.handle(self.resolve("rk-1")), "server_refused")
        self.assertEqual((self.uplink.outcomes, self.server.receipts), ({"server_refused": 1}, []))
        self.server.refused_receipts = set()
        self.assertEqual(self.uplink.handle(self.fence("rk-1")), "applied")
        self.assertEqual(self.server.receipt_states(), [("rk-1", "applied")])

    def test_a_lost_link_while_posting_the_receipt_surfaces_for_reconnect(self) -> None:
        self.server.down = True
        with self.assertRaises(LinkDownError):
            self.uplink.handle(self.resolve())
        self.server.down = False
        self.assertEqual(self.uplink.handle(self.resolve()), "applied")
        self.assertEqual(self.server.receipt_states(), [("rk-1", "applied")])


class ResultStateTest(UplinkCase):
    def setUp(self) -> None:
        super().setUp()
        self.sync()

    def test_every_ledger_reply_maps_to_its_exact_receipt(self) -> None:
        resolved = {"at": "2026-12-09T20:12:05Z", "by": "cli", "option": "B"}
        replies: dict[str, tuple[dict[str, object], str, dict[str, object]]] = {
            "rk-applied": (ledger_reply("applied"), "applied", {}),
            "rk-superseded": (
                ledger_reply("hold_superseded", current_rev=4, current_raw_card_id="card-a42-4"),
                "superseded",
                {"current_rev": 4},
            ),
            "rk-resolved": (ledger_reply("already_resolved", **resolved), "already_resolved", resolved),
            "rk-conflict": (refused_reply("key_conflict"), "rejected", {"reason": "key_conflict"}),
            "rk-epoch": (
                ledger_reply("rejected", reason="epoch_mismatch", current_epoch=4),
                "rejected",
                {"reason": "epoch_mismatch"},
            ),
            "rk-ledger": (refused_reply("ledger_mismatch"), "rejected", {"reason": "ledger_mismatch"}),
            "rk-text": (
                refused_reply("constraint_violation", "UNIQUE constraint failed: asks.id"),
                "rejected",
                {"reason": "rejected"},
            ),
            "rk-loud": (
                {"detail": {"reason": "Not A Token!"}, "result": "rejected"},
                "rejected",
                {"reason": "rejected"},
            ),
            "rk-bare": ({"result": "rejected"}, "rejected", {"reason": "rejected"}),
            "rk-expired": (ledger_reply("expired", expires_at_unix=EPOCH + 30), "expired", {}),
            "rk-voided": (ledger_reply("voided", target_request_key="rk-voided"), "voided", {}),
        }
        for request_key, (reply, state, detail) in replies.items():
            with self.subTest(request_key=request_key):
                self.sockets.answer_raw(reply)
                self.assertEqual(self.uplink.handle(self.resolve(request_key)), state)
                receipt = self.server.receipts[-1]
                self.assertEqual(set(receipt), ANSWER_KEYS)
                self.assertEqual(
                    (receipt["request_key"], receipt["answer_state"], receipt["detail"]), (request_key, state, detail)
                )
        self.assertEqual(len(self.server.receipts), len(replies))

    def test_the_contract_replies_produce_the_contract_receipts(self) -> None:
        signed = contract("card-resolve-1.json")["signed"]
        samples = contract("answer-receipt-1.json")["samples"]
        assert isinstance(signed, dict)
        assert isinstance(samples, dict)
        replies = {
            "applied": {"result": "applied"},
            "superseded": {"current_rev": 4, "result": "hold_superseded"},
            "already_resolved": {
                "at": "2026-12-09T20:12:05Z",
                "by": "cli",
                "option": "B",
                "result": "already_resolved",
            },
            "voided": {"result": "voided"},
        }
        self.assertEqual(sorted(samples), sorted(replies))
        ledger_id = str(signed["header"]["ledger_id"])
        write_fleet(self.fleets_root, "gold", fleet_document(ledger_id, fleet="gold"))
        self.step()
        for state, sample in samples.items():
            with self.subTest(state=state):
                self.now = float(sample["recorded_at_unix"])
                self.sockets.answer_raw(replies[state])
                command = self.signer.command(
                    CARD_RESOLVE, dict(signed["payload"]), sample["request_key"], ledger_id=ledger_id
                )
                self.assertEqual(self.uplink.handle({"command": command, "note": ""}), state)
                self.assertEqual(self.server.receipts[-1], sample)

    def test_a_dead_socket_or_an_unknown_reply_posts_no_receipt(self) -> None:
        self.sockets.down = {"main"}
        self.assertEqual(self.uplink.handle(self.resolve("rk-0")), "socket_down")
        self.sockets.down = set()
        unknown: tuple[dict[str, object], ...] = (
            {"error": "writer_busy", "ok": False},
            {"result": "weird"},
            {"result": 7},
            {"result": ["applied"]},
            {"result": None},
            {},
        )
        for number, reply in enumerate(unknown, 1):
            with self.subTest(reply=reply):
                self.sockets.answer_raw(reply)
                self.assertEqual(self.uplink.handle(self.resolve(f"rk-{number}")), "unrecognized_reply")
        self.assertEqual(self.server.receipts, [])
        self.assertEqual(self.uplink.outcomes, {"socket_down": 1, "unrecognized_reply": len(unknown)})


def never_asked(path: pathlib.Path, _request: Mapping[str, object]) -> dict[str, object]:
    raise AssertionError(f"a proof fetch must never call {path.name}")


class FetchProofTest(UplinkCase):
    PROOF = bytes(range(256)) * 600
    DIGEST = sha256_hex(PROOF)
    KEY = f"tasks/a42/proofs/0001-{DIGEST[:12]}"

    def setUp(self) -> None:
        super().setUp()
        self.manifest = self.root_a / "projection" / "fleet-1.json"
        self.bucket = self.root_a / "bucket"
        self.stored = self.bucket / self.KEY
        self.ledger = FakeLedger(self.root_a)
        self.ledger.ask("a42")
        self.store(self.KEY)
        self.list_proofs(proof_entry(self.PROOF))
        self.sync()
        self.uplink.sockets = never_asked

    def store(self, key: str, kind: str = "proof_put") -> None:
        write_atomic(self.bucket / key, self.PROOF)
        self.ledger.put("a42", key, self.PROOF, kind)

    def list_proofs(self, *proofs: dict[str, object], epoch: int = 3) -> None:
        self.doc_a = fleet_document(LEDGER_A, epoch=epoch, fleet="main", proofs=proofs)
        write_fleet(self.fleets_root, "main", self.doc_a)

    def command(
        self, proof_sha256: object = DIGEST, expires: int | None = EPOCH + 30, ask_id: object = "a42"
    ) -> dict[str, object]:
        payload: dict[str, object] = {"ask_id": ask_id, "proof_sha256": proof_sha256}
        return self.signer.command(FETCH_PROOF, payload, "rk-proof", expires_at_unix=expires)

    def fetch(self, proof_sha256: object = DIGEST, expires: int | None = EPOCH + 30, ask_id: object = "a42") -> str:
        return self.uplink.handle({"command": self.command(proof_sha256, expires, ask_id), "note": ""})

    def uploads(self) -> list[bytes]:
        return [b"".join(chunks) for _, _, chunks in self.server.media]

    def open_descriptors(self) -> int:
        return len(os.listdir("/proc/self/fd"))

    def test_a_listed_proof_streams_from_the_bucket_in_64_kib_chunks_and_the_socket_is_never_asked(self) -> None:
        before = self.open_descriptors()
        self.assertEqual(self.fetch(), "proof_uploaded")
        self.assertEqual(self.open_descriptors(), before)
        [(request_key, size, chunks)] = self.server.media
        self.assertEqual((request_key, size), ("rk-proof", len(self.PROOF)))
        self.assertEqual([len(chunk) for chunk in chunks], [65536, 65536, 22528])
        self.assertEqual(b"".join(chunks), self.PROOF)
        self.assertEqual((self.sockets.calls, self.server.receipts), ([], []))

    def test_the_proof_is_described_by_its_pinned_hash_its_listed_size_and_its_first_bytes(self) -> None:
        self.assertEqual(self.fetch(), "proof_uploaded")
        self.assertEqual(self.server.described, [MediaFacts(self.DIGEST, len(self.PROOF), "application/octet-stream")])
        [(_, _, chunks)] = self.server.media
        self.assertEqual(b"".join(chunks), self.PROOF)

    def test_a_dead_or_stopped_writer_never_keeps_a_listed_proof_from_the_captain(self) -> None:
        self.uplink.sockets = sockline.call
        self.assertEqual(promptly(self.fetch), "proof_uploaded")
        stopped = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(stopped.close)
        stopped.bind(str(self.root_a / "s.sock"))
        stopped.listen(1)
        self.assertEqual(promptly(self.fetch), "proof_uploaded")
        self.assertEqual(self.uploads(), [self.PROOF, self.PROOF])

    def test_a_proof_the_live_manifest_does_not_list_for_this_ask_is_refused_before_the_ledger_is_read(self) -> None:
        self.ledger.path.write_bytes(b"not a ledger")
        listed = proof_entry(self.PROOF)
        elsewhere = fleet_document(LEDGER_A, fleet="main", proofs=[listed])
        unlisted: dict[str, Callable[[], object]] = {
            "lists another proof": lambda: self.list_proofs(proof_entry(b"other")),
            "lists no proof": self.list_proofs,
            "gives a size that is text": lambda: self.list_proofs({**listed, "bytes": str(len(self.PROOF))}),
            "gives a size that is a flag": lambda: self.list_proofs({**listed, "bytes": True}),
            "gives no size": lambda: self.list_proofs({"sha256": self.DIGEST}),
            "is for a later epoch": lambda: self.list_proofs(listed, epoch=4),
            "carries a hold token": lambda: write_fleet(
                self.fleets_root, "main", digested({**elsewhere, "hold_token": HOLD})
            ),
            "does not match its digest": lambda: write_fleet(self.fleets_root, "main", {**elsewhere, "seq": 99}),
            "is not JSON": lambda: write_atomic(self.manifest, b"{not json"),
            "is a list": lambda: write_atomic(self.manifest, b"[]\n"),
            "is missing": self.manifest.unlink,
        }
        for label, arrange in unlisted.items():
            with self.subTest(manifest=label):
                arrange()
                self.assertEqual(self.fetch(), "proof_not_in_manifest")
        self.list_proofs(listed)
        self.assertEqual(self.fetch(ask_id="a43"), "proof_not_in_manifest")
        self.assertEqual(self.fetch(sha256_hex(b"other")), "proof_not_in_manifest")
        self.assertEqual((self.server.media, self.sockets.calls), ([], []))
        self.assertEqual(self.fetch(), "proof_ledger_unreadable")

    def test_the_live_manifest_decides_and_never_the_copy_the_uplink_last_pushed(self) -> None:
        self.list_proofs()
        self.step()
        self.assertEqual(self.fetch(), "proof_not_in_manifest")
        self.list_proofs(proof_entry(self.PROOF))
        self.assertEqual(self.fetch(), "proof_uploaded")
        self.assertEqual(self.uploads(), [self.PROOF])

    def test_every_kind_of_bucket_record_and_the_asks_own_proof_file_name_the_bytes(self) -> None:
        self.stored.unlink()
        for kind in ("artifact_put", "plan_put", "log_put"):
            with self.subTest(kind=kind):
                self.ledger.write("DELETE FROM events")
                self.store(f"tasks/a42/kept/{kind.replace('_', '-')}.bin", kind)
                self.assertEqual(self.fetch(), "proof_uploaded")
        self.ledger.write("DELETE FROM events")
        loose = self.tmp / "loose" / "proof.bin"
        write_atomic(loose, self.PROOF)
        self.ledger.ask("a42", str(loose), self.DIGEST)
        self.assertEqual(self.fetch(), "proof_uploaded")
        self.assertEqual(self.uploads(), [self.PROOF] * 4)

    def test_a_proof_the_ledger_does_not_hold_or_a_ledger_that_cannot_be_read_uploads_nothing(self) -> None:
        good = {"key": self.KEY, "sha256": self.DIGEST, "size_bytes": len(self.PROOF)}
        self.ledger.write("DELETE FROM events")
        self.assertEqual(self.fetch(), "proof_not_in_ledger")
        self.ledger.ask("a42", str(self.stored), sha256_hex(b"other"))
        self.ledger.ask("a43", str(self.stored), self.DIGEST)
        self.ledger.event("a43", "proof_put", good)
        self.ledger.event("a42", "task_checkpoint", good)
        for recorded in (
            "{not json",
            "[]",
            '"text"',
            canonical_json({**good, "key": 7}),
            canonical_json({**good, "sha256": sha256_hex(b"other")}),
            canonical_json({"sha256": self.DIGEST}),
        ):
            self.ledger.event("a42", "proof_put", recorded)
        self.assertEqual(self.fetch(), "proof_not_in_ledger")
        self.assertEqual(self.server.media, [])
        self.ledger.event("a42", "proof_put", good)
        self.assertEqual(self.fetch(), "proof_uploaded")
        self.ledger.path.write_bytes(b"not a ledger")
        self.assertEqual(self.fetch(), "proof_ledger_unreadable")
        for leftover in self.root_a.glob("ledger.db*"):
            leftover.unlink()
        self.assertEqual(self.fetch(), "proof_ledger_unreadable")
        self.assertEqual(self.uploads(), [self.PROOF])

    def test_bytes_that_differ_from_the_listed_proof_are_never_uploaded(self) -> None:
        before = self.open_descriptors()
        write_atomic(self.stored, self.PROOF[:-1] + b"\x00")
        self.assertEqual(self.fetch(), "proof_bytes_mismatch")
        write_atomic(self.stored, self.PROOF + b"\x00")
        self.assertEqual(self.fetch(), "proof_bytes_mismatch")
        self.stored.unlink()
        self.assertEqual(self.fetch(), "proof_bytes_missing")
        self.stored.mkdir()
        self.assertEqual(self.fetch(), "proof_bytes_missing")
        self.assertEqual((self.server.media, self.open_descriptors()), ([], before))
        self.stored.rmdir()
        write_atomic(self.stored, self.PROOF[:-1] + b"\x00")
        self.store("tasks/a42/proofs/0002-true-copy")
        self.assertEqual(self.fetch(), "proof_uploaded")
        self.assertEqual(self.open_descriptors(), before)

    def test_a_symlink_anywhere_on_the_way_to_the_bytes_is_never_followed(self) -> None:
        mirror = self.tmp / "mirror"
        write_atomic(mirror / self.KEY, self.PROOF)
        self.stored.unlink()
        self.stored.symlink_to(mirror / self.KEY)
        self.assertEqual(self.fetch(), "proof_bytes_missing")
        shutil.rmtree(self.bucket / "tasks")
        (self.bucket / "tasks").symlink_to(mirror / "tasks")
        self.assertEqual(self.fetch(), "proof_bytes_missing")
        shutil.rmtree(self.bucket)
        self.bucket.symlink_to(mirror)
        self.assertEqual(self.fetch(), "proof_bytes_missing")
        self.ledger.write("DELETE FROM events")
        link = self.tmp / "link.bin"
        link.symlink_to(mirror / self.KEY)
        for proof_path in (str(link), f"{mirror / self.KEY}\x00"):
            with self.subTest(proof_path=proof_path):
                self.ledger.ask("a42", proof_path, self.DIGEST)
                self.assertEqual(self.fetch(), "proof_bytes_missing")
        self.assertEqual(self.server.media, [])
        self.bucket.unlink()
        mirror.rename(self.bucket)
        self.ledger.put("a42", self.KEY, self.PROOF)
        self.assertEqual(self.fetch(), "proof_uploaded")

    def test_a_bucket_key_that_could_leave_the_bucket_names_no_bytes(self) -> None:
        loose = self.tmp / "loose.bin"
        for outside in (loose, self.root_a / "outside.bin", self.bucket / ".hidden" / "proof.bin"):
            write_atomic(outside, self.PROOF)
        for inside in ("tasks/.proof.bin", "Tasks/proof.bin"):
            write_atomic(self.bucket / inside, self.PROOF)
        keys = (
            "../outside.bin",
            "tasks/../../outside.bin",
            "tasks/a42/proofs/../../../../outside.bin",
            str(loose),
            f"/{self.KEY}",
            f"{self.KEY}/",
            f"{self.KEY}\x00",
            self.KEY.replace("/", "//", 1),
            ".hidden/proof.bin",
            "tasks/.proof.bin",
            "Tasks/proof.bin",
            "tasks/a42/proofs/..",
            "..",
            "",
        )
        for key in keys:
            with self.subTest(key=key):
                self.ledger.write("DELETE FROM events")
                self.ledger.put("a42", key, self.PROOF)
                self.assertEqual(self.fetch(), "proof_not_in_ledger")
        self.assertEqual(self.server.media, [])

    def test_a_fifo_in_place_of_a_proof_never_blocks(self) -> None:
        self.stored.unlink()
        os.mkfifo(self.stored)
        self.assertEqual(promptly(self.fetch), "proof_bytes_missing")
        self.assertEqual(self.server.media, [])

    def test_an_expired_or_malformed_fetch_is_refused_before_anything_is_read(self) -> None:
        self.manifest.unlink()
        self.assertEqual(self.fetch(expires=EPOCH), "expired")
        self.assertEqual(self.fetch(expires=EPOCH - 1), "expired")
        self.assertEqual(self.fetch(expires=None), "expired")
        for digest in ("../hold-tokens.json", self.DIGEST.upper(), self.DIGEST[:-1], "", 7, None):
            with self.subTest(digest=digest):
                self.assertEqual(self.uplink.handle(self.command(digest)), "malformed")
        for ask_id in (7, None, ["a42"]):
            with self.subTest(ask_id=ask_id):
                self.assertEqual(self.uplink.handle(self.command(ask_id=ask_id)), "malformed")
        self.assert_nothing_ran()
        self.list_proofs(proof_entry(self.PROOF))
        self.assertEqual(self.fetch(expires=EPOCH + 1), "proof_uploaded")

    def test_a_failed_upload_leaks_no_descriptor_and_the_next_fetch_still_works(self) -> None:
        before = self.open_descriptors()
        with mock.patch.object(self.server, "post_media", side_effect=ServerRefusedError("HTTP 422")):
            self.assertEqual(self.fetch(), "server_refused")
        self.assertEqual(self.open_descriptors(), before)
        self.server.down = True
        with self.assertRaises(LinkDownError):
            self.fetch()
        self.assertEqual(self.open_descriptors(), before)
        self.server.down = False

        def half_read(_request_key: str, _media: MediaFacts, chunks: Iterable[bytes]) -> None:
            next(iter(chunks))
            raise ServerRefusedError("HTTP 500")

        with mock.patch.object(self.server, "post_media", half_read):
            self.assertEqual(self.fetch(), "server_refused")
        self.assertEqual(self.open_descriptors(), before)
        self.assertEqual((self.server.media, self.server.receipts), ([], []))
        self.assertEqual(self.uplink.outcomes, {"server_refused": 2})
        self.assertEqual(self.fetch(), "proof_uploaded")
        self.assertEqual(self.open_descriptors(), before)


class PlannedProofTest(UplinkCase):
    def setUp(self) -> None:
        super().setUp()
        self.http = LoopbackHttp()
        self.addCleanup(self.http.close)
        self.uplink.server = HttpUplinkServer(self.http.url, Secret(TOKEN))
        self.uplink.sockets = never_asked
        self.ledger = FakeLedger(self.root_a)
        self.ledger.ask("a42")

    def fetch(self, proof: bytes, request_key: str = "rk-proof") -> str:
        digest = sha256_hex(proof)
        key = f"tasks/a42/proofs/0001-{digest[:12]}"
        write_atomic(self.root_a / "bucket" / key, proof)
        self.ledger.put("a42", key, proof)
        write_fleet(self.fleets_root, "main", fleet_document(LEDGER_A, fleet="main", proofs=[proof_entry(proof)]))
        self.sync()
        payload: dict[str, object] = {"ask_id": "a42", "proof_sha256": digest}
        return self.uplink.handle({"command": self.signer.command(FETCH_PROOF, payload, request_key), "note": ""})

    def presign(self, proof: bytes, mime: str, store: str | None = None) -> dict[str, str]:
        digest = sha256_hex(proof)
        headers = {
            "content-length": str(len(proof)),
            "content-type": mime,
            "x-amz-checksum-sha256": base64.b64encode(bytes.fromhex(digest)).decode("ascii"),
        }
        url = f"{store or self.http.url}/store/{digest}?X-Amz-Expires=60"
        plan = {"expiresIn": 60, "headers": headers, "mode": "presigned", "url": url}
        self.http.replies[("POST", "/bot/media/plan")] = (200, canonical_json(plan).encode("utf-8"))
        return headers

    def media_requests(self) -> list[tuple[str, str, dict[str, str], bytes]]:
        return [request for request in self.http.requests if request[1].startswith(("/bot/media", "/store"))]

    def test_a_binary_proof_goes_straight_to_the_store_without_the_machines_token(self) -> None:
        proofs = (("rk-clip", WEBM, "video/webm"), ("rk-dump", bytes(range(256)) * 600, "application/octet-stream"))
        for request_key, proof, mime in proofs:
            with self.subTest(mime=mime):
                digest = sha256_hex(proof)
                planned = self.presign(proof, mime)
                self.http.requests.clear()
                self.assertEqual(self.fetch(proof, request_key), "proof_uploaded")
                asked, put, done = self.media_requests()
                self.assertEqual(asked[:2], ("POST", "/bot/media/plan"))
                self.assertEqual(
                    json.loads(asked[3]),
                    {"mime": mime, "request_key": request_key, "sha256": digest, "size": len(proof)},
                )
                self.assertEqual(asked[2]["Authorization"], f"Bearer {TOKEN}")
                self.assertEqual((put[0], put[1], put[3]), ("PUT", f"/store/{digest}?X-Amz-Expires=60", proof))
                sent = {name.lower(): value for name, value in put[2].items()}
                self.assertEqual({name: sent[name] for name in sent if name not in TRANSPORT_HEADERS}, planned)
                self.assertNotIn("authorization", sent)
                self.assertNotIn(TOKEN, repr(put[1:3]))
                self.assertEqual(done[:2], ("POST", f"/bot/media/{digest}/complete"))
                self.assertEqual(json.loads(done[3]), {"request_key": request_key})
                self.assertEqual(
                    (done[2]["Content-Type"], done[2]["Authorization"]), ("application/json", f"Bearer {TOKEN}")
                )
        self.assertEqual(self.uplink.outcomes, {"proof_uploaded": 2})

    def test_a_page_the_server_must_make_safe_is_posted_to_the_server_itself(self) -> None:
        self.assertEqual(self.fetch(PAGE), "proof_uploaded")
        asked, posted = self.media_requests()
        self.assertEqual(asked[:2], ("POST", "/bot/media/plan"))
        self.assertEqual(
            json.loads(asked[3]),
            {"mime": "text/html", "request_key": "rk-proof", "sha256": sha256_hex(PAGE), "size": len(PAGE)},
        )
        self.assertEqual((posted[0], posted[1], posted[3]), ("POST", "/bot/media?request_key=rk-proof", PAGE))
        self.assertEqual(posted[2]["Authorization"], f"Bearer {TOKEN}")

    def test_a_store_that_refuses_or_drops_the_proof_is_a_refusal_and_nothing_is_reported_stored(self) -> None:
        self.presign(WEBM, "video/webm")
        for status in (403, 400, 500, 302):
            with self.subTest(status=status):
                self.http.replies[("PUT", f"/store/{sha256_hex(WEBM)}")] = (status, b"")
                self.assertEqual(self.fetch(WEBM), "server_refused")
        gone = LoopbackHttp()
        gone.close()
        self.presign(WEBM, "video/webm", gone.url)
        self.assertEqual(self.fetch(WEBM), "server_refused")
        self.assertEqual([path for path in self.http.paths("POST") if path.endswith("/complete")], [])
        self.assertEqual(self.uplink.outcomes, {"server_refused": 5})
        del self.http.replies[("PUT", f"/store/{sha256_hex(WEBM)}")]
        self.presign(WEBM, "video/webm")
        self.assertEqual(self.fetch(WEBM), "proof_uploaded")

    def test_a_plan_that_is_not_a_usable_upload_is_a_refusal_and_no_byte_leaves(self) -> None:
        planned = self.presign(WEBM, "video/webm")
        good = {"expiresIn": 60, "headers": planned, "mode": "presigned", "url": f"{self.http.url}/store/x"}
        plans: dict[str, object] = {
            "no mode": {},
            "an unknown mode": {**good, "mode": "tape"},
            "plain HTTP to another machine": {**good, "url": "http://example.test/store/x"},
            "a header that is not text": {**good, "headers": {**planned, "x-extra": 7}},
            "another size": {**good, "headers": {**planned, "content-length": "1"}},
        }
        for name, plan in plans.items():
            with self.subTest(plan=name):
                self.http.replies[("POST", "/bot/media/plan")] = (200, canonical_json(plan).encode("utf-8"))
                self.assertEqual(self.fetch(WEBM), "server_refused")
        self.assertEqual({request[1] for request in self.media_requests()}, {"/bot/media/plan"})


class FleetIsolationTest(UplinkCase):
    def projection(self, fleet: str = "main") -> pathlib.Path:
        return self.fleets_root / fleet / "projection" / "fleet-1.json"

    def assert_only_the_sibling_synced(self, wording: str) -> None:
        self.assertEqual(self.pushed_ledgers(), [LEDGER_B])
        fleets = self.fleets()
        self.assertIn(wording, str(fleets["main"]["error"]))
        self.assertEqual((fleets["main"]["synced"], fleets["side"]["synced"]), (False, True))

    def test_snapshots_for_every_fleet_post_before_any_fence_settles(self) -> None:
        self.server.fences = {LEDGER_A: [self.fence("rk-a")], LEDGER_B: [self.fence("rk-b", LEDGER_B)]}
        self.sync()
        self.assertEqual(
            [event[0] for event in self.server.events],
            ["snapshot", "snapshot", "socket", "receipt", "socket", "receipt"],
        )

    def test_a_fleet_with_a_dead_socket_never_blocks_its_sibling(self) -> None:
        self.server.fences = {LEDGER_A: [self.fence("rk-a")], LEDGER_B: [self.fence("rk-b", LEDGER_B)]}
        self.sockets.down = {"main"}
        self.sync()
        self.assertEqual(len(self.server.snapshot_events()), 2)
        self.assertEqual(self.sockets.ops(), [("side", FENCE)])
        self.assertEqual(self.server.receipt_states(), [("rk-b", "voided")])
        fleets = self.fleets()
        self.assertEqual((fleets["main"]["synced"], fleets["main"]["pending_fences"]), (False, 1))
        self.assertEqual((fleets["side"]["synced"], fleets["side"]["pending_fences"]), (True, 0))
        self.assertEqual(self.uplink.handle(self.resolve("rk-1", self.doc_b)), "applied")
        self.sockets.down = set()
        self.step(1)
        self.assertEqual(len(self.server.snapshot_events()), 2)
        self.assertEqual(self.server.receipt_states(), [("rk-b", "voided"), ("rk-1", "applied"), ("rk-a", "voided")])
        self.assertTrue(all(item["synced"] for item in self.fleets().values()))

    def test_a_dead_socket_is_retried_with_a_growing_wait_of_its_own(self) -> None:
        self.server.fences = {LEDGER_A: [self.fence("rk-a")]}
        self.sockets.faults = {"main": ConnectionRefusedError("the fleet writer is down")}
        attempts: list[float] = []
        real = self.uplink.ask

        def counted(fleet: uplink.Fleet, request: Mapping[str, object]) -> dict[str, object]:
            attempts.append(self.now - EPOCH)
            return real(fleet, request)

        with mock.patch.object(self.uplink, "ask", counted):
            self.sync()
            for _ in range(200):
                self.step(1)
        self.assertEqual(attempts, [0, 1, 3, 7, 15, 31, 63, 123, 183])
        self.assertEqual(self.pushed_ledgers(), [LEDGER_A, LEDGER_B])

    def test_a_corrupt_projection_never_blocks_its_sibling(self) -> None:
        write_fleet(self.fleets_root, "main", {**self.doc_a, "seq": 11})
        self.sync()
        self.assert_only_the_sibling_synced("digest")

    def test_a_projection_that_hides_a_number_no_json_has_never_blocks_its_sibling(self) -> None:
        plain = canonical_json({name: item for name, item in self.doc_a.items() if name != "digest"})
        for label, body in (
            ("NaN with a null digest", plain[:-1] + ',"digest":null,"load":NaN}'),
            ("NaN with the old digest", plain[:-1] + f',"digest":"{self.doc_a["digest"]}","load":NaN}}'),
            ("Infinity", plain[:-1] + f',"digest":"{self.doc_a["digest"]}","load":-Infinity}}'),
        ):
            with self.subTest(projection=label):
                self.server.events.clear()
                write_atomic(self.projection(), body.encode("utf-8"))
                self.sync()
                self.assert_only_the_sibling_synced("not JSON")

    def test_a_projection_without_a_text_digest_never_blocks_its_sibling(self) -> None:
        plain = {name: item for name, item in self.doc_a.items() if name != "digest"}
        for label, document in (
            ("null", {**plain, "digest": None}),
            ("absent", plain),
            ("a number", {**plain, "digest": 7}),
            ("a list", {**plain, "digest": [self.doc_a["digest"]]}),
        ):
            with self.subTest(digest=label):
                self.server.events.clear()
                write_fleet(self.fleets_root, "main", document)
                self.sync()
                self.assert_only_the_sibling_synced("digest")

    def test_a_projection_that_is_not_a_usable_snapshot_never_blocks_its_sibling(self) -> None:
        plain = {name: item for name, item in self.doc_a.items() if name != "digest"}
        cases: tuple[tuple[str, bytes, str], ...] = (
            ("truncated", canonical_json(self.doc_a).encode("utf-8")[:-40], "not JSON"),
            ("empty", b"", "not JSON"),
            ("not utf-8", b"\xff\xfe{}", "not JSON"),
            ("a list", b"[]", "fleet/1"),
            ("another format", canonical_json(digested({**plain, "format": "fleet/2"})).encode("utf-8"), "update"),
            ("no ledger id", canonical_json(digested({**plain, "ledger_id": ""})).encode("utf-8"), "ledger_id"),
            ("a ledger id that is a number", canonical_json(digested({**plain, "ledger_id": 7})).encode("utf-8"), ""),
            ("a decimal seq", canonical_json(digested({**plain, "seq": 10.5})).encode("utf-8"), "seq"),
            ("a flag epoch", canonical_json(digested({**plain, "epoch": True})).encode("utf-8"), "epoch"),
        )
        for label, body, wording in cases:
            with self.subTest(projection=label):
                self.server.events.clear()
                write_atomic(self.projection(), body)
                self.sync()
                self.assert_only_the_sibling_synced(wording)
                self.assertNotEqual(self.fleets()["main"]["error"], "")

    def test_a_deeply_nested_projection_never_blocks_its_sibling(self) -> None:
        for depth in (5000, 200_000):
            with self.subTest(depth=depth):
                self.server.events.clear()
                deep = "[" * depth + '"bottom"' + "]" * depth
                marked = canonical_json({**self.doc_a, "closed_recent": "@deep@", "digest": None})
                unsigned = marked.replace('"@deep@"', deep)
                digest = sha256_hex(unsigned.replace(',"digest":null', "").encode("utf-8"))
                body = unsigned.replace('"digest":null', f'"digest":"{digest}"')
                write_atomic(self.projection(), body.encode("utf-8"))
                self.sync()
                self.assert_only_the_sibling_synced("nested")

    def test_a_fifo_in_place_of_a_projection_never_blocks_any_fleet(self) -> None:
        self.projection().unlink()
        os.mkfifo(self.projection())
        promptly(self.sync)
        self.assert_only_the_sibling_synced("cannot be read")

    def test_an_unexpected_fault_in_one_projection_never_blocks_its_sibling(self) -> None:
        real = uplink.load_snapshot

        def faulty(path: pathlib.Path, *rest: object) -> object:
            if path.parent.parent.name == "main":
                raise RuntimeError("unexpected")
            return real(path, *rest)

        with mock.patch.object(uplink, "load_snapshot", faulty):
            self.sync()
        self.assert_only_the_sibling_synced("RuntimeError")

    def test_an_unexpected_fault_while_posting_one_snapshot_never_blocks_its_sibling(self) -> None:
        real = self.server.post_snapshot
        for fault in (
            KeyError("x"),
            RuntimeError("x"),
            TypeError("x"),
            ValueError("x"),
            OSError("x"),
            ZeroDivisionError(),
        ):
            with self.subTest(fault=type(fault).__name__):
                self.server.events.clear()

                def faulty(nonce: str, snapshot: Mapping[str, object], fault: Exception = fault) -> dict[str, object]:
                    if snapshot["ledger_id"] == LEDGER_A:
                        raise fault
                    return real(nonce, snapshot)

                with mock.patch.object(self.server, "post_snapshot", faulty):
                    self.sync()
                self.assert_only_the_sibling_synced(type(fault).__name__)
                self.step(1)
                self.assertEqual(self.pushed_ledgers(), [LEDGER_B, LEDGER_A])
                self.assertEqual((self.fleets()["main"]["synced"], self.fleets()["main"]["error"]), (True, ""))

    def test_an_unexpected_fault_in_one_fleets_socket_never_blocks_its_sibling(self) -> None:
        self.server.fences = {LEDGER_A: [self.fence("rk-a")], LEDGER_B: [self.fence("rk-b", LEDGER_B)]}
        self.sockets.faults = {"main": RuntimeError("unexpected")}
        self.sync()
        self.assertEqual(self.server.receipt_states(), [("rk-b", "voided")])
        fleets = self.fleets()
        self.assertIn("RuntimeError", str(fleets["main"]["error"]))
        self.assertEqual((fleets["main"]["synced"], fleets["side"]["synced"]), (False, True))
        self.assertEqual(self.uplink.handle(self.resolve("rk-1")), "fleet_fault")
        self.assertEqual(self.uplink.handle(self.resolve("rk-2", self.doc_b)), "applied")
        self.sockets.faults = {}
        self.step(1)
        self.assertEqual(self.server.receipt_states(), [("rk-b", "voided"), ("rk-2", "applied"), ("rk-a", "voided")])
        self.assertEqual((self.fleets()["main"]["synced"], self.fleets()["main"]["error"]), (True, ""))

    def test_a_refused_snapshot_never_blocks_its_sibling_and_is_not_hammered(self) -> None:
        self.server.refused_ledgers = {LEDGER_A}
        self.sync()
        tried: list[int] = []
        for second in range(1, 201):
            self.step(1)
            if self.pushed_ledgers().count(LEDGER_A) > len(tried) + 1:
                tried.append(second)
            if second == 10:
                write_fleet(self.fleets_root, "side", fleet_document(LEDGER_B, fleet="side", seq=11))
            if second == 11:
                self.assertEqual(self.server.snapshot_events()[-1], ("snapshot", "nonce-0001", LEDGER_B, 3, 11))
        self.assertEqual(tried, [1, 3, 7, 15, 31, 63, 123, 183])
        fleets = self.fleets()
        self.assertEqual(fleets["main"]["error"], "the snapshot was refused: HTTP 503")
        self.assertEqual((fleets["main"]["synced"], fleets["side"]["synced"]), (False, True))

    def test_a_fleet_that_recovers_starts_its_next_wait_from_the_beginning(self) -> None:
        self.server.refused_ledgers = {LEDGER_A}
        self.sync()
        for _ in range(20):
            self.step(1)
        self.server.refused_ledgers = set()
        self.step(60)
        self.assertTrue(self.fleets()["main"]["synced"])
        self.server.refused_ledgers = {LEDGER_A}
        write_fleet(self.fleets_root, "main", fleet_document(LEDGER_A, seq=11))
        self.step()
        before = self.pushed_ledgers().count(LEDGER_A)
        self.step(0.5)
        self.assertEqual(self.pushed_ledgers().count(LEDGER_A), before)
        self.step(0.5)
        self.assertEqual(self.pushed_ledgers().count(LEDGER_A), before + 1)

    def test_a_deleted_projection_is_never_posted_again_under_a_new_nonce(self) -> None:
        self.sync()
        self.projection().unlink()
        self.sync()
        self.assertEqual(
            [event[1:3] for event in self.server.snapshot_events()],
            [("nonce-0001", LEDGER_A), ("nonce-0001", LEDGER_B), ("nonce-0002", LEDGER_B)],
        )
        self.assertEqual(self.uplink.handle(self.resolve()), "unknown_ledger")
        self.assertIn("missing", str(self.fleets()["main"]["error"]))

    def test_only_registered_fleets_are_watched_when_a_registry_is_given(self) -> None:
        only = Uplink(
            UplinkConfig(MACHINE, self.fleets_root, fleets=("side",)), self.server, KeyRing(self.keys_dir), self.sockets
        )
        only.rotate()
        only.scan()
        only.push()
        self.assertEqual(self.pushed_ledgers(), [LEDGER_B])

    def test_a_folder_that_is_not_named_like_a_fleet_is_never_read(self) -> None:
        for name in ("Main", ".hidden", "9lives", "name with space", "x" * 25):
            write_fleet(self.fleets_root, name, fleet_document(f"ledger-{len(name)}", fleet="main"))
        self.sync()
        self.assertEqual(self.pushed_ledgers(), [LEDGER_A, LEDGER_B])

    def test_a_missing_fleets_folder_is_an_empty_machine_not_a_crash(self) -> None:
        shutil.rmtree(self.fleets_root)
        self.sync()
        self.assertEqual((self.server.snapshots, self.uplink.status()["fleets"]), ([], []))


class FleetSocketTest(UplinkCase):
    def setUp(self) -> None:
        super().setUp()
        self.uplink.sockets = lambda path, request: sockline.call(path, request, timeout=0.4)
        self.side = self.serve("side", writer)

    def serve(
        self, fleet: str, answer: Callable[[dict[str, object]], Mapping[str, object] | bytes], drip: float = 0.0
    ) -> LineSocketServer:
        server = LineSocketServer(self.fleets_root / fleet / "s.sock", answer, drip)
        self.addCleanup(server.close)
        return server

    def test_a_signed_answer_and_a_fence_cross_a_real_fleet_socket(self) -> None:
        main = self.serve("main", writer)
        self.server.fences = {LEDGER_A: [self.fence("rk-0")]}
        self.sync()
        command = self.resolve("rk-1", note="Go")
        self.assertEqual(self.uplink.handle({"command": command, "note": "Go"}), "applied")
        self.assertEqual(self.server.receipt_states(), [("rk-0", "voided"), ("rk-1", "applied")])
        self.assertEqual([request["op"] for request in main.requests], [FENCE, CARD_RESOLVE])
        self.assertEqual((main.requests[1]["command"], main.requests[1]["note"]), (command, "Go"))

    def test_a_reply_that_is_not_one_plain_json_object_fails_only_its_own_fleet(self) -> None:
        deep = b'{"detail":' + b"[" * 100_000 + b"]" * 100_000 + b',"result":"applied"}\n'
        hostile = {
            "NaN": b'{"current_rev":NaN,"result":"hold_superseded"}\n',
            "Infinity": b'{"current_rev":Infinity,"result":"hold_superseded"}\n',
            "deeply nested": deep,
            "a list": b'["applied"]\n',
            "not JSON": b"{oops\n",
            "not utf-8": b'{"result":"\xff"}\n',
            "cut short": b'{"result":"applied"',
            "nothing": b"",
            "too long": b'{"pad":"' + b"x" * (sockline.MAX_LINE_BYTES + 16) + b'","result":"applied"}\n',
        }
        self.sync()
        for number, (label, raw) in enumerate(hostile.items()):
            with self.subTest(reply=label):
                main = self.serve("main", lambda _request, raw=raw: raw)
                self.assertEqual(self.uplink.handle(self.resolve(f"rk-a{number}")), "socket_down")
                self.assertEqual(self.uplink.handle(self.resolve(f"rk-b{number}", self.doc_b)), "applied")
                main.close()
        self.assertEqual(self.server.receipt_states(), [(f"rk-b{number}", "applied") for number in range(len(hostile))])

    def test_a_hostile_reply_to_a_fence_never_stops_the_running_uplink(self) -> None:
        self.serve("main", lambda _request: b'{"current_rev":NaN,"result":"voided"}\n')
        self.server.fences = {LEDGER_A: [self.fence("rk-a")], LEDGER_B: [self.fence("rk-b", LEDGER_B)]}
        self.run_until(self.server.receipt_seen.is_set)
        self.assertEqual(self.server.receipt_states(), [("rk-b", "voided")])
        self.assertEqual(self.fleets()["main"]["pending_fences"], 1)

    def test_a_dead_socket_fails_only_its_own_fleet(self) -> None:
        path = self.root_a / "s.sock"
        self.sync()

        def stale() -> None:
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(path))
            listener.close()

        for number, (label, prepare) in enumerate(
            (
                ("absent", lambda: None),
                ("nobody listening", stale),
                ("a plain file", lambda: path.write_bytes(b"")),
                ("a folder", path.mkdir),
                ("a dangling link", lambda: path.symlink_to(self.tmp / "nowhere")),
            )
        ):
            with self.subTest(socket=label):
                prepare()
                self.assertEqual(self.uplink.handle(self.resolve(f"rk-a{number}")), "socket_down")
                self.assertEqual(self.uplink.handle(self.resolve(f"rk-b{number}", self.doc_b)), "applied")
                if path.is_dir() and not path.is_symlink():
                    path.rmdir()
                else:
                    path.unlink(missing_ok=True)
        self.assertEqual(len(self.server.receipts), 5)

    def test_a_socket_that_answers_byte_by_byte_is_cut_off_and_holds_up_nobody(self) -> None:
        self.serve("main", writer, drip=0.05)
        self.server.fences = {LEDGER_A: [self.fence("rk-a")], LEDGER_B: [self.fence("rk-b", LEDGER_B)]}
        started = time.monotonic()
        self.sync()
        self.assertEqual(self.uplink.handle(self.resolve("rk-1")), "socket_down")
        self.assertEqual(self.uplink.handle(self.resolve("rk-2", self.doc_b)), "applied")
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual(self.server.receipt_states(), [("rk-b", "voided"), ("rk-2", "applied")])
        fleets = self.fleets()
        self.assertEqual((fleets["main"]["pending_fences"], fleets["side"]["synced"]), (1, True))

    def test_a_socket_that_accepts_and_never_answers_is_cut_off(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)

        def silent(_request: dict[str, object]) -> bytes:
            release.wait(5)
            return b""

        self.serve("main", silent)
        self.sync()
        started = time.monotonic()
        self.assertEqual(self.uplink.handle(self.resolve("rk-1")), "socket_down")
        self.assertLess(time.monotonic() - started, 2.0)
        release.set()
        self.assertEqual(self.uplink.handle(self.resolve("rk-2", self.doc_b)), "applied")


class LaneTest(UplinkCase):
    def setUp(self) -> None:
        super().setUp()
        self.release = threading.Event()
        self.addCleanup(self.release.set)

    def stop_the_main_fleet(self) -> None:
        def stopped(_request: dict[str, object]) -> bytes:
            self.release.wait(60)
            return b""

        self.uplink.sockets = sockline.call
        for root, answer in ((self.root_a, stopped), (self.root_b, writer)):
            self.addCleanup(LineSocketServer(root / "s.sock", answer).close)

    def healthy_receipt_after(self, stuck: int) -> float:
        frames = [{"command": self.resolve(f"rk-stuck-{number}"), "note": ""} for number in range(stuck)]
        frames.append({"command": self.resolve("rk-healthy", self.doc_b), "note": ""})
        stop = threading.Event()
        worker = threading.Thread(target=self.uplink.run, args=(stop,), daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 10.0
            while len(self.server.snapshot_events()) < 2 and time.monotonic() < deadline:
                time.sleep(0.005)
            started = time.monotonic()
            for frame in frames:
                self.server.streams[0].items.put(frame)
            self.assertTrue(self.server.receipt_seen.wait(10.0))
            elapsed = time.monotonic() - started
            self.assertEqual(self.server.receipt_states(), [("rk-healthy", "applied")])
            self.assertNotIn("socket_down", self.uplink.status()["outcomes"])
        finally:
            self.release.set()
            stop.set()
            worker.join(10.0)
        self.assertFalse(worker.is_alive())
        return elapsed

    def test_one_answer_for_a_stopped_fleet_never_delays_its_healthy_sibling(self) -> None:
        self.stop_the_main_fleet()
        self.assertLess(self.healthy_receipt_after(stuck=1), 1.0)

    def test_seven_answers_for_a_stopped_fleet_never_delay_its_healthy_sibling(self) -> None:
        self.stop_the_main_fleet()
        self.assertLess(self.healthy_receipt_after(stuck=7), 1.5)

    def test_a_fence_waiting_on_a_stopped_fleet_never_delays_its_healthy_sibling(self) -> None:
        self.stop_the_main_fleet()
        self.server.fences = {LEDGER_A: [self.fence("rk-old")]}
        self.assertLess(self.healthy_receipt_after(stuck=0), 1.0)
        self.assertEqual(self.fleets()["main"]["pending_fences"], 1)

    def test_answers_for_one_ledger_run_in_the_order_they_arrived(self) -> None:
        fed: list[bool] = []

        def feed() -> bool:
            if self.server.streams and len(self.server.snapshot_events()) >= 2 and not fed:
                fed.append(True)
                for number in range(6):
                    for label, document in (("a", self.doc_a), ("b", self.doc_b)):
                        command = self.resolve(f"rk-{label}{number}", document)
                        self.server.streams[0].items.put({"command": command, "note": ""})
            return len(self.server.receipts) >= 12

        self.run_until(feed)
        for label, fleet in (("a", "main"), ("b", "side")):
            keys = [f"rk-{label}{number}" for number in range(6)]
            self.assertEqual([key for key, _ in self.server.receipt_states() if key in keys], keys)
            self.assertEqual([call["request_key"] for name, call in self.sockets.calls if name == fleet], keys)

    def test_a_link_lost_while_a_lane_reports_restarts_the_session(self) -> None:
        lost: list[object] = []
        fed: list[bool] = []
        report = self.server.post_answer_receipt

        def lose_once(receipt: Mapping[str, object]) -> None:
            if not lost:
                lost.append(receipt["request_key"])
                raise LinkDownError("the server is not reachable")
            report(receipt)

        def feed() -> bool:
            if self.server.streams and len(self.server.snapshot_events()) >= 2 and not fed:
                fed.append(True)
                self.server.streams[0].items.put({"command": self.resolve("rk-1"), "note": ""})
            return len(self.server.nonces()) >= 2

        with (
            mock.patch.object(self.server, "post_answer_receipt", lose_once),
            mock.patch.object(uplink, "BACKOFF_MIN_SECONDS", 0.01),
        ):
            self.uplink.backoff = 0.01
            self.run_until(feed)
        self.assertEqual((lost, self.server.receipts), (["rk-1"], []))


class ConfidentialityTest(UplinkCase):
    def test_hold_tokens_never_leave_and_the_ledger_is_only_ever_read(self) -> None:
        proof = b"proof bytes"
        document = fleet_document(LEDGER_A, fleet="main", proofs=[proof_entry(proof)])
        write_fleet(self.fleets_root, "main", document)
        write_hold_token(self.root_a, document, HOLD)
        ledger = FakeLedger(self.root_a)
        ledger.ask("a42")
        ledger.hold("a42", HOLD)
        ledger.put("a42", "tasks/a42/proofs/0001-proof", proof)
        write_atomic(self.root_a / "bucket" / "tasks" / "a42" / "proofs" / "0001-proof", proof)
        kept = ledger.path.read_bytes()
        self.server.fences = {LEDGER_A: [self.fence("rk-0")]}
        self.sync()
        self.uplink.handle(self.resolve("rk-1", document))
        self.uplink.handle(self.signer.command(RANK_EDIT, {"ask_id": "a42", "captain_rank": 1}, "rk-2"))
        fetch = {"ask_id": "a42", "proof_sha256": sha256_hex(proof)}
        self.assertEqual(self.uplink.handle(self.signer.command(FETCH_PROOF, fetch, "rk-3")), "proof_uploaded")
        self.uplink.publish_status()
        self.assertEqual(ledger.path.read_bytes(), kept)
        self.assertEqual(self.sockets.ops(), [("main", FENCE), ("main", CARD_RESOLVE), ("main", RANK_EDIT)])
        self.assertEqual(self.sockets.calls[1][1]["local_hold_token"], HOLD)
        self.assertEqual([b"".join(chunks) for _, _, chunks in self.server.media], [proof])
        everything = (
            self.uploaded() + canonical_json(self.server.media[0][:2]) + (self.state_dir / "status.json").read_text()
        )
        self.assertNotIn(HOLD, everything)
        self.assertNotIn("hold_token", everything)

    def test_a_snapshot_that_carries_a_hold_token_is_never_uploaded(self) -> None:
        write_fleet(self.fleets_root, "main", digested({**self.doc_a, "hold_tokens": [{"hold_token": HOLD}]}))
        self.sync()
        self.assertEqual(self.pushed_ledgers(), [LEDGER_B])
        self.assertNotIn(HOLD, self.uploaded())
        self.assertIn("hold token", str(self.fleets()["main"]["error"]))

    def test_a_hold_token_under_any_spelling_of_its_name_is_never_uploaded(self) -> None:
        names = (
            "holdToken",
            "hold-token",
            "holdtoken",
            "HOLD_TOKEN",
            "HOLDTOKEN",
            "localHoldToken",
            "Hold Token",
            "hold.token",
            "hold__token",
            "hold_tokens",
        )
        for name in names:
            for label, extra in (("top", {name: "a value"}), ("nested", {"more": [{"deep": {name: "a value"}}]})):
                with self.subTest(name=name, where=label):
                    self.server.events.clear()
                    write_fleet(self.fleets_root, "main", digested({**self.doc_a, **extra}))
                    self.sync()
                    self.assertEqual(self.pushed_ledgers(), [LEDGER_B])

    def test_a_name_that_only_resembles_a_hold_token_is_still_uploaded(self) -> None:
        write_fleet(self.fleets_root, "main", digested({**self.doc_a, "thresholdTokens": 3, "holder": "token ring"}))
        self.sync()
        self.assertEqual(self.pushed_ledgers(), [LEDGER_A, LEDGER_B])

    def test_words_that_only_mention_a_hold_token_are_still_uploaded(self) -> None:
        write_hold_token(self.root_a, self.doc_a, HOLD)
        words = {"summary": "Rotate the hold_token before the hold token audit", "steps": ["read local_hold_token"]}
        write_fleet(self.fleets_root, "main", digested({**self.doc_a, **words}))
        self.sync()
        self.assertEqual(self.pushed_ledgers(), [LEDGER_A, LEDGER_B])

    def test_a_snapshot_that_carries_a_live_hold_token_value_is_never_uploaded(self) -> None:
        write_hold_token(self.root_a, self.doc_a, HOLD)
        for extra in ({"note": f"resume with {HOLD}"}, {HOLD: "as a name"}, {"more": [{"deep": [HOLD]}]}):
            with self.subTest(extra=extra):
                self.server.events.clear()
                write_fleet(self.fleets_root, "main", digested({**self.doc_a, **extra}))
                self.sync()
                self.assertEqual(self.pushed_ledgers(), [LEDGER_B])
                self.assertNotIn(HOLD, self.uploaded())

    def test_a_fifo_in_place_of_the_hold_tokens_never_blocks(self) -> None:
        os.mkfifo(self.root_a / "projection" / "hold-tokens.json")
        promptly(self.sync)
        self.assertEqual(promptly(lambda: self.uplink.handle(self.resolve())), "applied")
        self.assertEqual([request["local_hold_token"] for _, request in self.sockets.calls], [None])


class StatusTest(UplinkCase):
    def published(self) -> dict[str, object]:
        document = json.loads((self.state_dir / "status.json").read_text(encoding="utf-8"))
        assert isinstance(document, dict)
        return document

    def row(self, fleet: str, document: Mapping[str, object], **changes: object) -> dict[str, object]:
        return {
            "digest": document["digest"],
            "epoch": document["epoch"],
            "error": "",
            "fleet": fleet,
            "ledger_id": document["ledger_id"],
            "pending_fences": 0,
            "seq": document["seq"],
            "synced": True,
            **changes,
        }

    def test_the_daemon_publishes_a_private_status_file_that_status_reads(self) -> None:
        self.sync()
        self.uplink.handle(self.resolve())
        self.uplink.handle({"command": "junk"})
        self.uplink.publish_status()
        path = self.state_dir / "status.json"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.state_dir.stat().st_mode), 0o700)
        self.assertEqual(os.listdir(self.state_dir), ["status.json"])
        self.assertEqual(
            read_status(self.state_dir, EPOCH + 1),
            {
                "fleets": [self.row("main", self.doc_a), self.row("side", self.doc_b)],
                "format": "uplink-status/1",
                "link": "down",
                "link_error": "",
                "machine_uid": MACHINE,
                "outcomes": {"applied": 1, "malformed": 1},
                "pid": os.getpid(),
                "running": True,
                "updated_at_unix": EPOCH,
            },
        )

    def test_every_fleets_trouble_is_named_beside_its_healthy_sibling(self) -> None:
        other = fleet_document("00000000-0000-4000-8000-00000000000c", fleet="third")
        write_fleet(self.fleets_root, "third", other)
        write_fleet(self.fleets_root, "broken", {**fleet_document("ledger-broken"), "seq": 99})
        self.server.refused_ledgers = {LEDGER_A}
        self.server.fences = {LEDGER_B: [self.fence("rk-b", LEDGER_B)]}
        self.sockets.down = {"side"}
        self.sync()
        self.uplink.publish_status()
        self.assertEqual(
            self.published()["fleets"],
            [
                {
                    "digest": None,
                    "epoch": None,
                    "error": "fleet-1.json does not match its digest",
                    "fleet": "broken",
                    "ledger_id": None,
                    "pending_fences": 0,
                    "seq": None,
                    "synced": False,
                },
                self.row("main", self.doc_a, error="the snapshot was refused: HTTP 503", synced=False),
                self.row("side", self.doc_b, pending_fences=1, synced=False),
                self.row("third", other),
            ],
        )

    def test_the_running_uplink_reports_its_link_and_then_its_stop(self) -> None:
        seen: list[object] = []

        def connected() -> bool:
            status = read_status(self.state_dir, EPOCH)
            fleets = status.get("fleets")
            synced = isinstance(fleets, list) and len(fleets) == 2 and all(item["synced"] for item in fleets)
            if synced and status["link"] == "connected":
                seen.append(status["running"])
            return bool(seen)

        self.run_until(connected)
        self.assertEqual(seen[0], True)
        stopped = read_status(self.state_dir, EPOCH)
        self.assertEqual((stopped["link"], stopped["link_error"]), ("down", ""))

    def test_an_unreachable_server_is_named_in_the_status(self) -> None:
        self.server.down = True

        def named() -> bool:
            return "not reachable" in str(read_status(self.state_dir, EPOCH).get("link_error"))

        with mock.patch.object(uplink, "BACKOFF_MIN_SECONDS", 0.01):
            self.uplink.backoff = 0.01
            self.run_until(named)
        self.assertEqual(read_status(self.state_dir, EPOCH)["link"], "down")

    def test_a_long_link_outage_keeps_the_status_fresh(self) -> None:
        self.server.down = True
        self.uplink.backoff = 30.0

        def fresh_long_after_the_link_went_down() -> bool:
            self.now += 1
            status = read_status(self.state_dir, int(self.now))
            return self.now > EPOCH + 60 and status["running"] is True and status.get("link") == "down"

        with mock.patch.object(uplink, "STATUS_EVERY_SECONDS", 0.01):
            self.run_until(fresh_long_after_the_link_went_down)
        self.assertEqual(self.server.events, [])

    def test_an_idle_uplink_keeps_its_status_fresh(self) -> None:
        self.sync()
        self.uplink.publish_status()
        first = (self.state_dir / "status.json").stat().st_ino
        self.now += 1
        self.uplink.publish_status()
        self.assertEqual((self.state_dir / "status.json").stat().st_ino, first)
        self.now += 20
        self.assertFalse(read_status(self.state_dir, int(self.now))["running"])
        self.uplink.publish_status()
        self.assertEqual(self.published()["updated_at_unix"], EPOCH + 21)
        self.assertTrue(read_status(self.state_dir, int(self.now))["running"])

    def test_a_change_is_published_at_once(self) -> None:
        self.sync()
        self.uplink.publish_status()
        self.uplink.handle(self.resolve())
        self.uplink.publish_status()
        self.assertEqual(self.published()["outcomes"], {"applied": 1})

    def test_a_stale_missing_or_foreign_status_is_not_running(self) -> None:
        absent = {"format": "uplink-status/1", "running": False}
        self.assertEqual(read_status(self.state_dir, EPOCH), absent)
        self.sync()
        self.uplink.publish_status()
        self.assertTrue(read_status(self.state_dir, EPOCH + 15)["running"])
        self.assertFalse(read_status(self.state_dir, EPOCH + 16)["running"])
        status = self.published()
        finished = subprocess.Popen([sys.executable, "-B", "-c", "pass"])
        finished.wait()
        for label, pid in (
            ("a finished process", finished.pid),
            ("text", str(os.getpid())),
            ("a flag", True),
            ("zero", 0),
        ):
            with self.subTest(pid=label):
                write_atomic(self.state_dir / "status.json", canonical_json({**status, "pid": pid}).encode("utf-8"))
                self.assertFalse(read_status(self.state_dir, EPOCH)["running"])
        for label, body in (
            ("a list", b"[]\n"),
            ("not JSON", b"{oops"),
            ("another format", canonical_json({**status, "format": "uplink-status/2"}).encode("utf-8")),
            ("no stamp", canonical_json({**status, "updated_at_unix": None}).encode("utf-8")),
        ):
            with self.subTest(status=label):
                write_atomic(self.state_dir / "status.json", body)
                self.assertFalse(read_status(self.state_dir, EPOCH)["running"])
        write_atomic(self.state_dir / "status.json", b"[]\n")
        self.assertEqual(read_status(self.state_dir, EPOCH), absent)

    def test_an_uplink_without_a_state_folder_writes_no_status(self) -> None:
        quiet = Uplink(UplinkConfig(MACHINE, self.fleets_root), self.server, KeyRing(self.keys_dir), self.sockets)
        quiet.rotate()
        quiet.scan()
        quiet.push()
        quiet.publish_status()
        self.assertFalse(self.state_dir.exists())
        self.assertEqual(sorted(self.pushed_ledgers()), [LEDGER_A, LEDGER_B])


class SseStreamTest(UplinkCase):
    def stream(self, payload: bytes) -> tuple[SseStream, io.BytesIO]:
        link, peer = socket.socketpair()
        self.addCleanup(peer.close)
        answer = io.BytesIO(payload)
        return SseStream(link, answer), answer

    def test_the_servers_command_and_fence_frames_are_read_and_run(self) -> None:
        command, fence = self.resolve("rk-1", note="Go"), self.fence("rk-0")
        payload = (
            b": keepalive\n\n"
            + sse_frame(1, "fence", fence)
            + b": keepalive\r\n\r\n"
            + sse_frame(2, "command", {"command": command, "note": "Go"})
        )
        stream, answer = self.stream(payload)
        frames = list(stream)
        self.assertEqual(frames, [fence, {"command": command, "note": "Go"}])
        self.assertTrue(answer.closed)
        self.sync()
        self.assertEqual([self.uplink.handle(frame) for frame in frames], ["voided", "applied"])
        self.assertEqual(self.sockets.calls[1][1]["note"], "Go")

    def test_a_frame_that_is_not_plain_json_is_skipped_without_losing_the_next(self) -> None:
        payload = (
            b"event: command\ndata: not json\n\n"
            b'event: command\ndata: {"n":NaN}\n\n'
            b"event: command\ndata: " + b"[" * 100_000 + b"]" * 100_000 + b"\n\n"
            b'event: command\ndata: {"n":\ndata: 2}\n\n'
            b'data:{"n":3}\r\n\r\n'
            b'data: {"n":4}\n'
        )
        stream, _ = self.stream(payload)
        self.assertEqual(list(stream), [{"n": 2}, {"n": 3}])

    def test_an_event_that_never_ends_closes_the_stream_instead_of_filling_memory(self) -> None:
        flood = b"data: 0123456789\n" * 64
        with mock.patch.object(uplink, "MAX_EVENT_BYTES", 256):
            stream, answer = self.stream(b'data: {"n":1}\n\n' + flood + b'\ndata: {"n":2}\n\n')
            self.assertEqual(list(stream), [{"n": 1}])
        self.assertTrue(answer.closed)

    def test_a_line_longer_than_the_limit_closes_the_stream(self) -> None:
        with mock.patch.object(uplink, "MAX_EVENT_LINE", 32):
            stream, answer = self.stream(b": " + b"x" * 30 + b'data: {"n":9}\n\n')
            self.assertEqual(list(stream), [])
        self.assertTrue(answer.closed)


class HttpCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="qd2-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.http = LoopbackHttp()
        self.addCleanup(self.http.close)
        self.client = HttpUplinkServer(self.http.url, Secret(TOKEN))
        self.fleets_root = self.tmp / "sfleet" / "fleets"
        self.keys_dir = self.tmp / "keys"
        self.signer = Signer()
        self.signer.pin(self.keys_dir)


class HttpWireTest(HttpCase):
    def test_the_stream_parses_events_skips_keepalives_and_closes_on_demand(self) -> None:
        self.http.frames = [sse_frame(1, "command", {"n": 1}), b"data: not json\n\n", sse_frame(3, "fence", {"n": 2})]
        stream = self.client.open_commands()
        seen = []
        started = time.monotonic()
        for event in stream:
            seen.append(event)
            if len(seen) == 2:
                stream.close()
        self.assertEqual(seen, [{"n": 1}, {"n": 2}])
        self.assertLess(time.monotonic() - started, 5.0)
        method, path, headers, _ = self.http.wait_for("GET", "/bot/fleet/commands")
        self.assertEqual((method, path), ("GET", "/bot/fleet/commands"))
        self.assertEqual((headers["Authorization"], headers["Accept"]), (f"Bearer {TOKEN}", "text/event-stream"))

    def test_the_snapshot_body_is_exactly_the_nonce_and_the_snapshot(self) -> None:
        document = fleet_document(LEDGER_A)
        ack = self.client.post_snapshot("nonce-0001", document)
        self.assertEqual(ack, snapshot_ack(document))
        self.assertEqual(self.http.paths("POST"), ["/bot/fleet/snapshot"])
        [(headers, body)] = self.http.posted("/bot/fleet/snapshot")
        self.assertEqual(json.loads(body), {"session_nonce": "nonce-0001", "snapshot": document})
        self.assertEqual((headers["Content-Type"], headers["Authorization"]), ("application/json", f"Bearer {TOKEN}"))

    def test_the_fences_in_the_snapshot_answer_come_back_to_the_caller(self) -> None:
        document = fleet_document(LEDGER_A)
        fence = {"header": {"command_kind": FENCE}, "payload": {}, "signature_hex": "00" * 64}
        answer = canonical_json(snapshot_ack(document, [fence])).encode("utf-8")
        self.http.replies[("POST", "/bot/fleet/snapshot")] = (200, answer)
        self.assertEqual(self.client.post_snapshot("nonce-0001", document)["fences"], [fence])

    def test_receipt_and_media_posts_reach_their_routes(self) -> None:
        receipt = {"answer_state": "applied", "detail": {}, "request_key": "rk-1"}
        self.client.post_answer_receipt(receipt)
        payload = bytes(range(256)) * 300
        media = MediaFacts(sha256_hex(payload), len(payload), "application/octet-stream")
        self.client.post_media("rk 2", media, iter([payload[:65536], payload[65536:]]))
        self.assertEqual(
            self.http.paths("POST"),
            ["/bot/fleet/answer-receipt", "/bot/media/plan", "/bot/media?request_key=rk+2"],
        )
        [(headers, body)] = self.http.posted("/bot/fleet/answer-receipt")
        self.assertEqual((json.loads(body), headers["Content-Type"]), (receipt, "application/json"))
        [(headers, body)] = self.http.posted("/bot/media/plan")
        self.assertEqual(
            json.loads(body),
            {"mime": media.mime, "request_key": "rk 2", "sha256": media.sha256, "size": media.size},
        )
        self.assertEqual((headers["Content-Type"], headers["Authorization"]), ("application/json", f"Bearer {TOKEN}"))
        [(headers, body)] = self.http.posted("/bot/media?request_key=rk+2")
        self.assertEqual(body, payload)
        self.assertEqual(
            (headers["Content-Length"], headers["Content-Type"], headers["Authorization"]),
            (str(len(payload)), "application/octet-stream", f"Bearer {TOKEN}"),
        )

    def test_any_answer_outside_2xx_is_a_refusal_and_never_a_lost_link(self) -> None:
        document = fleet_document(LEDGER_A)
        posts: dict[str, Callable[[], object]] = {
            "/bot/fleet/snapshot": lambda: self.client.post_snapshot("nonce-0001", document),
            "/bot/fleet/answer-receipt": lambda: self.client.post_answer_receipt({"request_key": "rk-1"}),
            "/bot/media/plan": lambda: self.client.post_media("rk-1", SMALL, iter([b"ok"])),
            "/bot/media": lambda: self.client.post_media("rk-1", SMALL, iter([b"ok"])),
        }
        for route, post in posts.items():
            for status in REFUSING_STATUSES:
                with self.subTest(route=route, status=status):
                    self.http.replies[("POST", route)] = (status, b'{"error":"no"}')
                    with self.assertRaisesRegex(ServerRefusedError, f"HTTP {status}"):
                        post()
            if route == "/bot/media/plan":
                del self.http.replies[("POST", route)]
                continue
            self.http.replies[("POST", route)] = (204, b"")
            if route != "/bot/fleet/snapshot":
                post()

    def test_a_snapshot_answer_that_is_not_an_accepting_object_is_a_refusal(self) -> None:
        document = fleet_document(LEDGER_A)
        mismatch = {**snapshot_ack(document), "outcome": "mismatch", "reason": "rewound"}
        claimed = {**snapshot_ack(document), "outcome": "claimed_twice", "reason": "second_machine"}
        for label, body, wording in (
            ("not JSON", b"not json", "not JSON"),
            ("empty", b"", "not JSON"),
            ("NaN", b'{"highestSeen":NaN}', "not JSON"),
            ("a list", b"[]", "not a JSON object"),
            ("mismatch", canonical_json(mismatch).encode("utf-8"), "mismatch: rewound"),
            ("claimed twice", canonical_json(claimed).encode("utf-8"), "claimed_twice: second_machine"),
        ):
            with self.subTest(answer=label):
                self.http.replies[("POST", "/bot/fleet/snapshot")] = (200, body)
                with self.assertRaisesRegex(ServerRefusedError, wording):
                    self.client.post_snapshot("nonce-0001", document)

    def test_an_unreachable_server_is_a_lost_link_on_every_call(self) -> None:
        self.http.replies[("GET", "/bot/fleet/commands")] = (503, b"")
        self.http.close()
        calls: dict[str, Callable[[], object]] = {
            "commands": self.client.open_commands,
            "snapshot": lambda: self.client.post_snapshot("nonce-0001", fleet_document(LEDGER_A)),
            "receipt": lambda: self.client.post_answer_receipt({"request_key": "rk-1"}),
            "media": lambda: self.client.post_media("rk-1", SMALL, iter([b"ok"])),
        }
        for label, call in calls.items():
            with self.subTest(call=label), self.assertRaises(LinkDownError):
                call()

    def test_a_command_stream_that_is_not_served_is_a_lost_link(self) -> None:
        wrong = HttpUplinkServer(f"{self.http.url}/elsewhere", Secret(TOKEN))
        self.http.replies[("GET", "/elsewhere/bot/fleet/commands")] = (404, b"{}")
        with self.assertRaisesRegex(LinkDownError, "HTTP 404"):
            wrong.open_commands()

    def test_only_https_or_loopback_http_origins_are_accepted(self) -> None:
        for url in (
            "http://example.test",
            "http://example.test:8080/x",
            "https://user:word@example.test",
            "ftp://example.test",
            "example.test",
            "",
        ):
            with self.subTest(url=url), self.assertRaises(WireConfigError):
                HttpUplinkServer(url, Secret(TOKEN))
        for url in (
            "https://example.test",
            "https://example.test/base/",
            "http://127.0.0.1:9",
            "http://localhost:9",
            "http://[::1]:9",
        ):
            with self.subTest(url=url):
                self.assertIsInstance(HttpUplinkServer(url, Secret(TOKEN)), HttpUplinkServer)


class HttpUplinkTest(HttpCase):
    def setUp(self) -> None:
        super().setUp()
        self.now = float(EPOCH)
        self.sockets = FakeLedgerSockets()
        self.doc_a = fleet_document(LEDGER_A, fleet="main")
        self.doc_b = fleet_document(LEDGER_B, fleet="side")
        write_fleet(self.fleets_root, "main", self.doc_a)
        write_fleet(self.fleets_root, "side", self.doc_b)
        self.daemon = Uplink(
            UplinkConfig(MACHINE, self.fleets_root, tick_seconds=0.01),
            self.client,
            KeyRing(self.keys_dir),
            self.sockets,
            clock=lambda: self.now,
        )

    def snapshot_ledgers(self) -> list[object]:
        return [json.loads(body)["snapshot"]["ledger_id"] for _, body in self.http.posted("/bot/fleet/snapshot")]

    def fleets(self) -> dict[str, dict[str, object]]:
        listed = self.daemon.status()["fleets"]
        assert isinstance(listed, list)
        return {str(item["fleet"]): item for item in listed}

    def step(self, seconds: float = 0.0) -> None:
        self.now += seconds
        self.daemon.scan()
        self.daemon.push()

    def test_a_lasting_server_error_for_one_ledger_never_stalls_the_other_fleet(self) -> None:
        for status in (503, 500, 409, 400):
            with self.subTest(status=status):
                self.http.requests.clear()
                self.http.snapshot_status = {LEDGER_A: status}
                self.daemon.rotate()
                for _ in range(40):
                    self.step(1)
                self.assertEqual(self.snapshot_ledgers().count(LEDGER_B), 1)
                self.assertEqual(self.snapshot_ledgers().count(LEDGER_A), 6)
                fleets = self.fleets()
                self.assertEqual(fleets["main"]["error"], f"the snapshot was refused: HTTP {status}")
                self.assertEqual((fleets["main"]["synced"], fleets["side"]["synced"]), (False, True))
                command = self.signer.command(
                    CARD_RESOLVE, resolve_payload(self.doc_b), f"rk-{status}", ledger_id=LEDGER_B
                )
                self.assertEqual(self.daemon.handle({"command": command, "note": ""}), "applied")
                self.http.snapshot_status = {}
                self.step(60)
                self.assertEqual((self.fleets()["main"]["synced"], self.fleets()["main"]["error"]), (True, ""))
        receipts = [json.loads(body)["request_key"] for _, body in self.http.posted("/bot/fleet/answer-receipt")]
        self.assertEqual(receipts, ["rk-400"])

    def test_an_oversized_projection_is_refused_for_its_own_fleet_only(self) -> None:
        self.http.max_snapshot_bytes = 64 * 1024
        write_fleet(self.fleets_root, "main", digested({**self.doc_a, "closed_recent": ["x" * 1024] * 128}))
        self.daemon.rotate()
        self.step()
        self.assertEqual(self.fleets()["main"]["error"], "the snapshot was refused: HTTP 413")
        self.assertEqual((self.fleets()["main"]["synced"], self.fleets()["side"]["synced"]), (False, True))
        write_fleet(self.fleets_root, "main", fleet_document(LEDGER_A, seq=11))
        self.step(1)
        self.assertEqual((self.fleets()["main"]["synced"], self.fleets()["main"]["error"]), (True, ""))

    def test_a_signed_command_runs_end_to_end_over_http_and_a_real_fleet_socket(self) -> None:
        root = self.fleets_root / "main"
        ledger = LineSocketServer(root / "s.sock", writer)
        self.addCleanup(ledger.close)
        soon = int(time.time()) + 30
        command = self.signer.command(
            CARD_RESOLVE, resolve_payload(self.doc_a, note="Go"), "rk-http", expires_at_unix=soon
        )
        fence = self.signer.command(
            FENCE, {"target_request_key": "rk-old", "void_if_absent": True}, "fence-rk-old", expires_at_unix=None
        )
        self.http.frames = [sse_frame(1, "fence", fence), sse_frame(2, "command", {"command": command, "note": "Go"})]
        daemon = Uplink(
            UplinkConfig(MACHINE, self.fleets_root, fleets=("main",), tick_seconds=0.01),
            self.client,
            KeyRing(self.keys_dir),
        )
        stop = threading.Event()
        worker = threading.Thread(target=daemon.run, args=(stop,), daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 5
            while len(self.http.posted("/bot/fleet/answer-receipt")) < 2 and time.monotonic() < deadline:
                time.sleep(0.005)
        finally:
            stop.set()
            self.http.release.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        receipts = [json.loads(body) for _, body in self.http.posted("/bot/fleet/answer-receipt")]
        self.assertEqual(
            [(item["request_key"], item["answer_state"], item["ledger_id"]) for item in receipts],
            [("rk-old", "voided", LEDGER_A), ("rk-http", "applied", LEDGER_A)],
        )
        self.assertEqual([set(item) for item in receipts], [ANSWER_KEYS, ANSWER_KEYS])
        self.assertEqual([request["op"] for request in ledger.requests], [FENCE, CARD_RESOLVE])
        self.assertEqual((ledger.requests[1]["command"], ledger.requests[1]["note"]), (command, "Go"))
        self.assertEqual(self.http.requests[0][:2], ("GET", "/bot/fleet/commands"))
        [(_, body)] = self.http.posted("/bot/fleet/snapshot")
        self.assertEqual(json.loads(body), {"session_nonce": daemon.session_nonce, "snapshot": self.doc_a})


class UplinkCommandTest(HttpCase):
    def setUp(self) -> None:
        super().setUp()
        self.state_dir = self.tmp / "state"
        self.token_file = self.tmp / "machine.token"
        self.token_file.write_text(f"{TOKEN}\n", encoding="ascii")
        self.token_file.chmod(0o600)
        self.env = {"HOME": str(self.tmp), "PATH": os.environ.get("PATH", ""), "SFLEET_HOME": str(self.tmp / "sfleet")}
        self.children: list[subprocess.Popen[str]] = []
        self.addCleanup(self.reap)

    def reap(self) -> None:
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.communicate()

    def qd(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, self.env, clear=True),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def run_args(self, **changes: str) -> list[str]:
        options = {
            "--server": self.http.url,
            "--machine-uid": MACHINE,
            "--token-file": str(self.token_file),
            "--state-dir": str(self.state_dir),
            **changes,
        }
        return ["uplink", "run", *(part for pair in options.items() for part in pair if pair[1])]

    def test_status_says_not_running_until_an_uplink_has_published(self) -> None:
        code, out, _ = self.qd("uplink", "status", "--state-dir", str(self.state_dir))
        self.assertEqual((code, json.loads(out)), (1, {"format": "uplink-status/1", "running": False}))
        write_fleet(self.fleets_root, "main", fleet_document(LEDGER_A))
        daemon = Uplink(
            UplinkConfig(MACHINE, self.fleets_root, state_dir=self.state_dir), FakeServer(), KeyRing(self.keys_dir)
        )
        daemon.rotate()
        daemon.scan()
        daemon.push()
        daemon.publish_status()
        code, out, _ = self.qd("uplink", "status", "--state-dir", str(self.state_dir))
        status = json.loads(out)
        self.assertEqual((code, status["running"], status["machine_uid"]), (0, True, MACHINE))
        self.assertEqual([(item["fleet"], item["synced"]) for item in status["fleets"]], [("main", True)])
        self.env["QD_UPLINK_STATE_DIR"] = str(self.state_dir)
        self.assertEqual(self.qd("uplink", "status")[0], 0)

    def test_run_refuses_to_start_without_a_safe_server_machine_and_token(self) -> None:
        loose = self.tmp / "loose.token"
        loose.write_text(f"{TOKEN}\n", encoding="ascii")
        loose.chmod(0o644)
        refusals = {
            "no server": self.run_args(**{"--server": ""}),
            "no token": self.run_args(**{"--token-file": ""}),
            "an unsafe machine": self.run_args(**{"--machine-uid": "machine host"}),
            "a remote plain http server": self.run_args(**{"--server": "http://example.test"}),
            "a token others can read": self.run_args(**{"--token-file": str(loose)}),
            "a missing token": self.run_args(**{"--token-file": str(self.tmp / "absent")}),
            "an unsafe fleet": [*self.run_args(), "--fleet", "Main Fleet"],
        }
        for label, args in refusals.items():
            with self.subTest(refusal=label):
                code, out, err = self.qd(*args)
                self.assertEqual((code, out), (2, ""))
                self.assertTrue(err.startswith("qd: "))
                self.assertNotIn(TOKEN, err)
        self.assertEqual(self.http.requests, [])
        self.assertFalse(self.state_dir.exists())

    def test_the_command_syncs_every_fleet_reports_running_and_stops_on_a_signal(self) -> None:
        document = fleet_document(LEDGER_A)
        write_fleet(self.fleets_root, "main", document)
        command = [sys.executable, "-B", str(QD), *self.run_args()]
        child = subprocess.Popen(command, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.children.append(child)
        _, _, headers, body = self.http.wait_for("POST", "/bot/fleet/snapshot", timeout=10)
        posted = json.loads(body)
        self.assertEqual((set(posted), posted["snapshot"]), ({"session_nonce", "snapshot"}, document))
        self.assertEqual(headers["Authorization"], f"Bearer {TOKEN}")
        status: dict[str, object] = {}
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (status.get("fleets") and status.get("link") == "connected"):
            status = read_status(self.state_dir, int(time.time()))
            time.sleep(0.01)
        self.assertEqual((status["running"], status["pid"], status["link"]), (True, child.pid, "connected"))
        child.send_signal(signal.SIGTERM)
        self.http.release.set()
        out, err = child.communicate(timeout=10)
        self.assertEqual((child.returncode, out, err), (0, "", ""))
        stopped = read_status(self.state_dir, int(time.time()))
        self.assertEqual((stopped["running"], stopped["link"]), (False, "down"))
        self.assertNotIn(TOKEN, (self.state_dir / "status.json").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
