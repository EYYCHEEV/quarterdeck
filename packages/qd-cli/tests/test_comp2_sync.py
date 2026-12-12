import contextlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path[:0] = [str(pathlib.Path(__file__).resolve().parent), str(pathlib.Path(__file__).resolve().parents[1])]

from comp2_support import NOW, SEAT, Ran, SeatCase, chat

import support
from qd_cli import cli
from qd_cli.envelope import KIND_RECEIPT, KIND_REPLY
from qd_cli.receipts import SyncResult, sync
from qd_cli.reply import mark_read
from qd_cli.reply_cmd import ReplyRequest, reply
from qd_cli.sendq import flush_turn

HOME_SERVERS = pathlib.Path(__file__).resolve().parent / "home_servers.py"
HOME_PATIENCE_S = 60.0
BLOCKED_S = 0.2


def receipt(state: str, msg_id: str) -> dict[str, object]:
    return {
        "at_unix": NOW,
        "format": "chat-receipt/1",
        "gen": 0,
        "id": f"receipt-{state}-{msg_id}",
        "kind": "receipt",
        "msg_id": msg_id,
        "seat_id": SEAT,
        "state": state,
    }


class SyncCase(SeatCase):
    def sync(self) -> SyncResult:
        return sync(self.seat, self.journal, self.home, NOW)

    def seat_sync(self, home_set: bool = True) -> Ran:
        out = io.StringIO()
        argv = ["seat", "sync", "--seat", SEAT, "--seat-dir", str(self.seat.path)]
        home = mock.patch.object(cli, "home_of", return_value=self.home) if home_set else contextlib.nullcontext()
        with home, mock.patch.dict(os.environ, {"HOME": str(self.tmp)}, clear=True), contextlib.redirect_stdout(out):
            code = cli.main(argv)
        return Ran(code=code, out=json.loads(out.getvalue()), err="")

    def read(self, msg_id: str) -> None:
        mark_read(self.seat, self.journal, [msg_id], NOW)

    def say(self, to: str, client_id: str) -> None:
        reply(self.seat, self.journal, self.home, ReplyRequest(body="On it.", to=(to,), client_id=client_id), NOW)


class PullTest(SyncCase):
    def test_a_new_chat_is_spooled_once_and_marked_delivered_once(self) -> None:
        self.home.inbound = [chat("m1"), chat("m2")]
        first = self.sync()
        self.assertEqual((first.pulled, first.spooled, first.reachable), (True, ("m1", "m2"), True))
        self.assertEqual((self.spool_ids(), self.owed()), (["m1", "m2"], ["m1", "m2"]))
        self.assertEqual(
            (self.home.sent, self.outbox()), ([receipt("delivered", "m1"), receipt("delivered", "m2")], [])
        )
        second = self.sync()
        self.assertEqual((second.spooled, len(self.home.sent), len(self.names(self.seat.spool))), ((), 2, 2))

    def test_a_chat_that_already_waits_in_the_spool_is_not_marked_delivered_again(self) -> None:
        self.deliver(chat("m0"))
        self.home.inbound = [chat("m0"), chat("m1")]
        self.assertEqual(self.sync().spooled, ("m1",))
        self.assertEqual(self.home.sent, [receipt("delivered", "m1")])

    def test_an_answered_chat_the_home_still_lists_is_not_spooled_again(self) -> None:
        self.home.inbound = [chat("m1")]
        self.sync()
        self.say("m1", "c1")
        self.assertEqual((self.sync().spooled, self.spool_ids(), self.owed()), ((), [], []))

    def test_the_pull_does_not_wait_for_a_delivery_pass_that_holds_the_turn(self) -> None:
        self.home.inbound = [chat("m1")]
        finished: list[SyncResult] = []
        worker = threading.Thread(target=lambda: finished.append(self.sync()))
        with flush_turn(self.seat):
            worker.start()
            worker.join(BLOCKED_S)
            self.assertEqual((worker.is_alive(), self.spool_ids(), self.home.sent), (True, ["m1"], []))
        worker.join(HOME_PATIENCE_S)
        self.assertEqual((finished[0].spooled, self.home.sent), (("m1",), [receipt("delivered", "m1")]))


class SendTest(SyncCase):
    def test_read_receipts_and_queued_replies_go_out_in_the_same_pass(self) -> None:
        self.home.inbound = [chat("m1")]
        self.sync()
        self.home.failing = {KIND_RECEIPT, KIND_REPLY}
        self.read("m1")
        self.say("m1", "c1")
        self.assertEqual(
            (self.outbox(), len(self.queued(KIND_REPLY)), self.owed()), ([receipt("read", "m1")], 1, ["m1"])
        )
        self.home.failing = set()
        ran = self.seat_sync()
        self.assertEqual(ran.code, 0)
        self.assertEqual(ran.out["outbox"], {"pending": 0, "reachable": True, "refused": [], "sent": ["reply-c1"]})
        self.assertEqual([item["id"] for item in self.home.sent[1:]], ["receipt-read-m1", "reply-c1"])
        self.assertEqual((self.outbox(), self.queued(), self.owed()), ([], [], []))

    def test_a_home_that_does_not_answer_keeps_everything_and_exits_one(self) -> None:
        self.deliver(chat("m1"))
        self.read("m1")
        self.home.down = True
        ran = self.seat_sync()
        self.assertEqual((ran.code, ran.out["pulled"], ran.out["spooled"]), (1, False, []))
        self.assertEqual((ran.out["outbox"]["reachable"], ran.out["outbox"]["pending"]), (False, 1))
        self.assertEqual((self.outbox(), self.home.sent), ([receipt("read", "m1")], []))

    def test_a_failed_pull_exits_one_and_still_sends_what_waits(self) -> None:
        self.deliver(chat("m1"))
        self.read("m1")
        self.home.failing = {"fetch"}
        ran = self.seat_sync()
        self.assertEqual((ran.code, ran.out["pulled"], ran.out["outbox"]["reachable"]), (1, False, True))
        self.assertEqual((self.home.sent, self.outbox()), ([receipt("read", "m1")], []))

    def test_an_item_the_home_keeps_for_later_does_not_hold_back_the_pull(self) -> None:
        self.deliver(chat("m0"))
        self.read("m0")
        self.home.deferring = {"receipt-read-m0"}
        self.home.inbound = [chat("m1")]
        ran = self.seat_sync()
        self.assertEqual((ran.code, ran.out["pulled"], ran.out["spooled"]), (0, True, ["m1"]))
        self.assertEqual((ran.out["outbox"]["reachable"], ran.out["outbox"]["pending"]), (True, 1))
        self.assertEqual([item["id"] for item in self.home.sent], ["receipt-delivered-m1"])
        self.assertEqual(self.outbox(), [receipt("read", "m0")])

    def test_a_seat_with_no_home_store_exits_one_and_keeps_what_waits(self) -> None:
        self.deliver(chat("m1"))
        self.read("m1")
        ran = self.seat_sync(home_set=False)
        self.assertEqual((ran.code, ran.out["pulled"], self.outbox()), (1, False, [receipt("read", "m1")]))


class HomeProcess:
    def __init__(self, kind: str, root: pathlib.Path) -> None:
        self.log = root / f"{kind}-home.log"
        with self.log.open("wb") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-B", str(HOME_SERVERS), kind, str(root)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=log,
                text=True,
            )
        self.environment: dict[str, str] = self.answer()["env"]

    def answer(self) -> dict[str, object]:
        assert self.process.stdout is not None
        line = self.process.stdout.readline()
        if not line:
            raise AssertionError(f"the home store stopped: {self.log.read_text(encoding='utf-8', errors='replace')}")
        return dict(json.loads(line))

    def ask(self, **request: str) -> dict[str, object]:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(request) + "\n")
        self.process.stdin.flush()
        return self.answer()

    def close(self) -> None:
        assert self.process.stdin is not None
        assert self.process.stdout is not None
        self.process.stdin.close()
        self.process.wait(HOME_PATIENCE_S)
        self.process.stdout.close()


class RealHomeFlow:
    kind = ""

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="qd-sync-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = HomeProcess(self.kind, self.tmp)
        self.addCleanup(self.home.close)
        self.seat_dir = self.tmp / "seats" / SEAT

    def qd(self, *args: str) -> Ran:
        ran = subprocess.run(
            [sys.executable, "-B", str(support.QD), *args, "--seat", SEAT, "--seat-dir", str(self.seat_dir)],
            env={"HOME": str(self.tmp), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), **self.home.environment},
            capture_output=True,
            text=True,
            timeout=HOME_PATIENCE_S,
            check=False,
        )
        return Ran(code=ran.returncode, out=json.loads(ran.stdout) if ran.stdout else {}, err=ran.stderr)

    def thread(self, sender: str) -> list[dict[str, object]]:
        return [message for message in self.home.ask(do="thread")["messages"] if message["from"] == sender]

    def states(self) -> dict[object, object]:
        return {message["id"]: message["state"] for message in self.thread("captain")}

    def answers(self) -> list[tuple[object, object]]:
        return [(message["text"], message["answers"]) for message in self.thread("bot")]

    def test_captain_chat_is_pulled_delivered_read_and_answered_once(self) -> None:
        msg_id = str(self.home.ask(do="say", text="Check the door file.", client_id="captain-1")["id"])
        self.assertEqual(self.states(), {msg_id: "sent"})

        first = self.qd("seat", "sync")
        self.assertEqual((first.code, first.out["pulled"], first.out["spooled"]), (0, True, [msg_id]), first.err)
        self.assertEqual((self.states(), self.qd("owed").out), ({msg_id: "delivered"}, {"owed": [msg_id]}))
        again = self.qd("seat", "sync")
        self.assertEqual((again.code, again.out["spooled"], self.states()), (0, [], {msg_id: "delivered"}))

        self.home.ask(do="away")
        self.assertEqual(self.qd("read", msg_id).out, {"flushed": False, "missing": [], "read": [msg_id]})
        replied = self.qd("reply", "On it.", "--to", msg_id, "--client-id", "c1")
        self.assertEqual(replied.out, {"answers": [msg_id], "client_id": "c1", "flushed": False}, replied.err)
        down = self.qd("seat", "sync")
        self.assertEqual((down.code, down.out["pulled"], down.out["outbox"]["pending"]), (1, False, 2))
        self.assertEqual(self.qd("owed").out, {"owed": [msg_id]})

        self.home.ask(do="back")
        self.assertEqual((self.states(), self.answers()), ({msg_id: "delivered"}, []))
        back = self.qd("seat", "sync")
        self.assertEqual((back.code, back.out["outbox"]["pending"], back.out["outbox"]["sent"]), (0, 0, ["reply-c1"]))
        self.assertEqual((self.states(), self.answers()), ({msg_id: "read"}, [("On it.", [msg_id])]))
        self.assertEqual(self.qd("owed").out, {"owed": []})

        idle = self.qd("seat", "sync")
        self.assertEqual((idle.code, idle.out["spooled"], idle.out["outbox"]["sent"]), (0, [], []))
        self.assertEqual(self.answers(), [("On it.", [msg_id])])


class LocalHomeSyncTest(RealHomeFlow, unittest.TestCase):
    kind = "local"


class HostedHomeSyncTest(RealHomeFlow, unittest.TestCase):
    kind = "hosted"


if __name__ == "__main__":
    unittest.main()
