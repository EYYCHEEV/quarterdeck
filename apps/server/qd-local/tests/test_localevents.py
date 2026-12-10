import tempfile
import threading
import unittest
from collections.abc import Iterator
from pathlib import Path

import support
from localevents import KEEPALIVE_FRAME, KINDS, EventFeed, event_data
from localstore import LocalStore, StreamEvent


def parsed(frame: bytes) -> tuple[str, str, str]:
    lines = frame.decode("utf-8").split("\n")
    return lines[0], lines[1], lines[2]


class FeedCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = support.Home()
        self.addCleanup(self.home.close)
        self.home.login()
        self.stop = threading.Event()
        self.feed = EventFeed(self.home.store, keepalive=60.0)

    def _frames(self, last: str | None) -> Iterator[bytes]:
        return self.feed.frames(last, self.stop)

    def _theme(self, theme: str) -> None:
        reply = self.home.call("PUT", "/captain/api/preferences", {"theme": theme})
        self.assertEqual(reply.status, 200)


class ShapeTest(FeedCase):
    def test_a_frame_has_an_id_an_event_and_json_data(self) -> None:
        frames = self._frames(None)
        self._theme("dark")
        frame = next(frames)
        seq = self.home.store.newest_seq()
        self.assertEqual(
            frame,
            f'id: {seq}\nevent: preferences\ndata: {{"theme":"dark"}}\n\n'.encode(),
        )

    def test_each_kind_carries_the_data_keys_of_the_contract(self) -> None:
        events = support.contract()["events"]
        self.assertEqual(set(KINDS), set(events))
        samples = {
            "refresh": "card+chat:bot-a",
            "preferences": "theme:light",
            "fleets": "projection",
            "answer": "request-key-0001:applied",
            "media": "a" * 64,
            "reset_required": "boot",
        }
        for kind, entity_id in samples.items():
            data = event_data(StreamEvent(1, 1, kind, entity_id, 0))
            self.assertEqual(sorted(data), sorted(events[kind]), kind)
        chat = event_data(StreamEvent(1, 1, "refresh", "chat:bot-a", 0))
        self.assertEqual(chat, {"cards": False, "chats": True, "mail": False})
        card = event_data(StreamEvent(1, 1, "refresh", "card:seat:bot-a:q1", 0))
        self.assertEqual(card, {"cards": True, "chats": False, "mail": False})
        answer = event_data(StreamEvent(1, 1, "answer", "request-key-0001:applied", 0))
        self.assertEqual(
            answer, {"requestKey": "request-key-0001", "answerState": "applied"}
        )


class ReplayTest(FeedCase):
    def test_a_known_last_event_id_replays_what_came_after(self) -> None:
        start = self.home.store.newest_seq()
        self._theme("dark")
        self._theme("light")
        frames = self._frames(str(start))
        first, second = parsed(next(frames)), parsed(next(frames))
        self.assertEqual(
            first, (f"id: {start + 1}", "event: preferences", 'data: {"theme":"dark"}')
        )
        self.assertEqual(second[0], f"id: {start + 2}")
        self.assertEqual(second[2], 'data: {"theme":"light"}')
        self._theme("system")
        self.assertEqual(parsed(next(frames))[2], 'data: {"theme":"system"}')

    def test_without_a_last_event_id_only_new_events_arrive(self) -> None:
        self._theme("dark")
        frames = self._frames(None)
        self._theme("light")
        self.assertEqual(parsed(next(frames))[2], 'data: {"theme":"light"}')

    def test_an_id_from_an_earlier_boot_asks_for_a_reset(self) -> None:
        self._theme("dark")
        old = self.home.store.newest_seq()
        self.home.reopen()
        self.home.login()
        feed = EventFeed(self.home.store, keepalive=60.0)
        frames = feed.frames(str(old), self.stop)
        newest = self.home.store.newest_seq()
        self.assertEqual(
            next(frames),
            f"id: {newest}\nevent: reset_required\ndata: {{}}\n\n".encode(),
        )
        self._theme("light")
        self.assertEqual(parsed(next(frames))[2], 'data: {"theme":"light"}')
        again = feed.frames(str(newest), self.stop)
        self.assertEqual(parsed(next(again))[1], "event: preferences")

    def test_a_missing_or_malformed_id_asks_for_a_reset(self) -> None:
        newest = self.home.store.newest_seq()
        for last in (str(newest + 50), "0", "abc", "-1", "", "1e3", "9" * 30):
            with self.subTest(last=last):
                frame = next(self._frames(last))
                self.assertEqual(parsed(frame)[1], "event: reset_required")
                self.assertEqual(parsed(frame)[0], f"id: {newest}")

    def test_the_route_reads_the_last_event_id_header(self) -> None:
        reply = self.home.call(
            "GET", "/captain/events", headers={"Last-Event-ID": "999999"}
        )
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.header("Content-Type"), "text/event-stream")
        self.assertIn("no-store", reply.header("Cache-Control") or "")
        self.assertIsNone(reply.header("Content-Length"))
        stream = reply.response.stream
        self.assertIsNotNone(stream)
        if stream is not None:
            first = next(stream(self.stop))
            self.assertEqual(parsed(first)[1], "event: reset_required")


class Recording(LocalStore):
    def __init__(self, home: Path) -> None:
        super().__init__(home)
        self.waits: list[float] = []

    def wait_beyond(self, seq: int, timeout: float, stop: threading.Event) -> None:
        self.waits.append(round(timeout, 3))


class LiveTest(FeedCase):
    def test_two_subscribers_both_hear_a_theme_change(self) -> None:
        first, second = self._frames(None), self._frames(None)
        self._theme("dark")
        for frames in (first, second):
            heard = parsed(next(frames))
            self.assertEqual(
                heard[1:], ("event: preferences", 'data: {"theme":"dark"}')
            )
        self._theme("light")
        for frames in (first, second):
            self.assertEqual(parsed(next(frames))[2], 'data: {"theme":"light"}')

    def test_a_waiting_subscriber_wakes_for_an_event(self) -> None:
        frames = self._frames(None)
        heard: list[bytes] = []
        waiting = threading.Event()

        def listen() -> None:
            waiting.set()
            heard.append(next(frames))

        worker = threading.Thread(target=listen)
        worker.start()
        self.assertTrue(waiting.wait(2.0))
        self._theme("light")
        worker.join(2.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(parsed(heard[0])[2], 'data: {"theme":"light"}')

    def test_a_keepalive_comment_fills_the_silence(self) -> None:
        feed = EventFeed(self.home.store, keepalive=0.01)
        frames = feed.frames(None, self.stop)
        self.assertEqual(next(frames), KEEPALIVE_FRAME)
        self.assertEqual(next(frames), b": keepalive\n\n")

    def test_the_keepalive_period_is_twenty_seconds(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            store = Recording(Path(folder))
            self.addCleanup(store.close)
            ticks = iter([0.0, 0.0, 19.9, 20.0, 20.0])
            feed = EventFeed(store, monotonic=lambda: next(ticks))
            self.assertEqual(next(feed.frames(None, self.stop)), KEEPALIVE_FRAME)
            self.assertEqual(store.waits, [20.0, 0.1])

    def test_stop_ends_a_waiting_stream(self) -> None:
        done = threading.Event()

        def listen() -> None:
            for _frame in self._frames(None):
                pass
            done.set()

        worker = threading.Thread(target=listen)
        worker.start()
        self.stop.set()
        self.home.store.wake()
        self.assertTrue(done.wait(2.0))
        worker.join(2.0)


if __name__ == "__main__":
    unittest.main()
