import unittest
from datetime import datetime
from itertools import permutations

from test_commander_quiet import BASE_TIME, HOUR, MailGate, build, mid, quiet, stamp, talk, watch

THREAD = (("c", "first", 0), ("b", "answer", 10), ("c", "second", 20), ("c", "third", 30))


class QuietOrderTests(unittest.TestCase):
    def test_shuffled_mail_schedules_only_the_unanswered_commander_and_signals_clear(self):
        env = build(self, commanders=("bot-b", "bot-c"))
        talk(env, ("c", "later", 24), ("c", "old", 0), ("c", "start", 12), ("b", "reply", 5))
        talk(env, ("b", "answered", 9), ("c", "question", 2), bot="bot-c")
        env.wall.now = BASE_TIME + 25 * 60
        gate = MailGate()
        updates = watch(env, gate)
        self.assertTrue(updates.check_once())
        due = env.service.quiet_due()
        self.assertEqual(due, BASE_TIME + 12 * 60 + 3600)
        before = {row["bot"]["id"]: row["rev"] for row in env.rows()}
        gate.changed = False
        env.wall.now = due - 1
        self.assertFalse(updates.check_once())
        self.assertTrue(all("quiet" not in row for row in env.rows()))
        cursor = updates.version
        env.wall.now = due
        self.assertTrue(updates.check_once())
        self.assertIn('"chats":true', next(updates.events(after=cursor)))
        rows = {row["bot"]["id"]: row for row in env.rows()}
        self.assertEqual(rows["bot-b"]["quiet"], {"since": stamp(12)})
        self.assertEqual(datetime.fromisoformat(rows["bot-b"]["quiet"]["since"]).timestamp() + 3600, due)
        self.assertNotEqual(rows["bot-b"]["rev"], before["bot-b"])
        self.assertNotIn("quiet", rows["bot-c"])
        self.assertEqual(rows["bot-c"]["rev"], before["bot-c"])
        cursor = updates.version
        talk(env, ("b", "back", 73))
        env.wall.now = BASE_TIME + 73 * 60
        gate.changed = True
        self.assertTrue(updates.check_once())
        self.assertIn('"chats":true', next(updates.events(after=cursor)))
        self.assertNotIn("quiet", env.row("bot-b"))
        self.assertNotEqual(env.row("bot-b")["rev"], rows["bot-b"]["rev"])
        self.assertEqual(env.row("bot-c")["rev"], before["bot-c"])
        self.assertIsNone(env.service.quiet_due())

    def test_a_captain_message_kept_behind_a_later_reply_is_still_answered(self):
        env = talk(build(self), ("b", "reply", 10))
        env.service.keep_sent(mid("sent"), "bot-b", "text sent", "client-sent", False, stamp(0))
        self.assertEqual({message["id"] for message in env.thread()["messages"]}, {mid("reply"), mid("sent")})
        env.wall.now = BASE_TIME + 30 * 60
        self.assertIsNone(env.service.quiet_due())
        env.wall.now = BASE_TIME + HOUR
        self.assertIsNone(quiet(env))
        env.wall.now = BASE_TIME + 2 * HOUR
        self.assertIsNone(quiet(env))
        self.assertIsNone(env.service.quiet_due())

    def test_every_list_order_of_a_thread_gives_the_field_and_the_due_time_of_time_order(self):
        ordered = talk(build(self), *THREAD)
        ordered.wall.now = BASE_TIME + 30 * 60
        due = ordered.service.quiet_due()
        self.assertEqual(due, BASE_TIME + 20 * 60 + HOUR)
        self.assertIsNone(quiet(ordered))
        ordered.wall.now = due
        self.assertEqual(quiet(ordered), {"since": stamp(20)})
        for script in permutations(THREAD):
            with self.subTest(script=[name for _, name, _ in script]):
                shuffled = talk(build(self), *script)
                shuffled.wall.now = BASE_TIME + 30 * 60
                self.assertEqual(shuffled.service.quiet_due(), due)
                self.assertIsNone(quiet(shuffled))
                shuffled.wall.now = due
                self.assertEqual(quiet(shuffled), quiet(ordered))
                self.assertIsNone(shuffled.service.quiet_due())
