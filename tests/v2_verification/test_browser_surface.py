import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

import user_stories
import verification_contract as vc
from browser_surface import BrowserSurface
from reference_server import DEVICE_COOKIE, ReferenceServer
from reference_target import ReferenceTarget
from verification_contract import JSON
from wire_target import WireConfig, WireTarget, config_from_json

HERE = pathlib.Path(__file__).resolve().parent
PROBE = HERE / "browser_probe.mjs"
NODE = os.environ.get("QD_NODE") or shutil.which("node") or ""
APP_PLAYWRIGHT = HERE.parent.parent / "apps" / "web" / "node_modules" / "playwright"
HAS_BROWSER = bool(NODE) and (bool(os.environ.get("QD_PLAYWRIGHT")) or APP_PLAYWRIGHT.is_dir())
BROWSER_STORIES = (1, 2, 4, 8, 9, 11)
ECHO_PROBE = """
import json
import sys

for line in sys.stdin:
    op = json.loads(line)
    if op.get("action") == "quit":
        break
    if op.get("action") == "garbage":
        sys.stdout.write("not json\\n")
    else:
        sys.stdout.write(json.dumps({"status": 200, "code": "echo", "body": {"saw": op}, "headers": {}}) + "\\n")
    sys.stdout.flush()
"""


class BrowserSurfaceProtocolTest(unittest.TestCase):
    def surface(self, *command: str) -> BrowserSurface:
        surface = BrowserSurface(command, "http://localhost:1", "qd_session=example")
        self.addCleanup(surface.close)
        return surface

    def test_each_request_gets_its_own_answer_line(self) -> None:
        surface = self.surface(sys.executable, "-B", "-c", ECHO_PROBE)
        for index in range(3):
            reply = surface.request({"op": "ui", "action": "open_docket", "index": index})
            self.assertEqual((reply.status, reply.code), (200, "echo"))
            self.assertEqual(vc.dig(reply.body, "saw", "index"), index)

    def test_an_answer_that_is_not_json_is_unsupported(self) -> None:
        reply = self.surface(sys.executable, "-B", "-c", ECHO_PROBE).request({"op": "ui", "action": "garbage"})
        self.assertEqual((reply.status, reply.code), (0, "unsupported"))

    def test_a_probe_that_exits_is_unsupported_and_restarts_on_the_next_request(self) -> None:
        surface = self.surface(sys.executable, "-B", "-c", ECHO_PROBE)
        self.assertEqual(surface.request({"op": "ui", "action": "quit"}).code, "unsupported")
        self.assertEqual(surface.request({"op": "ui", "action": "open_docket"}).code, "echo")

    def test_a_probe_that_cannot_start_is_unsupported(self) -> None:
        reply = self.surface(str(HERE / "no-such-probe")).request({"op": "ui", "action": "open_docket"})
        self.assertEqual((reply.status, reply.code), (0, "unsupported"))


class ReferencePagesTest(unittest.TestCase):
    folder: tempfile.TemporaryDirectory[str]
    server: ReferenceServer
    cookie: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.folder = tempfile.TemporaryDirectory()
        cls.server = ReferenceServer(ReferenceTarget(), pathlib.Path(cls.folder.name))
        cls.cookie = vc.as_str(vc.dig(cls.server.wire_config(), "credentials", vc.CAPTAIN, "cookie"))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop()
        cls.folder.cleanup()

    def fetch(self, path: str, cookie: str, payload: JSON = None) -> tuple[int, str]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(self.server.base_url + path, data=data, headers={"Cookie": cookie})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, response.read().decode("utf-8")
        except urllib.error.HTTPError as refusal:
            with refusal:
                return refusal.code, refusal.read().decode("utf-8")

    def card_id(self, ask_id: str) -> str:
        self.server.target.reset(vc.SEED)
        cards = vc.as_list(self.server.target.apply({"op": "fleets", "actor": vc.CAPTAIN}).body.get("cards"))
        wanted = [vc.as_dict(card) for card in cards if vc.dig(card, "origin", "askId") == ask_id]
        return vc.as_str(wanted[0].get("id"))

    def test_pages_need_the_captain_session_cookie(self) -> None:
        for path in ("/captain/", "/captain/settings", "/captain/chats/seat_bot-c"):
            with self.subTest(path=path):
                self.assertEqual(self.fetch(path, f"{DEVICE_COOKIE}=phone")[0], 401)
                self.assertEqual(self.fetch(path, f"{DEVICE_COOKIE}=phone; {self.cookie}")[0], 200)
        status, body = self.fetch("/captain/ui", f"{DEVICE_COOKIE}=phone", {"action": "open_docket"})
        self.assertEqual((status, vc.as_dict(json.loads(body)).get("code")), (200, "unauthorized"))

    def test_the_theme_control_is_on_the_settings_page_only(self) -> None:
        home = self.fetch("/captain/", self.cookie)[1]
        settings = self.fetch("/captain/settings", self.cookie)[1]
        self.assertNotIn('data-testid="theme-option"', home)
        self.assertEqual(settings.count('data-testid="theme-option"'), len(vc.THEMES))

    def test_a_two_way_answer_is_applied_through_the_page_endpoint(self) -> None:
        card_id = self.card_id("a43")
        cookie = f"{self.cookie}; {DEVICE_COOKIE}=phone"
        status, page = self.fetch(f"/captain/dockets/{card_id}", cookie)
        self.assertEqual(status, 200)
        self.assertIn('data-testid="primary"', page)
        self.fetch("/captain/ui", cookie, {"action": "choose", "card_id": card_id, "option_key": "A"})
        answer = vc.as_dict(
            json.loads(self.fetch("/captain/ui", cookie, {"action": "tap_primary", "card_id": card_id})[1])
        )
        self.assertEqual(answer.get("code"), "applied")
        self.assertIn('data-answer-state="applied"', vc.as_str(answer.get("html")))
        self.assertEqual(self.fetch(f"/captain/dockets/{card_id}", cookie)[0], 404)

    def test_message_text_is_escaped_into_the_chat_page(self) -> None:
        self.server.target.reset(vc.SEED)
        text = '<script>alert(1)</script><img src=x onerror="alert(2)">'
        sent = self.server.target.apply(
            {"op": "chat_send", "actor": vc.CAPTAIN, "seat": vc.SEAT_C, "client_id": "page-escape", "text": text}
        )
        self.assertTrue(sent.accepted)
        page = self.fetch(f"/captain/chats/{vc.SEAT_C}", self.cookie)[1]
        self.assertNotIn("<script>alert(1)", page)
        self.assertNotIn("<img src=x", page)
        self.assertIn("&lt;script&gt;alert(1)", page)


@unittest.skipUnless(NODE, "node is not installed")
class BrowserProbeTest(unittest.TestCase):
    def test_the_probe_parses(self) -> None:
        checked = subprocess.run([NODE, "--check", str(PROBE)], capture_output=True, check=False, timeout=60)
        self.assertEqual(checked.returncode, 0, checked.stderr.decode("utf-8", "replace"))

    def test_without_a_base_url_every_step_is_unsupported(self) -> None:
        surface = BrowserSurface(user_stories.browser_command("chromium"), "")
        self.addCleanup(surface.close)
        reply = surface.request({"op": "ui", "action": "open_docket", "device": "phone"})
        self.assertEqual((reply.status, reply.code), (0, "unsupported"))


@unittest.skipUnless(HAS_BROWSER, "set QD_PLAYWRIGHT (and QD_CHROME) or run npm ci in apps/web to drive a real browser")
class RealBrowserStoriesTest(unittest.TestCase):
    def test_the_screen_stories_pass_in_a_real_browser(self) -> None:
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as evidence:
            server = ReferenceServer(ReferenceTarget(), pathlib.Path(folder))
            self.addCleanup(server.stop)
            loaded: JSON = json.loads(server.config_path.read_text(encoding="utf-8"))
            config = config_from_json(loaded, pathlib.Path(folder))
            browser = user_stories.browser_command("chromium")
            target = WireTarget(WireConfig(**{**config.__dict__, "browser_command": browser}))
            self.addCleanup(target.close)
            receipts = user_stories.run_stories(target, "hosted", pathlib.Path(evidence), BROWSER_STORIES)
            self.assertEqual(
                [(receipt["story_id"], receipt["status"], receipt["failed_checks"]) for receipt in receipts],
                [(story_id, "pass", []) for story_id in BROWSER_STORIES],
            )


if __name__ == "__main__":
    unittest.main()
