import contextlib
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from collections.abc import Iterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fleetbridge import (
    FleetWatcher,
    HoldTokensRefusedError,
    LedgerFacts,
    SnapshotRefusedError,
    SockFailedError,
    command,
    find_proof,
    grace_seconds,
    hold_token,
    ledger_state,
    outcome_of,
    parse_snapshot,
    sock_call,
)

import support

NOW = 1_800_000_000.0
PRECEDENCE = (
    "claimed_twice",
    "mismatch",
    "down",
    "restarting",
    "offline",
    "syncing",
    "current",
)


def facts(
    *,
    claimed_twice: bool = False,
    mismatch: bool = False,
    seen: bool = True,
    readable: bool = True,
    lifecycle: str | None = "running",
    grace_until: float | None = None,
) -> LedgerFacts:
    return LedgerFacts(claimed_twice, mismatch, seen, readable, lifecycle, grace_until)


class LedgerStateTest(unittest.TestCase):
    def test_each_state_has_its_own_cause(self) -> None:
        table = {
            "claimed_twice": facts(claimed_twice=True),
            "mismatch": facts(mismatch=True),
            "down": facts(lifecycle="down"),
            "restarting": facts(lifecycle="restarting", grace_until=NOW + 1),
            "offline": facts(readable=False),
            "syncing": facts(seen=False, readable=False, lifecycle=None),
            "current": facts(),
        }
        self.assertEqual(tuple(table), PRECEDENCE)
        for wanted, given in table.items():
            self.assertEqual(ledger_state(given, NOW), wanted)

    def test_every_stopped_lifecycle_is_down(self) -> None:
        for lifecycle in ("down", "paused", "moved"):
            self.assertEqual(ledger_state(facts(lifecycle=lifecycle), NOW), "down")
        for grace in (None, NOW, NOW - 1):
            given = facts(lifecycle="restarting", grace_until=grace)
            self.assertEqual(ledger_state(given, NOW), "down")
        waiting = facts(lifecycle="restarting", grace_until=NOW + 0.5)
        self.assertEqual(ledger_state(waiting, NOW), "restarting")

    def test_a_higher_cause_always_wins(self) -> None:
        causes: dict[str, dict[str, object]] = {
            "claimed_twice": {"claimed_twice": True},
            "mismatch": {"mismatch": True},
            "down": {"lifecycle": "down"},
            "restarting": {"lifecycle": "restarting", "grace_until": NOW + 5},
            "offline": {"readable": False},
        }
        names = list(causes)
        for high_at, high in enumerate(names):
            for low in names[high_at + 1 :]:
                if {high, low} == {"down", "restarting"}:
                    continue
                merged = {**causes[low], **causes[high]}
                given = LedgerFacts(
                    claimed_twice=bool(merged.get("claimed_twice", False)),
                    mismatch=bool(merged.get("mismatch", False)),
                    seen=True,
                    readable=bool(merged.get("readable", True)),
                    lifecycle=str(merged.get("lifecycle", "running")),
                    grace_until=NOW + 5 if "grace_until" in merged else None,
                )
                with self.subTest(high=high, low=low):
                    self.assertEqual(ledger_state(given, NOW), high)

    def test_an_unread_ledger_is_syncing_and_an_odd_lifecycle_is_a_mismatch(
        self,
    ) -> None:
        unread = facts(seen=False, readable=True, lifecycle=None)
        self.assertEqual(ledger_state(unread, NOW), "syncing")
        self.assertEqual(ledger_state(facts(lifecycle="dancing"), NOW), "mismatch")

    def test_the_contract_lists_the_same_order(self) -> None:
        listed = support.contract()["ledgerStatePrecedence"]
        self.assertEqual([name for name in listed if name != "stale"], list(PRECEDENCE))

    def test_grace_may_be_null_a_number_or_an_iso_time(self) -> None:
        self.assertIsNone(grace_seconds(None))
        self.assertIsNone(grace_seconds("soon"))
        self.assertIsNone(grace_seconds(True))
        self.assertEqual(grace_seconds(1_800_000_060), 1_800_000_060.0)
        self.assertEqual(grace_seconds("2027-01-15T08:00:00Z"), 1_800_000_000.0)
        self.assertEqual(grace_seconds("2027-01-15T08:00:00+00:00"), 1_800_000_000.0)
        self.assertEqual(grace_seconds("2027-01-15T08:00:00"), 1_800_000_000.0)


class SnapshotTest(unittest.TestCase):
    def _raw(self, document: support.Json) -> bytes:
        return json.dumps(document).encode("utf-8")

    def test_a_sealed_snapshot_is_read(self) -> None:
        document = support.snapshot(grace_until="2027-01-15T08:00:00Z")
        snapshot = parse_snapshot(self._raw(document))
        self.assertEqual(snapshot.ledger_id, support.LEDGER_A)
        self.assertEqual((snapshot.epoch, snapshot.seq), (3, 10))
        self.assertEqual(snapshot.grace_until, 1_800_000_000.0)
        self.assertEqual(snapshot.asks[0]["card"]["raw_card_id"], "card-a42-3")
        self.assertEqual(snapshot.digest, document["digest"])

    def test_the_digest_covers_non_ascii_text_as_utf8(self) -> None:
        document = support.snapshot(fleet="flotte-é")
        parse_snapshot(json.dumps(document, ensure_ascii=False).encode("utf-8"))
        parse_snapshot(json.dumps(document, ensure_ascii=True).encode("utf-8"))

    def test_a_changed_or_malformed_snapshot_is_refused(self) -> None:
        good = support.snapshot()
        broken: list[support.Json] = [
            {**good, "seq": 11},
            {**good, "digest": "0" * 64},
            support.sealed({**good, "format": "fleet/2"}),
            support.sealed({**good, "ledger_id": "../../etc"}),
            support.sealed({**good, "epoch": -1}),
            support.sealed({**good, "epoch": True}),
            support.sealed({**good, "lifecycle": "dancing"}),
            support.sealed({**good, "commander": "bot-a"}),
            support.sealed({**good, "asks": [support.ask("../x")]}),
            support.sealed({**good, "asks": [support.ask(sort=[1, 2, 3])]}),
            support.sealed({**good, "asks": [support.ask(), support.ask()]}),
            support.sealed({**good, "asks": [support.ask(held={**support.card(), "rev": "3"})]}),
            support.sealed(
                {
                    **good,
                    "asks": [support.ask(held={**support.card(), "raw_card_id": "a/b"})],
                }
            ),
        ]
        for name in ("ledger_id", "asks", "digest", "commander"):
            less = {key: value for key, value in good.items() if key != name}
            broken.append(less if name == "digest" else support.sealed(less))
        for document in broken:
            with self.subTest(document=document), self.assertRaises(SnapshotRefusedError):
                parse_snapshot(self._raw(document))
        for raw in (b"", b"[]", b"{", b"\xff", b"[" * 100_000):
            with self.assertRaises(SnapshotRefusedError):
                parse_snapshot(raw)


class WatcherTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.sfleet = Path(folder.name)
        self.clock = support.Clock(NOW)
        self.watcher = FleetWatcher(self.sfleet, self.clock)

    def _states(self) -> dict[str, str]:
        self.watcher.scan()
        return {ledger.name: ledger.state for ledger in self.watcher.ledgers()}

    def _write(
        self,
        name: str,
        *,
        ledger_id: str = support.LEDGER_A,
        epoch: int = 3,
        seq: int = 10,
        fleet: str = "main",
        lifecycle: str = "running",
        grace_until: object = None,
    ) -> Path:
        document = support.snapshot(
            ledger_id,
            epoch=epoch,
            seq=seq,
            fleet=fleet,
            lifecycle=lifecycle,
            grace_until=grace_until,
        )
        return support.write_projection(self.sfleet, name, document)

    def test_no_fleets_is_an_empty_list(self) -> None:
        self.assertFalse(self.watcher.scan())
        self.assertEqual(self.watcher.ledgers(), [])

    def test_a_running_fleet_is_current_and_a_scan_reports_changes_once(self) -> None:
        self._write("main")
        self.assertTrue(self.watcher.scan())
        self.assertFalse(self.watcher.scan())
        ledger = self.watcher.ledger(support.LEDGER_A)
        self.assertIsNotNone(ledger)
        if ledger is not None:
            self.assertEqual((ledger.state, ledger.fleet), ("current", "main"))
        self._write("main", seq=11)
        self.assertTrue(self.watcher.scan())

    def test_an_unchanged_file_is_not_read_again(self) -> None:
        fleet_dir = self._write("main")
        self.watcher.scan()
        path = fleet_dir / "projection" / "fleet-1.json"
        info = path.stat()
        with path.open("r+b") as handle:
            handle.write(b"{" * 10)
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual(self._states(), {"main": "current"})
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1))
        self.assertEqual(self._states(), {"main": "mismatch"})

    def test_sibling_fleets_are_judged_apart(self) -> None:
        self._write("alpha")
        self._write("beta", ledger_id=support.LEDGER_B, lifecycle="paused")
        self.assertEqual(self._states(), {"alpha": "current", "beta": "down"})
        (self.sfleet / "fleets" / "alpha" / "projection" / "fleet-1.json").unlink()
        self.assertEqual(self._states(), {"alpha": "offline", "beta": "down"})
        self._write("beta", ledger_id=support.LEDGER_B, seq=11)
        self.assertEqual(self._states(), {"alpha": "offline", "beta": "current"})
        self._write("alpha")
        self.assertEqual(self._states(), {"alpha": "current", "beta": "current"})

    def test_a_restart_is_restarting_until_its_grace_ends(self) -> None:
        self._write("main", lifecycle="restarting", grace_until=NOW + 30)
        self.assertEqual(self._states(), {"main": "restarting"})
        self.clock.advance(30)
        self.assertTrue(self.watcher.scan())
        self.assertEqual(self._states(), {"main": "down"})
        self._write("main", lifecycle="running", seq=11)
        self.assertEqual(self._states(), {"main": "current"})

    def test_a_bad_digest_is_a_mismatch_and_the_last_good_one_stays(self) -> None:
        fleet_dir = self._write("main")
        self.assertEqual(self._states(), {"main": "current"})
        document = {**support.snapshot(seq=11), "seq": 12}
        support.write_projection(self.sfleet, "main", document)
        self.assertEqual(self._states(), {"main": "mismatch"})
        ledger = self.watcher.ledger(support.LEDGER_A)
        self.assertIsNotNone(ledger)
        if ledger is not None and ledger.snapshot is not None:
            self.assertEqual(ledger.snapshot.seq, 10)
            self.assertEqual(ledger.directory, fleet_dir)
        self._write("main", seq=13)
        self.assertEqual(self._states(), {"main": "current"})

    def test_history_going_backwards_is_a_mismatch(self) -> None:
        self._write("main", epoch=3, seq=10)
        self.assertEqual(self._states(), {"main": "current"})
        for epoch, seq in ((3, 9), (2, 99)):
            self._write("main", epoch=epoch, seq=seq)
            self.assertEqual(self._states(), {"main": "mismatch"})
        self._write("main", epoch=3, seq=10, fleet="renamed")
        self.assertEqual(self._states(), {"main": "mismatch"})
        self._write("main", epoch=4, seq=0)
        self.assertEqual(self._states(), {"main": "current"})

    def test_a_first_read_that_fails_is_a_mismatch_or_syncing(self) -> None:
        support.write_projection(self.sfleet, "odd", {"format": "fleet/9"})
        folder = self.sfleet / "fleets" / "slow" / "projection" / "fleet-1.json"
        folder.mkdir(parents=True)
        self.assertEqual(self._states(), {"odd": "mismatch", "slow": "syncing"})

    def test_one_ledger_in_two_folders_is_claimed_twice(self) -> None:
        self._write("alpha")
        self._write("beta", ledger_id=support.LEDGER_B)
        self._write("copy", lifecycle="down")
        self.assertEqual(
            self._states(),
            {"alpha": "claimed_twice", "beta": "current", "copy": "claimed_twice"},
        )

    def test_folders_with_odd_names_are_not_watched(self) -> None:
        self._write("main")
        self._write(".hidden", ledger_id=support.LEDGER_B)
        fleets = self.sfleet / "fleets"
        (fleets / "alias").symlink_to(fleets / "main", target_is_directory=True)
        self.assertEqual(self._states(), {"main": "current"})

    def test_a_fifo_in_place_of_the_projection_is_refused_without_waiting(
        self,
    ) -> None:
        fleet_dir = self._write("main")
        self.assertEqual(self._states(), {"main": "current"})
        path = fleet_dir / "projection" / "fleet-1.json"
        path.unlink()
        os.mkfifo(path, 0o600)
        support.promptly(self.watcher.scan, path)
        states = {ledger.name: ledger.state for ledger in self.watcher.ledgers()}
        self.assertEqual(states, {"main": "offline"})

    def test_a_projection_folder_that_is_a_link_is_not_followed(self) -> None:
        real = support.write_projection(self.sfleet / "other", "main", support.snapshot())
        support.write_tokens(real, {"c1:3:h": "live"})
        linked = self.sfleet / "fleets" / "main"
        linked.mkdir(mode=0o700, parents=True)
        (linked / "projection").symlink_to(real / "projection", target_is_directory=True)
        self.assertEqual(self._states(), {"main": "syncing"})
        self.assertIsNone(self.watcher.ledger(support.LEDGER_A))
        with self.assertRaises(HoldTokensRefusedError):
            hold_token(linked, "c1", 3, "h")


class HoldTokenTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.fleet_dir = support.write_projection(Path(folder.name), "main", support.snapshot())

    def test_the_listed_form_is_read(self) -> None:
        rows = [
            {"raw_card_id": "c1", "rev": 2, "offer_hash": "h", "hold_token": "old"},
            {"raw_card_id": "c1", "rev": 3, "offer_hash": "h", "hold_token": "live"},
        ]
        support.write_tokens(self.fleet_dir, {"tokens": rows})
        self.assertEqual(hold_token(self.fleet_dir, "c1", 3, "h"), "live")
        self.assertEqual(hold_token(self.fleet_dir, "c1", 2, "h"), "old")
        self.assertIsNone(hold_token(self.fleet_dir, "c1", 4, "h"))
        self.assertIsNone(hold_token(self.fleet_dir, "c1", 3, "other"))

    def test_the_flat_form_is_read(self) -> None:
        support.write_tokens(self.fleet_dir, {"c1:3:h": "live", "c2:1:h": 7})
        self.assertEqual(hold_token(self.fleet_dir, "c1", 3, "h"), "live")
        self.assertIsNone(hold_token(self.fleet_dir, "c2", 1, "h"))
        self.assertIsNone(hold_token(self.fleet_dir, "c3", 1, "h"))

    def test_a_missing_or_broken_file_gives_no_token(self) -> None:
        self.assertIsNone(hold_token(self.fleet_dir, "c1", 3, "h"))
        path = self.fleet_dir / "projection" / "hold-tokens.json"
        for text in ("{", "[]", '"x"'):
            path.write_text(text, encoding="utf-8")
            self.assertIsNone(hold_token(self.fleet_dir, "c1", 3, "h"))

    def test_a_fifo_a_link_or_a_folder_in_its_place_is_refused(self) -> None:
        path = self.fleet_dir / "projection" / "hold-tokens.json"
        os.mkfifo(path, 0o600)
        with self.assertRaises(HoldTokensRefusedError):
            support.promptly(lambda: hold_token(self.fleet_dir, "c1", 3, "h"), path)
        path.unlink()
        real = self.fleet_dir / "tokens-elsewhere.json"
        real.write_text(json.dumps({"c1:3:h": "live"}), encoding="utf-8")
        path.symlink_to(real)
        with self.assertRaises(HoldTokensRefusedError):
            hold_token(self.fleet_dir, "c1", 3, "h")
        path.unlink()
        path.mkdir()
        with self.assertRaises(HoldTokensRefusedError):
            hold_token(self.fleet_dir, "c1", 3, "h")


class ProofTest(unittest.TestCase):
    def test_a_proof_is_found_by_the_first_twelve_hex_digits(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            fleet_dir = Path(folder)
            proofs = fleet_dir / "bucket" / "tasks" / "a42" / "proofs"
            proofs.mkdir(parents=True)
            sha256 = "ab" * 32
            self.assertIsNone(find_proof(fleet_dir, "a42", sha256))
            (proofs / "other-000000000000.txt").write_bytes(b"x")
            self.assertIsNone(find_proof(fleet_dir, "a42", sha256))
            wanted = proofs / f"check-{sha256[:12]}.txt"
            wanted.write_bytes(b"x")
            self.assertEqual(find_proof(fleet_dir, "a42", sha256), wanted)
            self.assertIsNone(find_proof(fleet_dir, "a43", sha256))


class OutcomeTest(unittest.TestCase):
    def test_each_result_maps_to_one_answer_state(self) -> None:
        self.assertEqual(outcome_of({"result": "applied"}).state, "applied")
        self.assertEqual(outcome_of({"result": "expired"}).state, "expired")
        self.assertEqual(outcome_of({"result": "voided"}).state, "voided")
        stale = outcome_of({"result": "hold_superseded", "current_rev": 4})
        self.assertEqual((stale.state, stale.detail), ("superseded", {"currentRev": 4}))
        done = outcome_of({"result": "already_resolved", "by": "cli", "option": "B", "at": "14:05"})
        self.assertEqual(done.state, "already_resolved")
        self.assertEqual(done.detail, {"by": "cli", "option": "B", "at": "14:05"})
        clash = outcome_of({"result": "key_conflict"})
        self.assertEqual((clash.state, clash.conflict), ("rejected", True))
        for reply in ({"result": "nope"}, {}, {"result": 5}, {"ok": True}):
            self.assertEqual(outcome_of(reply).state, "rejected")

    def test_a_reply_never_copies_unknown_fields(self) -> None:
        reply = {"result": "Odd Words here", "local_hold_token": "secret-token"}
        self.assertEqual(outcome_of(reply).detail, {})
        done = outcome_of({"result": "already_resolved", "by": {"token": "secret"}})
        self.assertEqual(done.detail, {"by": None, "option": None, "at": None})

    def test_a_refusal_keeps_its_reason_word_and_nothing_else(self) -> None:
        signed = {"ok": False, "error": "signature_required", "result": "rejected"}
        refused = outcome_of({**signed, "actor": "web", "detail": {"reason": "signature_required", "pid": 4242}})
        self.assertEqual(refused.state, "rejected")
        self.assertEqual(refused.detail, {"result": "rejected", "reason": "signature_required"})
        self.assertEqual(outcome_of({"detail": {"reason": "actor_refused"}}).detail, {"reason": "actor_refused"})
        bare = {"result": "rejected"}
        for odd in ("Odd Words here", {"token": "secret"}, 5, None, "x" * 41):
            with self.subTest(reason=odd):
                self.assertEqual(outcome_of({**bare, "detail": {"reason": odd}}).detail, bare)
        self.assertEqual(outcome_of({**bare, "detail": "actor_refused"}).detail, bare)

    def test_a_dropped_call_is_fenced_once(self) -> None:
        transport = support.Transport()
        transport.replies = [SockFailedError("dropped"), {"result": "voided"}]
        request = {"op": "card_resolve", "request_key": "key-12345"}
        outcome = command(transport, Path("/nowhere"), request)
        self.assertEqual(outcome.state, "voided")
        self.assertEqual(
            transport.calls[1],
            {
                "op": "card_resolve_fence",
                "target_request_key": "key-12345",
                "void_if_absent": True,
            },
        )
        transport.replies = [SockFailedError("dropped"), SockFailedError("dropped")]
        self.assertEqual(command(transport, Path("/nowhere"), request).state, "unknown")
        self.assertEqual(len(transport.calls), 4)


@contextlib.contextmanager
def fleet_socket(fleet_dir: Path, reply: bytes) -> Iterator[list[bytes]]:
    heard: list[bytes] = []
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(fleet_dir / "s.sock"))
    (fleet_dir / "s.sock").chmod(0o600)
    listener.listen(1)

    def answer() -> None:
        with contextlib.suppress(OSError):
            connection, _ = listener.accept()
            with connection, connection.makefile("rb") as reader:
                heard.append(reader.readline())
                connection.sendall(reply)

    worker = threading.Thread(target=answer, daemon=True)
    worker.start()
    try:
        yield heard
    finally:
        with (
            contextlib.suppress(OSError),
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as wake,
        ):
            wake.connect(str(fleet_dir / "s.sock"))
        worker.join(1.0)
        listener.close()


class SockCallTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.fleet_dir = Path(folder.name) / "main"
        self.fleet_dir.mkdir(mode=0o700)

    def test_one_json_line_goes_out_and_one_comes_back(self) -> None:
        with fleet_socket(self.fleet_dir, b'{"result":"applied"}\n') as heard:
            reply = sock_call(self.fleet_dir, {"op": "rank_edit", "captain_rank": 2})
        self.assertEqual(reply, {"result": "applied"})
        self.assertEqual(json.loads(heard[0]), {"op": "rank_edit", "captain_rank": 2})
        self.assertTrue(heard[0].endswith(b"\n"))

    def test_a_peer_of_another_user_is_not_trusted(self) -> None:
        with (
            fleet_socket(self.fleet_dir, b'{"result":"applied"}\n') as heard,
            self.assertRaises(SockFailedError),
        ):
            sock_call(self.fleet_dir, {"op": "x"}, peer=lambda _peer: os.geteuid() + 1)
        self.assertEqual(b"".join(heard), b"")

    def test_a_loose_socket_or_folder_is_refused(self) -> None:
        with fleet_socket(self.fleet_dir, b"{}\n"):
            (self.fleet_dir / "s.sock").chmod(0o660)
            with self.assertRaises(SockFailedError):
                sock_call(self.fleet_dir, {"op": "x"})
            (self.fleet_dir / "s.sock").chmod(0o600)
            self.fleet_dir.chmod(0o750)
            with self.assertRaises(SockFailedError):
                sock_call(self.fleet_dir, {"op": "x"})
            self.fleet_dir.chmod(0o700)

    def test_a_missing_plain_or_silent_socket_fails(self) -> None:
        with self.assertRaises(SockFailedError):
            sock_call(self.fleet_dir, {"op": "x"})
        (self.fleet_dir / "s.sock").write_bytes(b"")
        (self.fleet_dir / "s.sock").chmod(0o600)
        with self.assertRaises(SockFailedError):
            sock_call(self.fleet_dir, {"op": "x"})
        (self.fleet_dir / "s.sock").unlink()
        for reply in (b"", b"not json\n", b"[1]\n", b'{"result":"applied"}'):
            with (
                self.subTest(reply=reply),
                fleet_socket(self.fleet_dir, reply),
                self.assertRaises(SockFailedError),
            ):
                sock_call(self.fleet_dir, {"op": "x"}, seconds=0.05)
            (self.fleet_dir / "s.sock").unlink()


class SourceTest(unittest.TestCase):
    def test_no_source_file_names_the_ledger_database(self) -> None:
        needle = "ledger" + ".db"
        for path in sorted(support.SOURCE.rglob("*")):
            if path.is_file() and path.suffix in ("", ".py", ".md"):
                self.assertNotIn(needle, path.read_text(encoding="utf-8"), path.name)


if __name__ == "__main__":
    unittest.main()
