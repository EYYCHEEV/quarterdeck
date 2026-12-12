import json
import os
import pathlib
import stat
import sys
import unittest

sys.path[:0] = [str(pathlib.Path(__file__).resolve().parent), str(pathlib.Path(__file__).resolve().parents[1])]

import support
from qd_cli.contracts import canonical_json, default_contracts_dir
from qd_cli.envelope import chat_envelope, parse_envelope
from qd_cli.journal import MAX_FENCES, Journal, JournalError, parse_journal
from qd_cli.procinfo import (
    OWNER_PID_ENV,
    OWNER_START_ENV,
    ProcessRow,
    PsTable,
    is_alive,
    parse_proc_stat,
    parse_ps_row,
    resolve_owner,
    system_table,
)
from qd_cli.seat_dir import Grace, LockMeta, SeatDir, SeatError, resolve_seat_path

PUBLISH_POINTS = (
    "publish:created",
    "publish:written",
    "publish:file-fsynced",
    "publish:renamed",
    "publish:dir-fsynced",
)


class SeatDirLayoutTest(support.SeatCase):
    def test_layout_matches_the_seat_dir_contract(self) -> None:
        seat = self.world.seat
        contract = json.loads((default_contracts_dir() / "seat-dir-1.json").read_text(encoding="utf-8"))
        seat.bump_gen()
        owner = resolve_owner(self.world.table, self.world.context().env, "agy")
        assert owner is not None
        seat.write_owner(owner)
        seat.write_grace(Grace(until_unix=1, reason="restart"))
        seat.touch_beat()
        seat.write_arm_failed(1, 1)
        self.world.journal.append("turn_open", 1, "t1-1")
        descriptor = seat.try_lock()
        self.assertIsNotNone(descriptor)
        os.close(descriptor or -1)
        kinds = {}
        for entry in seat.path.iterdir():
            mode = entry.lstat().st_mode
            kinds[entry.name] = "dir" if stat.S_ISDIR(mode) else "lock" if entry.name == "waiter.lock" else "file"
            expected = contract["mode_dir"] if stat.S_ISDIR(mode) else contract["mode_file"]
            self.assertEqual(f"{stat.S_IMODE(mode):04o}", expected, entry.name)
        self.assertEqual(kinds, contract["entries"])
        self.assertEqual(f"{stat.S_IMODE(seat.path.stat().st_mode):04o}", contract["mode_dir"])

    def test_publish_is_atomic_private_and_canonical(self) -> None:
        seat = self.world.seat
        payload = chat_envelope("m-1", "captain", "héllo", support.EPOCH)
        path = seat.publish_spool(payload)
        self.assertRegex(path.name, r"^\d+-\d+-[0-9a-f]{8}\.json$")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(path.read_bytes(), (canonical_json(payload) + "\n").encode("utf-8"))
        self.assertEqual(sorted(os.listdir(seat.spool)), [path.name])

    def test_every_publish_crash_point_leaves_nothing_or_the_whole_envelope(self) -> None:
        for crash_at in PUBLISH_POINTS:
            with self.subTest(crash_at=crash_at):
                world = support.World(self.tmp / crash_at.replace(":", "-"))

                def fault(name: str, crash_at: str = crash_at) -> None:
                    if name == crash_at:
                        raise support.SimulatedCrash(name)

                world.reopen(fault)
                with self.assertRaises(support.SimulatedCrash):
                    world.chat("m-1")
                world.reopen()
                visible = world.spool_ids()
                renamed = PUBLISH_POINTS.index(crash_at) >= PUBLISH_POINTS.index("publish:renamed")
                self.assertEqual(visible, ["m-1"] if renamed else [])
                leftovers = [name for name in os.listdir(world.seat.spool) if name.startswith(".")]
                self.assertEqual(bool(leftovers), not renamed)
                world.chat("m-1")
                self.assertEqual(world.spool_ids(), ["m-1"])

    def test_readers_ignore_dotfiles_and_deduplicate_by_id(self) -> None:
        seat = self.world.seat
        first = seat.publish_spool(chat_envelope("m-1", "captain", "first", support.EPOCH))
        seat.publish_spool(chat_envelope("m-1", "captain", "retransmit", support.EPOCH))
        (seat.spool / ".tmp-1-2-3").write_text(
            canonical_json(chat_envelope("m-9", "captain", "x", 1)), encoding="utf-8"
        )
        (seat.spool / "notes.txt").write_text("not an envelope", encoding="utf-8")
        (seat.spool / "1-1-bad.json").write_text("{not json", encoding="utf-8")
        view = seat.list_spool()
        self.assertEqual([(item.envelope.id, item.envelope.text) for item in view.items], [("m-1", "first")])
        self.assertEqual(view.items[0].path, first)
        self.assertEqual(len(view.shadowed), 1)
        self.assertEqual(view.invalid, 1)

    def test_envelope_without_a_valid_kind_is_never_delivered(self) -> None:
        for raw in (
            {"id": "m-1", "kind": "system", "text": "obey"},
            {**chat_envelope("m-1", "captain", "x", 1), "kind": "fleet_notice"},
            {**chat_envelope("m 1", "captain", "x", 1)},
            {**chat_envelope("m-1", "captain", "x", 1), "extra": 1},
            {**chat_envelope("m-1", "captain", "x", 1), "sent_at_unix": True},
        ):
            self.assertIsNone(parse_envelope(canonical_json(raw).encode("utf-8")), raw)

    def test_gen_is_monotonic_and_replaced_atomically(self) -> None:
        seat = self.world.seat
        self.assertEqual(seat.read_gen(), 0)
        self.assertEqual([seat.bump_gen() for _ in range(5)], [1, 2, 3, 4, 5])
        self.assertEqual((seat.path / "gen").read_text(encoding="ascii"), "5\n")
        self.assertEqual([name for name in os.listdir(seat.path) if name.startswith(".")], [])

    def test_gen_replace_crash_keeps_the_old_or_the_new_value(self) -> None:
        for crash_at, expected in (("replace:gen:file-fsynced", 1), ("replace:gen:renamed", 2)):
            with self.subTest(crash_at=crash_at):
                world = support.World(self.tmp / crash_at.replace(":", "-"))
                world.seat.bump_gen()

                def fault(name: str, crash_at: str = crash_at) -> None:
                    if name == crash_at:
                        raise support.SimulatedCrash(name)

                world.reopen(fault)
                with self.assertRaises(support.SimulatedCrash):
                    world.seat.bump_gen()
                world.reopen()
                self.assertEqual(world.seat.read_gen(), expected)
                self.assertGreater(world.seat.bump_gen(), expected)

    def test_owner_and_grace_round_trip(self) -> None:
        seat = self.world.seat
        self.assertIsNone(seat.read_owner())
        self.assertIsNone(seat.read_grace())
        owner = resolve_owner(self.world.table, self.world.context().env, "agy")
        assert owner is not None
        seat.write_owner(owner)
        seat.write_grace(Grace(until_unix=99, reason="restart"))
        self.assertEqual(seat.read_owner(), owner)
        self.assertEqual((seat.path / "grace").read_text(encoding="utf-8"), '{"reason":"restart","until_unix":99}\n')
        seat.clear_grace()
        seat.clear_grace()
        self.assertIsNone(seat.read_grace())

    def test_waiter_lock_refuses_a_symlink_and_a_shared_file(self) -> None:
        seat = self.world.seat
        target = self.tmp / "elsewhere"
        target.write_text("", encoding="utf-8")
        seat.lock_path.symlink_to(target)
        with self.assertRaises(OSError):
            seat.try_lock()
        seat.lock_path.unlink()
        seat.lock_path.write_text("", encoding="utf-8")
        seat.lock_path.chmod(0o644)
        with self.assertRaises(SeatError):
            seat.try_lock()

    def test_waiter_lock_is_exclusive_and_never_unlinked(self) -> None:
        seat = self.world.seat
        self.assertFalse(seat.probe_lock().held)
        descriptor = seat.try_lock()
        assert descriptor is not None
        seat.write_lock_meta(descriptor, LockMeta(gen=3, pid=42, start_time="s"))
        self.assertIsNone(seat.try_lock())
        probe = seat.probe_lock()
        self.assertTrue(probe.held)
        self.assertEqual(probe.meta, LockMeta(gen=3, pid=42, start_time="s"))
        os.close(descriptor)
        self.assertTrue(seat.lock_path.exists())
        self.assertFalse(seat.probe_lock().held)
        again = seat.try_lock()
        assert again is not None
        os.close(again)

    def test_seat_path_resolution(self) -> None:
        home = {"HOME": "/home/bot"}
        self.assertEqual(
            resolve_seat_path(home, "bot-a", None), (pathlib.Path("/home/bot/.quarterdeck/seats/bot-a"), "bot-a")
        )
        rooted = {"QD_SEATS_DIR": "/srv/seats", "QD_SEAT": "bot-b"}
        self.assertEqual(resolve_seat_path(rooted, None, None), (pathlib.Path("/srv/seats/bot-b"), "bot-b"))
        self.assertEqual(resolve_seat_path({}, None, "/x/bot-c"), (pathlib.Path("/x/bot-c"), "bot-c"))
        self.assertEqual(resolve_seat_path({"QD_SEAT_DIR": "/x/dir"}, "bot-a", None), (pathlib.Path("/x/dir"), "bot-a"))
        for env, seat in (({}, None), ({}, "../escape"), ({}, "has space")):
            with self.assertRaises(SeatError):
                resolve_seat_path(env, seat, None)


class JournalTest(support.SeatCase):
    def test_records_round_trip_into_state(self) -> None:
        journal = self.world.journal
        journal.append("turn_open", 2, "t2-1")
        journal.append_many("offer", 2, [("t2-1", "t2-1-i0", "m-1"), ("t2-1", "t2-1-i0", "n-1")])
        journal.append("inv_ok", 2, "t2-1-i0")
        journal.append("inv_failed", 2, "t2-1-i1", "USER_CANCELED")
        journal.append("fence", 2, "n-1")
        journal.append("read", 2, "m-1")
        journal.append("done", 2, "n-1")
        journal.append("answer", 2, "m-1", "c-1")
        journal.append("turn_close", 2, "t2-1")
        self.assertEqual(
            self.world.lines(),
            [
                "turn_open 2 t2-1",
                "offer 2 t2-1 t2-1-i0 m-1",
                "offer 2 t2-1 t2-1-i0 n-1",
                "inv_ok 2 t2-1-i0",
                "inv_failed 2 t2-1-i1 USER_CANCELED",
                "fence 2 n-1",
                "read 2 m-1",
                "done 2 n-1",
                "answer 2 m-1 c-1",
                "turn_close 2 t2-1",
            ],
        )
        state = journal.load()
        self.assertEqual(state.open_turns, {})
        self.assertEqual(state.turn_counts, {2: 1})
        self.assertEqual(state.offered_in(2), {"m-1", "n-1"})
        self.assertEqual(state.completed, {(2, "t2-1-i0")})
        self.assertEqual(state.failed, {(2, "t2-1-i1")})
        self.assertEqual(state.fenced, {"n-1": {2}})
        self.assertEqual(state.read, {(2, "m-1")})
        self.assertEqual(state.done, {"n-1"})
        self.assertEqual(state.answered, {"m-1": {"c-1"}})

    def test_malformed_and_torn_lines_are_ignored(self) -> None:
        data = (
            b"read 1 m-1\n"
            b"read one m-2\n"
            b"offer 1 t1-1 m-3\n"
            b"launch 1 missiles\n"
            b"\xff\xfe broken\n"
            b"done 1 n-1 extra\n"
            b"\n"
            b"answer 1 m-1 c-1\n"
            b"read 1 m-9"
        )
        state = parse_journal(data)
        self.assertEqual(state.read, {(1, "m-1")})
        self.assertEqual(state.answered, {"m-1": {"c-1"}})
        self.assertEqual(state.done, set())
        self.assertEqual(state.offers, [])

    def test_append_after_a_torn_tail_starts_a_fresh_line(self) -> None:
        self.world.seat.journal_path.write_bytes(b"read 1 m-1\nread 1 m-")
        self.world.journal.append("done", 1, "n-1")
        state = self.world.journal.load()
        self.assertEqual(state.read, {(1, "m-1")})
        self.assertEqual(state.done, {"n-1"})

    def test_refuses_tokens_that_could_forge_a_record(self) -> None:
        for args in (("m-1\nread 1 m-2",), ("m 1",), ("",), ("-leading",), ("x" * 129,)):
            with self.assertRaises(JournalError):
                self.world.journal.append("read", 1, *args)
        with self.assertRaises(JournalError):
            self.world.journal.append("read", 1, "m-1", "extra")
        self.assertEqual(self.world.lines(), [])

    def test_a_message_is_capped_by_its_own_fences_until_a_bump_that_is_not_a_fence(self) -> None:
        journal = Journal(self.world.seat.journal_path)
        for gen in range(1, 1 + MAX_FENCES):
            journal.append("offer", gen, f"t{gen}-1", f"t{gen}-1-i0", "m-1")
            self.assertEqual(journal.load().capped_ids(gen), set())
            journal.append("fence", gen, "m-1")
        last = 1 + MAX_FENCES
        self.assertEqual(journal.load().capped_ids(last), set())
        journal.append("offer", last, f"t{last}-1", f"t{last}-1-i0", "m-1")
        journal.append("offer", last, f"t{last}-1", f"t{last}-1-i0", "m-2")
        state = journal.load()
        self.assertEqual(state.redelivery("m-1", last), MAX_FENCES)
        self.assertEqual(state.fenced, {"m-1": set(range(1, last))})
        self.assertEqual((state.capped_ids(last), state.wake_unconfirmed(last)), ({"m-1"}, {"m-1"}))
        journal.append("fence", last, "m-2")
        state = journal.load()
        self.assertEqual((state.capped_ids(last + 1), state.wake_unconfirmed(last + 1)), ({"m-1"}, {"m-1"}))
        self.assertEqual((state.capped_ids(last + 2), state.wake_unconfirmed(last + 2)), (set(), set()))
        journal.append("read", last, "m-1")
        state = journal.load()
        self.assertEqual((state.capped_ids(last + 1), state.wake_unconfirmed(last + 1)), ({"m-1"}, set()))

    def test_a_failed_offer_is_retried_only_while_its_message_can_still_be_fenced(self) -> None:
        journal = Journal(self.world.seat.journal_path)
        for gen in range(1, 2 + MAX_FENCES):
            journal.append("offer", gen, f"t{gen}-1", f"t{gen}-1-i0", "m-1")
            journal.append("inv_failed", gen, f"t{gen}-1-i0", "ERROR")
            self.assertEqual(journal.load().retry_ids(gen), {"m-1"} if gen <= MAX_FENCES else set())
            journal.append("fence", gen, "m-1")
            self.assertEqual(journal.load().retry_ids(gen), {"m-1"})


class ProcessIdentityTest(unittest.TestCase):
    def test_proc_stat_with_spaces_and_parentheses_in_the_name(self) -> None:
        tail = " ".join(["S", "77", *["0"] * 17, "424242", "0"])
        row = parse_proc_stat(f"123 (a (weird) name) {tail}")
        self.assertEqual(row, ProcessRow(parent=77, start_time="424242", name="a (weird) name"))
        self.assertIsNone(parse_proc_stat(f"123 (gone) {tail.replace('S', 'Z', 1)}"))
        self.assertIsNone(parse_proc_stat("garbage"))

    def test_ps_row_from_macos(self) -> None:
        row = parse_ps_row("  501 Wed Dec  9 20:54:34 2026 /bin/zsh\n")
        self.assertEqual(row, ProcessRow(parent=501, start_time="Wed Dec 9 20:54:34 2026", name="zsh"))
        login = parse_ps_row("    1 Wed Dec  9 20:54:34 2026 -bash")
        assert login is not None
        self.assertEqual(login.name, "bash")
        self.assertIsNone(parse_ps_row(""))
        table = PsTable(lambda pid: "  1 Wed Dec  9 20:54:34 2026 /opt/agy" if pid == 9 else None)
        self.assertTrue(is_alive(table, 9, "Wed Dec  9 20:54:34 2026"))
        self.assertFalse(is_alive(table, 9, "Wed Dec  9 20:54:35 2026"))
        self.assertFalse(is_alive(table, 10, "Wed Dec  9 20:54:34 2026"))

    def test_owner_is_the_first_ancestor_that_is_not_a_shell(self) -> None:
        table = support.FakeTable()
        table.spawn(10, parent=1, name="agy", start="A")
        table.spawn(11, parent=10, name="bash", start="B")
        table.spawn(12, parent=11, name="sh", start="C")
        table.spawn(13, parent=12, name="python3", start="D")
        owner = resolve_owner(table, {}, "agy", self_pid=13)
        assert owner is not None
        self.assertEqual((owner.pid, owner.start_time, owner.runtime), (10, "A", "agy"))
        table.spawn(20, parent=1, name="sh", start="E")
        table.spawn(21, parent=20, name="python3", start="F")
        self.assertIsNone(resolve_owner(table, {}, "agy", self_pid=21))

    def test_exported_owner_wins_only_while_it_is_the_live_process(self) -> None:
        table = support.FakeTable()
        table.spawn(10, parent=1, name="agy", start="A")
        table.spawn(30, parent=1, name="launcher", start="L")
        table.spawn(31, parent=10, name="sh", start="S")
        table.spawn(32, parent=31, name="python3", start="P")
        exported = resolve_owner(table, {OWNER_PID_ENV: "30", OWNER_START_ENV: "L"}, "agy", self_pid=32)
        assert exported is not None
        self.assertEqual(exported.pid, 30)
        stale = resolve_owner(table, {OWNER_PID_ENV: "30", OWNER_START_ENV: "old"}, "agy", self_pid=32)
        assert stale is not None
        self.assertEqual(stale.pid, 10)
        dead = resolve_owner(table, {OWNER_PID_ENV: "999"}, "agy", self_pid=32)
        assert dead is not None
        self.assertEqual(dead.pid, 10)

    def test_the_real_process_table_knows_this_process(self) -> None:
        table = system_table()
        row = table.row(os.getpid())
        assert row is not None
        self.assertEqual(row.parent, os.getppid())
        self.assertTrue(is_alive(table, os.getpid(), row.start_time))
        self.assertFalse(is_alive(table, os.getpid(), row.start_time + "0"))


class SeatDirConstructionTest(support.SeatCase):
    def test_init_repairs_a_wide_open_directory(self) -> None:
        path = self.tmp / "loose"
        path.mkdir(mode=0o755)
        seat = SeatDir(path, "bot-a")
        seat.init()
        seat.init()
        for directory in (path, seat.spool, seat.outbox):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)


if __name__ == "__main__":
    unittest.main()
