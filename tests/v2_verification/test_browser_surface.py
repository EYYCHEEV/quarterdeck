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

import reference_pages
import user_stories
import verification_contract as vc
from browser_surface import BrowserSurface, browser_command
from reference_server import ReferenceServer
from reference_target import ReferenceTarget
from verification_contract import JSON
from wire_target import WireConfig, WireTarget, config_from_json

HERE = pathlib.Path(__file__).resolve().parent
PROBE = HERE / "browser_probe.mjs"
APP_SCRIPT = HERE / "reference_app.mjs"
NODE = os.environ.get("QD_NODE") or shutil.which("node") or ""
APPS = HERE.parent.parent / "apps"
APP_PLAYWRIGHT = tuple(APPS / name / "node_modules" / "playwright" for name in ("quarterdeck", "web"))
HAS_BROWSER = bool(NODE) and (bool(os.environ.get("QD_PLAYWRIGHT")) or any(path.is_dir() for path in APP_PLAYWRIGHT))
BROWSER_STORIES = (1, 2, 4, 5, 6, 8, 9, 11)
COLUMNS = {"laptop": 3, "tablet": 2, "phone": 1}
ENGINE_BINARIES = {"chromium": "QD_CHROME", "webkit": "QD_WEBKIT"}
BROWSER_STORE = "PLAYWRIGHT_BROWSERS_PATH"
NEEDS_BROWSER = "set QD_PLAYWRIGHT or run npm ci in apps/quarterdeck, then name the browser with {} or " + BROWSER_STORE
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

    def fetch(self, path: str, cookie: str = "") -> tuple[int, str, str]:
        request = urllib.request.Request(self.server.base_url + path, headers={"Cookie": cookie})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, response.read().decode("utf-8"), response.headers.get("content-type", "")
        except urllib.error.HTTPError as refusal:
            with refusal:
                return refusal.code, refusal.read().decode("utf-8"), refusal.headers.get("content-type", "")

    def test_every_app_route_serves_the_same_shell(self) -> None:
        shell = reference_pages.shell()
        for path in ("/", "/queue", "/queue/fleet:example:1:card-a43-1", "/projects", "/chat/~", "/settings"):
            with self.subTest(path=path):
                self.assertEqual(self.fetch(path)[:2], (200, shell))
        self.assertEqual(self.fetch(f"/chat/{vc.SEAT_C}", self.cookie)[:2], (200, shell))

    def test_the_shell_holds_no_data_and_the_data_needs_the_session_cookie(self) -> None:
        shell = self.fetch("/queue", self.cookie)[1]
        self.assertNotIn("card-a4", shell)
        self.assertNotIn(vc.SEAT_C, shell)
        status, body, _kind = self.fetch("/captain/api/meta")
        self.assertEqual((status, vc.as_dict(json.loads(body)).get("error")), (401, "session"))
        self.assertEqual(self.fetch("/captain/api/meta", self.cookie)[0], 200)

    def test_the_app_script_and_style_are_served_from_the_same_origin(self) -> None:
        shell = reference_pages.shell()
        for path, (kind, text) in reference_pages.ASSETS.items():
            with self.subTest(path=path):
                self.assertIn(f'"{path}"', shell)
                self.assertEqual(self.fetch(path), (200, text, kind))
        self.assertNotIn("<script>", shell)
        self.assertNotIn("style=", shell)

    def test_the_server_rendered_page_endpoint_is_gone(self) -> None:
        for path in ("/captain/ui", "/captain/", "/captain/settings", "/captain/proofs/example"):
            with self.subTest(path=path):
                self.assertEqual(self.fetch(path, self.cookie)[0], 404)

    def test_a_planted_fault_is_named_on_the_shell(self) -> None:
        self.assertIn('data-plants=""', reference_pages.shell())
        planted = reference_pages.shell(frozenset({"header_theme_toggle", "unsandboxed_proof"}))
        self.assertIn('data-plants="header_theme_toggle unsandboxed_proof"', planted)

    def test_an_unknown_planted_page_fault_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as folder, self.assertRaises(ValueError):
            ReferenceServer(ReferenceTarget(), pathlib.Path(folder), ["not_a_plant"])


@unittest.skipUnless(NODE, "node is not installed")
class BrowserProbeTest(unittest.TestCase):
    def test_the_probe_and_the_reference_app_parse(self) -> None:
        for script in (PROBE, APP_SCRIPT):
            with self.subTest(script=script.name):
                checked = subprocess.run([NODE, "--check", str(script)], capture_output=True, check=False, timeout=60)
                self.assertEqual(checked.returncode, 0, checked.stderr.decode("utf-8", "replace"))

    def test_without_a_base_url_every_step_is_unsupported(self) -> None:
        surface = BrowserSurface(browser_command("chromium"), "")
        self.addCleanup(surface.close)
        reply = surface.request({"op": "ui", "action": "open_docket", "device": "phone"})
        self.assertEqual((reply.status, reply.code), (0, "unsupported"))


def engine_ready(engine: str) -> bool:
    store = os.environ.get(BROWSER_STORE, "")
    named = bool(os.environ.get(ENGINE_BINARIES[engine])) or (bool(store) and pathlib.Path(store).is_dir())
    return HAS_BROWSER and (named or engine == "chromium")


class BrowserLane(unittest.TestCase):
    engine = ""

    def target(self, *plants: str) -> WireTarget:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        server = ReferenceServer(ReferenceTarget(), pathlib.Path(folder.name), plants)
        self.addCleanup(server.stop)
        loaded: JSON = json.loads(server.config_path.read_text(encoding="utf-8"))
        config = config_from_json(loaded, pathlib.Path(folder.name))
        browser = browser_command(self.engine)
        target = WireTarget(WireConfig(**{**config.__dict__, "browser_command": browser}))
        self.addCleanup(target.close)
        return target

    def receipt(self, story_id: int, target: WireTarget) -> dict[str, JSON]:
        evidence = tempfile.TemporaryDirectory()
        self.addCleanup(evidence.cleanup)
        (receipt,) = user_stories.run_stories(target, "hosted", pathlib.Path(evidence.name), [story_id])
        self.assertEqual(receipt["unsupported_ops"], 0, receipt)
        return receipt

    def test_the_screen_stories_pass_in_a_real_browser(self) -> None:
        target = self.target()
        with tempfile.TemporaryDirectory() as evidence:
            receipts = user_stories.run_stories(target, "hosted", pathlib.Path(evidence), BROWSER_STORIES)
        self.assertEqual(
            [(receipt["story_id"], receipt["status"], receipt["failed_checks"]) for receipt in receipts],
            [(story_id, "pass", []) for story_id in BROWSER_STORIES],
        )

    def test_the_docket_and_the_chat_fit_laptop_tablet_and_phone(self) -> None:
        target = self.target()
        cards = vc.as_list(target.apply({"op": "fleets", "actor": vc.CAPTAIN}).body.get("cards"))
        card_id = vc.as_str(vc.as_dict(cards[0]).get("id"))
        self.assertEqual(list(user_stories.VIEWPORTS), list(COLUMNS))
        self.assertEqual(user_stories.VIEWPORTS["tablet"], [768, 1024])
        for device, viewport in user_stories.VIEWPORTS.items():
            with self.subTest(device=device):
                docket = target.apply(
                    {"op": "ui", "action": "open_docket", "device": device, "card_id": card_id, "viewport": viewport}
                )
                layout = vc.as_dict(vc.dig(docket.body, "docket", "layout"))
                self.assertEqual(layout.get("columns"), COLUMNS[device], layout)
                self.assertIs(layout.get("overflow_x"), False, layout)
                self.assertGreaterEqual(vc.as_int(layout.get("min_touch_px")), 44, layout)
                self.assertGreaterEqual(vc.as_int(layout.get("composer_font_px")), 17 if device == "phone" else 15)
                chat = target.apply(
                    {"op": "ui", "action": "open_chat", "device": device, "seat": vc.SEAT_C, "viewport": viewport}
                )
                self.assertIs(vc.dig(chat.body, "layout", "overflow_x"), False, chat.body)
                self.assertIs(vc.dig(chat.body, "composer", "enabled"), True, chat.body)

    def test_message_text_is_drawn_as_text_and_every_row_has_its_controls(self) -> None:
        target = self.target()
        text = '<script>alert(1)</script><img src=x onerror="alert(2)"> [x](javascript:alert(3))'
        for client_id in ("controls-one", "controls-two"):
            sent = target.apply(
                {"op": "chat_send", "actor": vc.CAPTAIN, "seat": vc.SEAT_C, "client_id": client_id, "text": text}
            )
            self.assertTrue(sent.accepted, sent)
        said = target.apply(
            {"op": "seat_reply", "actor": vc.SEAT_C, "seat": vc.SEAT_C, "client_id": "controls-reply", "text": text}
        )
        self.assertTrue(said.accepted, said)
        chat = target.apply({"op": "ui", "action": "open_chat", "device": "laptop", "seat": vc.SEAT_C})
        messages = [vc.as_dict(message) for message in vc.as_list(chat.body.get("messages"))]
        self.assertEqual([message.get("side") for message in messages], ["right", "right", "left"])
        self.assertEqual([(message.get("scripts"), message.get("live_links")) for message in messages], [(0, [])] * 3)
        controls = vc.as_dict(chat.body.get("controls"))
        per_message = ("message", "reply", "copy_message", "forward", "select")
        self.assertEqual({name: controls.get(name) for name in per_message}, dict.fromkeys(per_message, 3))
        self.assertEqual((controls.get("composer"), controls.get("composer_send")), (1, 1))
        picked = target.apply(
            {
                "op": "ui",
                "action": "select_messages",
                "device": "laptop",
                "seat": vc.SEAT_C,
                "msg_ids": [messages[0].get("id")],
            }
        )
        self.assertEqual((picked.code, picked.body.get("count")), ("selection", 1))
        copied = target.apply({"op": "ui", "action": "copy_selection", "device": "laptop"})
        self.assertEqual(copied.body.get("clipboard"), text)

    def test_a_header_theme_toggle_with_no_testid_fails_story_eight(self) -> None:
        receipt = self.receipt(8, self.target("header_theme_toggle"))
        self.assertEqual((receipt["status"], receipt["failed_checks"]), ("fail", ["theme_toggle_only_in_settings"]))

    def test_a_submit_left_enabled_offline_fails_story_six(self) -> None:
        receipt = self.receipt(6, self.target("offline_submit_enabled"))
        self.assertEqual(receipt["status"], "fail")
        self.assertIn("offline_primary_tap_refused", vc.strings(receipt["failed_checks"]))

    def test_a_proof_that_runs_its_script_fails_story_eleven(self) -> None:
        receipt = self.receipt(11, self.target("unsandboxed_proof"))
        self.assertEqual(receipt["status"], "fail")
        self.assertIn("scripts_do_not_run_or_call_out", vc.strings(receipt["failed_checks"]))

    def test_tapping_with_no_docket_on_screen_is_missing_docket_never_applied(self) -> None:
        target = self.target()
        opened = target.apply({"op": "ui", "action": "open_chat", "device": "laptop", "seat": vc.SEAT_C})
        self.assertEqual(opened.code, "chat")
        tap = target.apply({"op": "ui", "action": "tap_primary", "device": "laptop", "request_key": "no-docket"})
        self.assertEqual((tap.status, tap.code), (404, "missing_docket"))


@unittest.skipUnless(engine_ready("chromium"), NEEDS_BROWSER.format(ENGINE_BINARIES["chromium"]))
class ChromiumStoriesTest(BrowserLane):
    engine = "chromium"


@unittest.skipUnless(engine_ready("webkit"), NEEDS_BROWSER.format(ENGINE_BINARIES["webkit"]))
class WebKitStoriesTest(BrowserLane):
    engine = "webkit"


del BrowserLane


if __name__ == "__main__":
    unittest.main()
