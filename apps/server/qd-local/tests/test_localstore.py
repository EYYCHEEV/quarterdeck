import sqlite3
import stat
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from localstore import Draft, KeyConflictError, LocalStore, Seat, UnknownAnswerError

import support

TABLES = {
    "seats",
    "seat_tokens",
    "messages",
    "cards",
    "blobs",
    "blob_grants",
    "stream_events",
    "preferences",
    "kv",
}
COLUMNS = {
    "seats": (
        "seat_id",
        "name",
        "kind",
        "cli_kind",
        "push_tier",
        "fleet_ledger_id",
        "created_at",
    ),
    "seat_tokens": ("seat_id", "token_sha256", "created_at"),
    "messages": (
        "id",
        "seat_id",
        "sender",
        "text",
        "quote_json",
        "attachments_json",
        "answers_json",
        "forwarded_from_json",
        "client_id",
        "gen",
        "sent_at",
        "delivered_at",
        "read_at",
    ),
    "cards": (
        "global_card_id",
        "origin_kind",
        "ledger_id",
        "epoch",
        "raw_card_id",
        "ask_id",
        "rev",
        "payload_json",
        "state",
        "updated_at",
    ),
    "blobs": ("sha256", "mime", "size_bytes", "path", "created_at"),
    "blob_grants": ("realm", "sha256", "created_at"),
    "stream_events": ("seq", "boot_epoch", "kind", "entity_id", "created_at"),
    "preferences": ("key", "value_json", "updated_at"),
}


class StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = support.Home()
        self.addCleanup(self.home.close)
        self.home.register("bot-a")
        self.store = self.home.store

    def _send(self, client_id: str, seat_id: str = "bot-a") -> str:
        draft = Draft(seat_id, "captain", f"text {client_id}", client_id)
        return self.store.add_message(draft)[0].id


class FileTest(StoreCase):
    def _peek(self) -> sqlite3.Connection:
        peek = sqlite3.connect(self.store.path)
        self.addCleanup(peek.close)
        return peek

    def test_the_database_file_is_private(self) -> None:
        self.assertEqual(stat.S_IMODE(self.store.path.stat().st_mode), 0o600)
        for suffix in ("-wal", "-shm"):
            beside = self.store.path.with_name(self.store.path.name + suffix)
            if beside.exists():
                self.assertEqual(stat.S_IMODE(beside.stat().st_mode), 0o600)

    def test_a_wider_database_file_is_narrowed_on_open(self) -> None:
        self.store.path.chmod(0o644)
        self.home.reopen()
        self.assertEqual(stat.S_IMODE(self.home.store.path.stat().st_mode), 0o600)

    def test_the_journal_is_wal_and_sync_is_full(self) -> None:
        database = self.store._db
        self.assertEqual(database.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(database.execute("PRAGMA synchronous").fetchone()[0], 2)
        self.assertEqual(database.execute("PRAGMA foreign_keys").fetchone()[0], 1)

    def test_every_table_is_strict_and_has_the_agreed_columns(self) -> None:
        rows = self._peek().execute("PRAGMA table_list").fetchall()
        tables = {row[1]: row for row in rows if not row[1].startswith("sqlite_")}
        self.assertEqual(set(tables), TABLES)
        for name, row in tables.items():
            self.assertEqual(row[5], 1, name)
        for name, wanted in COLUMNS.items():
            listed = self._peek().execute(f"PRAGMA table_info({name})").fetchall()
            self.assertEqual(tuple(row[1] for row in listed), wanted)

    def test_a_strict_table_refuses_a_wrong_type(self) -> None:
        with self.assertRaises(sqlite3.IntegrityError):
            self._peek().execute("INSERT INTO preferences(key, value_json, updated_at) VALUES('k', '1', 'later')")

    def test_the_boot_epoch_counts_every_start(self) -> None:
        first = self.store.boot_epoch
        self.home.reopen()
        self.assertEqual(self.home.store.boot_epoch, first + 1)

    def test_a_database_made_before_seat_tokens_still_opens_and_keeps_its_seats(self) -> None:
        self._send("c1")
        self.store._db.execute("DROP TABLE seat_tokens")
        self.home.reopen()
        store = self.home.store
        self.assertEqual([seat.seat_id for seat in store.seats()], ["bot-a"])
        self.assertEqual(len(store.page("bot-a", limit=50)[0]), 1)
        self.assertEqual((store.seat_token("bot-a"), store.seat_token("bot-b")), ("", None))


class SeatTokenTest(StoreCase):
    def test_a_seat_takes_one_token_hash_and_a_second_changes_nothing(self) -> None:
        seat = Seat("bot-b", "Bot B", "plain", "omp", "A", None, 0)
        self.assertTrue(self.store.upsert_seat(seat, "a" * 64))
        self.assertEqual(self.store.seat_token("bot-b"), "a" * 64)
        before = self.store.newest_seq()
        renamed = Seat("bot-b", "Bot Bee", "plain", "omp", "C", None, 0)
        self.assertFalse(self.store.upsert_seat(renamed, "b" * 64))
        self.assertEqual(self.store.seat_token("bot-b"), "a" * 64)
        self.assertEqual(self.store.newest_seq(), before)
        kept = self.store.seat("bot-b")
        self.assertIsNotNone(kept)
        if kept is not None:
            self.assertEqual((kept.name, kept.push_tier), ("Bot B", "A"))
        self.assertTrue(self.store.upsert_seat(renamed))
        self.assertEqual(self.store.seat_token("bot-b"), "a" * 64)

    def test_the_token_hash_survives_a_reopen(self) -> None:
        held = self.store.seat_token("bot-a")
        self.assertRegex(held or "", "^[0-9a-f]{64}$")
        self.home.reopen()
        self.assertEqual(self.home.store.seat_token("bot-a"), held)


class MessageTest(StoreCase):
    def test_one_message_per_seat_sender_and_client_id(self) -> None:
        draft = Draft("bot-a", "captain", "hello", "c1")
        first, fresh = self.store.add_message(draft)
        again, repeated = self.store.add_message(draft)
        self.assertEqual((fresh, repeated), (True, False))
        self.assertEqual((again.id, again.text), (first.id, "hello"))
        self.assertEqual(len(self.store.page("bot-a", limit=50)[0]), 1)

    def test_a_held_client_id_with_another_payload_is_a_conflict_that_stores_nothing(self) -> None:
        sent = self._send("c1")
        quote = {"id": sent, "from": "captain", "at": "2027-01-15T08:00:00Z", "text": "text"}
        origin = {"seatId": "bot-b", "messageId": "m1", "from": "bot", "at": "2027-01-15T08:00:00Z", "textSha256": "0"}
        file = {"sha256": "a" * 64, "mime": "text/plain", "size": 1, "name": "a.txt"}
        held = Draft("bot-a", "bot", "done", "r1", quote=quote, attachments=[file], answers=[sent])
        first = self.store.add_message(held)[0]
        before = self.store.newest_seq()
        same = replace(held, quote=dict(quote), attachments=[dict(file)], answers=[sent, sent], gen=7)
        self.assertEqual(self.store.add_message(same), (first, False))
        changes: tuple[dict[str, Any], ...] = (
            {"text": "done again"},
            {"quote": None},
            {"quote": {**quote, "text": "tex"}},
            {"attachments": []},
            {"attachments": [{**file, "name": "b.txt"}]},
            {"answers": []},
            {"forwarded_from": origin},
        )
        for change in changes:
            with self.subTest(change=change), self.assertRaises(KeyConflictError):
                self.store.add_message(replace(held, **change))
        self.assertEqual(self.store.newest_seq(), before)
        self.assertEqual([item.id for item in self.store.page("bot-a", limit=50)[0]], [sent, first.id])
        self.assertEqual(self.store.message(first.id), first)

    def test_an_answer_to_anything_but_a_captain_message_of_the_seat_stores_nothing(self) -> None:
        self.home.register("bot-b")
        mine, theirs = self._send("c1"), self._send("c1", "bot-b")
        own = self.store.add_message(Draft("bot-a", "bot", "noted", "r0"))[0].id
        before = self.store.newest_seq()
        for number, named in enumerate(([theirs], [own], ["missing"], [mine, "missing"])):
            draft = Draft("bot-a", "bot", "done", f"r{number + 1}", answers=named)
            with self.subTest(named=named), self.assertRaises(UnknownAnswerError):
                self.store.add_message(draft)
        self.assertEqual(self.store.newest_seq(), before)
        self.assertEqual(len(self.store.page("bot-a", limit=50)[0]), 2)
        mark = self.store.message(mine)
        self.assertIsNotNone(mark)
        if mark is not None:
            self.assertIsNone(mark.read_at)

    def test_the_table_itself_refuses_a_second_row(self) -> None:
        self._send("c1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store._db.execute(
                "INSERT INTO messages(id, seat_id, sender, text, attachments_json, "
                "answers_json, client_id, gen, sent_at) "
                "VALUES('other', 'bot-a', 'captain', 'x', '[]', '[]', 'c1', 0, 1)"
            )

    def test_the_same_client_id_is_free_for_another_seat_or_sender(self) -> None:
        self.home.register("bot-b")
        first = self._send("c1")
        other_seat = self._send("c1", "bot-b")
        bot, fresh = self.store.add_message(Draft("bot-a", "bot", "reply", "c1"))
        self.assertTrue(fresh)
        self.assertEqual(len({first, other_seat, bot.id}), 3)

    def test_a_page_holds_fifty_and_says_when_older_ones_exist(self) -> None:
        sent = [self._send(f"c{number}") for number in range(60)]
        page, older = self.store.page("bot-a", limit=50)
        self.assertEqual(([item.id for item in page], older), (sent[10:], True))
        first = page[0].rowid
        page, older = self.store.page("bot-a", before=first, limit=50)
        self.assertEqual(([item.id for item in page], older), (sent[:10], False))
        page, _ = self.store.page("bot-a", after=first, limit=50)
        self.assertEqual([item.id for item in page], sent[11:])


class ReceiptTest(StoreCase):
    def _marks(self, message_id: str) -> tuple[int | None, int | None]:
        message = self.store.message(message_id)
        if message is None:
            raise AssertionError(message_id)
        return message.delivered_at, message.read_at

    def test_reading_the_fifth_message_leaves_the_fourth_unread(self) -> None:
        sent = [self._send(f"c{number}") for number in range(5)]
        self.assertTrue(self.store.mark("bot-a", sent[4], "read", 1_800_000_000))
        for earlier in sent[:4]:
            self.assertEqual(self._marks(earlier), (None, None))
        self.assertEqual(self._marks(sent[4]), (1_800_000_000, 1_800_000_000))
        unread = [item.id for item in self.store.inbox("bot-a")]
        self.assertEqual(unread, sent[:4])

    def test_receipts_are_set_once_and_never_move(self) -> None:
        sent = self._send("c1")
        self.home.clock.advance(100)
        now = int(self.home.clock())
        self.assertTrue(self.store.mark("bot-a", sent, "delivered", now - 50))
        self.assertTrue(self.store.mark("bot-a", sent, "delivered", now - 10))
        self.assertEqual(self._marks(sent), (now - 50, None))
        self.assertTrue(self.store.mark("bot-a", sent, "read", now - 20))
        self.assertTrue(self.store.mark("bot-a", sent, "read", now))
        self.assertTrue(self.store.mark("bot-a", sent, "delivered", now))
        self.assertEqual(self._marks(sent), (now - 50, now - 20))

    def test_a_read_receipt_also_sets_delivered(self) -> None:
        sent = self._send("c1")
        self.store.mark("bot-a", sent, "read", int(self.home.clock()))
        delivered, read = self._marks(sent)
        self.assertEqual(delivered, read)
        self.assertIsNotNone(delivered)

    def test_a_receipt_time_is_kept_between_sent_and_now(self) -> None:
        early, late = self._send("c1"), self._send("c2")
        now = int(self.home.clock())
        self.store.mark("bot-a", early, "delivered", now - 500)
        self.store.mark("bot-a", late, "read", now + 500)
        self.assertEqual(self._marks(early), (now, None))
        self.assertEqual(self._marks(late), (now, now))

    def test_a_receipt_for_another_seat_or_a_bot_message_is_not_addressed(self) -> None:
        self.home.register("bot-b")
        sent = self._send("c1")
        bot = self.store.add_message(Draft("bot-a", "bot", "reply", "r1"))[0]
        now = int(self.home.clock())
        self.assertFalse(self.store.mark("bot-b", sent, "read", now))
        self.assertFalse(self.store.mark("bot-a", bot.id, "read", now))
        self.assertFalse(self.store.mark("bot-a", "missing", "read", now))
        self.assertEqual(self._marks(sent), (None, None))

    def test_a_repeated_receipt_adds_no_stream_event(self) -> None:
        sent = self._send("c1")
        now = int(self.home.clock())
        self.store.mark("bot-a", sent, "delivered", now)
        before = self.store.newest_seq()
        self.store.mark("bot-a", sent, "delivered", now)
        self.assertEqual(self.store.newest_seq(), before)
        self.store.mark("bot-a", sent, "read", now)
        self.assertEqual(self.store.newest_seq(), before + 1)


class ReopenTest(unittest.TestCase):
    def test_messages_and_receipts_survive_a_reopen(self) -> None:
        home = support.Home()
        self.addCleanup(home.close)
        home.register("bot-a")
        sent = home.store.add_message(Draft("bot-a", "captain", "hello", "c1"))[0]
        home.store.mark("bot-a", sent.id, "delivered", int(home.clock()))
        home.reopen()
        kept = home.store.message(sent.id)
        self.assertIsNotNone(kept)
        self.assertIsInstance(home.store, LocalStore)
        if kept is not None:
            self.assertEqual((kept.text, kept.delivered_at), ("hello", int(home.clock())))


if __name__ == "__main__":
    unittest.main()
