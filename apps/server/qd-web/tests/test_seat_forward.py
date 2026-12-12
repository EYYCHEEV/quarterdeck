import hashlib
import importlib
import sys
import unittest
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
support: Any = importlib.import_module("v2_support")
hosted_case: Any = importlib.import_module("test_v2_http")

WORDS = "the original words"
FORWARD = "/captain/api/chat/bot-c/forward"


def seat_tools() -> tuple[Any, Any]:
    repository = support.lane_paths.REPOSITORY
    if repository is None:
        raise unittest.SkipTest("the qd seat tools are not in the lane tree")
    package = Path(repository) / "packages" / "qd-cli"
    kept = list(sys.path)
    sys.path[:0] = [str(package), str(package / "tests")]
    try:
        for name in ("hosted_home", "httpwire", "journal", "receipts", "seat_dir", "seat_socket"):
            importlib.import_module(f"qd_cli.{name}")
        return importlib.import_module("qd_cli"), importlib.import_module("comp2_wire_support")
    finally:
        sys.path[:] = kept


class ForwardReachesTheSeatTests(hosted_case.HostedCase):
    def setUp(self) -> None:
        super().setUp()
        self.qd, self.wire = seat_tools()
        self.seat = self.qd.seat_dir.SeatDir(self.root / "seats" / "bot-c", "bot-c")
        self.seat.init()
        self.journal = self.qd.journal.Journal(self.seat.journal_path)

    def origin(self, message_id: str, at: str) -> dict[str, str]:
        return {
            "seatId": "bot-b",
            "messageId": message_id,
            "from": "bot",
            "at": at,
            "textSha256": hashlib.sha256(WORDS.encode()).hexdigest(),
        }

    def pulled(self, home: Any, now: float) -> dict[str, Any]:
        listed = self.qd.receipts.inbox(self.seat, self.journal, home, "B", int(now))
        [entry] = [item.as_json() for item in listed.entries]
        [spooled] = self.seat.list_spool().items
        self.assertEqual(spooled.envelope.raw["format"], "seat-chat/1")
        self.assertEqual(spooled.envelope.forwarded_from, entry["forwardedFrom"])
        self.assertEqual(listed.delivered, (entry["msg_id"],))
        self.assertEqual((listed.flush.reachable, listed.flush.pending), (True, 0))
        return dict(entry)

    def test_a_hosted_forward_reaches_the_seat_with_the_origin_the_captain_sees(self) -> None:
        self.enrol_seats("B")
        self.serve()
        source = self.say("bot-b", "bot-b", WORDS, "b1@example.test")
        request = {"fromSeatId": "bot-b", "messageId": source, "clientId": "client-9", "csrf": "t"}
        status, sent = self.handle("POST", FORWARD, request)
        origin = self.origin(source, hosted_case.iso(self.clock.now))
        self.assertEqual((status, sent["forwardedFrom"]), (200, origin))
        [(recipient, subject, body, _)] = self.mail.send_calls
        self.assertEqual(recipient, "bot-c")
        jmap = self.wire.FakeJmap(bot="bot-c")
        jmap.deliver(
            "in-1",
            {
                "bodyValues": {"b": {"value": body}},
                "from": [{"email": self.wire.CAPTAIN_ADDRESS}],
                "messageId": [sent["id"]],
                "receivedAt": hosted_case.zulu(self.clock.now),
                "subject": subject,
                "textBody": [{"partId": "b", "type": "text/plain"}],
            },
        )
        hosted = self.qd.hosted_home
        secret = self.qd.httpwire.Secret
        mail = hosted.JmapMail(
            "https://mail.example.test/jmap/session",
            secret(self.wire.MAIL_KEY),
            "captain",
            hosted.RefusedCopies(self.seat.unsent),
            jmap,
        )
        bot = hosted.BotRoutes(f"http://127.0.0.1:{self.port}", secret(self.seats["bot-c"]))
        entry = self.pulled(hosted.HostedHome(bot, mail), self.clock.now)
        self.assertEqual((entry["msg_id"], entry["sender"], entry["text"]), (sent["id"], "captain", WORDS))
        self.assertEqual(entry["forwardedFrom"], origin)
        [shown] = self.thread("bot-c")["messages"]
        self.assertEqual((shown["id"], shown["forwardedFrom"]), (entry["msg_id"], entry["forwardedFrom"]))
        self.assertEqual(shown["receipt"]["state"], "delivered")

    def test_a_local_forward_reaches_the_seat_with_the_origin_the_captain_sees(self) -> None:
        home = hosted_case.local_home()
        self.addCleanup(home.close)
        home.register("bot-b")
        home.register("bot-c", "B")
        home.login()
        source = home.bot_reply("bot-b", "r1", WORDS, [])["id"]
        request = {"fromSeatId": "bot-b", "messageId": source, "clientId": "client-9"}
        reply = home.call("POST", FORWARD, request)
        sent = reply.json
        [said] = home.call("GET", "/captain/api/chat/bot-b").json["messages"]
        origin = self.origin(source, said["at"])
        self.assertEqual((reply.status, sent["forwardedFrom"]), (200, origin))
        listener = sys.modules["seatsock"].SeatSocket(home.home, home.seats)
        listener.start()
        self.addCleanup(listener.close)
        token = self.qd.httpwire.Secret(home.tokens["bot-c"])
        entry = self.pulled(self.qd.seat_socket.SeatSocketHome(listener.path, "bot-c", token), home.clock())
        self.assertEqual((entry["msg_id"], entry["sender"], entry["text"]), (sent["id"], "captain", WORDS))
        self.assertEqual(entry["forwardedFrom"], origin)
        [shown] = home.call("GET", "/captain/api/chat/bot-c").json["messages"]
        self.assertEqual((shown["id"], shown["forwardedFrom"]), (entry["msg_id"], entry["forwardedFrom"]))
        self.assertEqual(shown["receipt"]["state"], "delivered")


if __name__ == "__main__":
    unittest.main()
