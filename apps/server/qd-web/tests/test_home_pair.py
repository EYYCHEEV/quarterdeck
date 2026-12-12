import base64
import hashlib
import http.client
import importlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
support: Any = importlib.import_module("v2_support")
hosted_case: Any = importlib.import_module("test_v2_http")

APP_DIST = "QD_APP_DIST"
CHROME = "QD_CHROME"
WORDS = "the suite is green"
QUOTED = "the suite"
INSTANT = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"
LONG_CACHE = "public, max-age=31536000, immutable"
BROWSER_SECONDS = 180


def local_module(name: str) -> Any:
    kept = list(sys.path)
    sys.path.insert(0, str(Path(support.lane_paths.SERVER) / "qd-local"))
    try:
        return importlib.import_module(name)
    finally:
        sys.path[:] = kept


class Wire:
    def __init__(self, port: int, cookie: str, csrf: str) -> None:
        self.port = port
        self.cookie = cookie
        self.csrf = csrf

    def ask(
        self,
        method: str,
        path: str,
        document: dict[str, Any] | None = None,
        data: bytes | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        headers = {"Cookie": self.cookie}
        body = data
        if method != "GET":
            headers.update({"Origin": f"http://127.0.0.1:{self.port}", "Sec-Fetch-Site": "same-origin"})
        if document is not None:
            body = json.dumps({**document, **({"csrf": self.csrf} if self.csrf else {})}).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif data is not None:
            headers["X-Csrf-Token"] = self.csrf
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, {name.lower(): value for name, value in response.getheaders()}, response.read()
        finally:
            connection.close()

    def read(
        self,
        method: str,
        path: str,
        document: dict[str, Any] | None = None,
        data: bytes | None = None,
    ) -> tuple[int, Any]:
        status, _, raw = self.ask(method, path, document, data)
        return status, json.loads(raw)


class PairCase(hosted_case.HostedCase):
    def new_site(self) -> Path:
        return Path(self.dist)

    def absent(self, missing: str) -> None:
        if os.environ.get(APP_DIST):
            self.fail(f"{APP_DIST} is set, and {missing}")
        self.skipTest(missing)

    def setUp(self) -> None:
        repository = support.lane_paths.REPOSITORY
        if repository is None:
            self.skipTest("qd-local and the app are not in the lane tree")
        self.app_folder = Path(repository) / "apps" / "quarterdeck"
        self.dist = Path(os.environ.get(APP_DIST) or self.app_folder / "dist").resolve()
        if not (self.dist / "index.html").is_file():
            self.absent("the app is not built: run `npm run build` in apps/quarterdeck")
        super().setUp()
        self.contract = json.loads(
            (Path(support.lane_paths.SERVER) / "api" / "home-v2" / "contract.json").read_text(encoding="utf-8")
        )
        self.shapes = self.contract["shapes"]
        self._start_hosted()
        self._start_local()

    def _start_hosted(self) -> None:
        self.machine = support.enrol(self.store, "m-1")
        self.enrol_seats()
        self.say("bot-b", "bot-b", WORDS, "b1@qd.invalid")
        self.serve()
        bearer = support.bearer_headers(self.machine)
        held = support.ask()
        held["card"]["proof"][1]["kind"] = "html"
        document = {"session_nonce": "nonce-one", "snapshot": support.snapshot(5, asks=[held])}
        self.assertEqual(self.bot(self.machine, "POST", "/bot/fleet/snapshot", document)[0], 200)
        path = f"/bot/media?ledger_id={hosted_case.LEDGER}"
        self.assertEqual(self.call("POST", path, support.PAGE_BYTES, bearer)[0], 200)
        self.commands = self.stream("/bot/fleet/commands", bearer)
        self.assertEqual(self.frame(self.commands), ": keepalive")

    def _start_local(self) -> None:
        self.local = hosted_case.local_home(bundle=self.dist)
        self.addCleanup(self.local.close)
        self.kit = sys.modules[type(self.local).__module__]
        self.local.register("bot-b")
        page = {**self.kit.proof(support.PAGE_BYTES, "Report page"), "kind": "html"}
        asked = self.kit.ask(held=self.kit.card(proofs=[page]))
        self.kit.write_projection(self.local.sfleet, "main", self.kit.snapshot(asks=[asked]))
        self.local.fleet.tick()
        self.local.blobs.ingest(
            io.BytesIO(support.PAGE_BYTES).read,
            len(support.PAGE_BYTES),
            f"fleet:{self.kit.LEDGER_A}",
            clean=False,
        )
        self.assertTrue(self.local.bot_reply("bot-b", "r1", WORDS, [])["ok"])
        self.local_server = local_module("localhttp").LocalServer("127.0.0.1", 0, self.local.app)
        self.local_server.start()
        self.addCleanup(self.local_server.stop)

    def bootstrap(self) -> str:
        token: str = local_module("localguard").mint_bootstrap(self.local.home, self.local.clock)
        return token

    def wires(self) -> dict[str, Wire]:
        local = Wire(self.local_server.port, "", "")
        status, headers, raw = local.ask("POST", "/captain/api/session", {"bootstrap": self.bootstrap()})
        self.assertEqual(status, 200)
        local.cookie = headers["set-cookie"].partition(";")[0]
        local.csrf = json.loads(raw)["csrf"]
        return {"local": local, "hosted": Wire(self.port, hosted_case.COOKIE["Cookie"], "t")}


class ServedAppTests(PairCase):
    def test_both_homes_serve_the_built_app_and_let_its_inline_script_run(self) -> None:
        page = (self.dist / "index.html").read_bytes()
        named = [name.decode("ascii") for name in re.findall(rb'(?:src|href)="(/[^"]+)"', page)]
        inline = re.findall(rb"<script>(.*?)</script>", page, re.DOTALL)
        self.assertTrue(inline)
        self.assertTrue([name for name in named if name.startswith("/assets/")])
        for mode, wire in self.wires().items():
            with self.subTest(mode=mode):
                status, headers, body = wire.ask("GET", "/")
                self.assertEqual((status, body), (200, page))
                for script in inline:
                    digest = base64.b64encode(hashlib.sha256(script).digest()).decode("ascii")
                    self.assertIn(f"'sha256-{digest}'", headers["content-security-policy"])
                self.assertNotIn("unsafe-inline", headers["content-security-policy"])
                self.assertEqual(wire.ask("GET", "/chat/bot-b")[2], page)
                for name in named:
                    status, headers, body = wire.ask("GET", name)
                    self.assertEqual((status, body), (200, (self.dist / name[1:]).read_bytes()), name)
                    if name.startswith("/assets/"):
                        self.assertEqual(headers["cache-control"], LONG_CACHE, name)


class WireParityTests(PairCase):
    def test_both_homes_answer_the_home_routes_with_the_agreed_keys(self) -> None:
        for mode, wire in self.wires().items():
            with self.subTest(mode=mode):
                status, meta = wire.read("GET", "/captain/api/meta")
                self.assertEqual((status, set(meta), meta["mode"]), (200, set(self.shapes["meta"]), mode))
                status, fleets = wire.read("GET", "/captain/fleets")
                self.assertEqual((status, set(fleets)), (200, set(self.shapes["fleets"])))
                card = fleets["cards"][0]
                self.assertEqual(set(card), set(self.shapes["fleetCard"]))
                self.assertRegex(card["asOf"], INSTANT)
                self.assertRegex(fleets["machines"][0]["heardAt"], INSTANT)
                self.assertEqual([proof["available"] for proof in card["proof"] if proof["kind"] == "html"], [True])
                status, listed = wire.read("GET", "/captain/cards")
                self.assertEqual((status, listed["cards"]), (200, []))
                self.assertLessEqual(set(self.shapes["seatCards"]), set(listed))
                status, rows = wire.read("GET", "/captain/api/chats")
                self.assertIn("bot-b", [row["bot"]["id"] for row in rows])
                status, saved = wire.read("PUT", "/captain/api/preferences", {"theme": "dark"})
                self.assertEqual((status, set(saved)), (200, set(self.shapes["preferencesReply"])))
                self.assertEqual(wire.read("GET", "/captain/api/meta")[1]["preferences"], {"theme": "dark"})

    def test_both_homes_keep_a_picture_and_send_it_beside_a_quote(self) -> None:
        quotes = {}
        for mode, wire in self.wires().items():
            with self.subTest(mode=mode):
                status, kept = wire.read("POST", "/captain/media", data=self.kit.png())
                self.assertEqual((status, set(kept), kept["mime"]), (200, set(self.shapes["upload"]), "image/png"))
                status, headers, stored = wire.ask("GET", f"/captain/media/{kept['sha256']}")
                self.assertEqual((status, hashlib.sha256(stored).hexdigest()), (200, kept["sha256"]))
                self.assertNotIn(b"example.test", stored)
                self.assertEqual(headers["x-content-type-options"], "nosniff")
                thread = wire.read("GET", "/captain/api/chat/bot-b")[1]
                source = next(message for message in thread["messages"] if message["text"] == WORDS)
                picture = {"sha256": kept["sha256"], "mime": kept["mime"], "size": kept["size"], "name": "shot.png"}
                body = {
                    "text": "",
                    "clientId": "client-1",
                    "quote": {"id": source["id"], "text": QUOTED},
                    "attachments": [picture],
                }
                status, sent = wire.read("POST", "/captain/api/chat/bot-b/send", body)
                self.assertEqual((status, sent["attachments"]), (200, [picture]))
                self.assertEqual((sent["quote"]["id"], sent["quote"]["text"]), (source["id"], QUOTED))
                shown = wire.read("GET", "/captain/api/chat/bot-b")[1]["messages"][-1]
                self.assertEqual((shown["id"], shown["attachments"], shown["quote"]), (sent["id"], [picture], sent["quote"]))
                self.assertLessEqual(set(self.shapes["chatMessage"]["required"]), set(sent))
                quotes[mode] = set(sent["quote"])
        self.assertEqual(quotes["local"], quotes["hosted"])

    def test_both_homes_serve_an_html_proof_inert(self) -> None:
        for mode, wire in self.wires().items():
            with self.subTest(mode=mode):
                ledger = wire.read("GET", "/captain/fleets")[1]["cards"][0]["origin"]["ledgerId"]
                shown = f"/captain/media/{support.PAGE}?realm=fleet%3A{ledger}"
                status, headers, body = wire.ask("GET", shown)
                self.assertEqual((status, body), (200, support.PAGE_BYTES))
                self.assertEqual(wire.ask("GET", f"/captain/media/{support.PAGE}")[0], 404)
                self.assertEqual(wire.ask("GET", f"/captain/media/{support.PAGE}?realm=seat%3Abot-b")[0], 404)
                self.assertEqual(headers["content-security-policy"], self.contract["mediaCsp"])
                self.assertEqual(headers["x-content-type-options"], "nosniff")

    def test_both_homes_refuse_an_older_revision_and_record_an_answer_the_same_way(self) -> None:
        self.local.transport.replies = [{"result": "applied"}]
        for mode, wire in self.wires().items():
            with self.subTest(mode=mode):
                card = wire.read("GET", "/captain/fleets")[1]["cards"][0]
                path = f"/captain/cards/{card['id']}/answer"
                asked = {"rev": card["rev"], "offerHash": card["offerHash"], "pick": "B", "note": ""}
                older = {**asked, "rev": card["rev"] - 1, "requestKey": "request-key-0001"}
                status, refused = wire.read("POST", path, older)
                self.assertEqual(
                    (status, refused["error"], refused["currentRev"]),
                    (409, "hold_superseded", card["rev"]),
                )
                status, reply = wire.read("POST", path, {**asked, "requestKey": "request-key-0002"})
                self.assertEqual((status, set(reply)), (200, set(self.shapes["commandReply"])))
                self.assertIn(reply["answerState"], self.contract["answerStates"])
                answer = wire.read("GET", "/captain/fleets")[1]["cards"][0]["answer"]
                self.assertEqual(set(answer), set(self.shapes["answer"]))
                self.assertIs(type(answer["at"]), int)


class BrowserTests(PairCase):
    def test_the_built_app_runs_in_the_pinned_browser_against_both_homes(self) -> None:
        node = shutil.which("node")
        chrome = os.environ.get(CHROME)
        script = self.app_folder / "tools" / "real-smoke.mjs"
        if node is None or not chrome or not (self.app_folder / "node_modules" / "playwright").is_dir():
            self.absent(f"the browser run needs node, {CHROME} and the installed app packages")
        picture = self.root / "shot.png"
        picture.write_bytes(self.kit.png())
        homes = {
            "local": f"http://127.0.0.1:{self.local_server.port}/#bootstrap={self.bootstrap()}",
            "hosted": f"http://127.0.0.1:{self.port}/",
        }
        asked = {"homes": homes, "picture": str(picture), "words": WORDS, "quoted": QUOTED, "seat": "bot-b"}
        done = subprocess.run(
            [node, str(script), json.dumps(asked)],
            cwd=self.app_folder,
            capture_output=True,
            text=True,
            timeout=BROWSER_SECONDS,
            check=False,
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        report = json.loads(done.stdout.splitlines()[-1])
        for mode in homes:
            with self.subTest(mode=mode):
                self.assertEqual(report[mode]["problems"], [])
                self.assertEqual(report[mode]["themeControlsOutsideSettings"], 0)
                self.assertGreater(report[mode]["themeControlsInSettings"], 0)
                self.assertTrue(report[mode]["proofScriptBlocked"])
        for mode, wire in self.wires().items():
            with self.subTest(mode=mode):
                message = wire.read("GET", "/captain/api/chat/bot-b")[1]["messages"][-1]
                self.assertEqual((message["from"], message["quote"]["text"]), ("captain", QUOTED))
                self.assertEqual([item["mime"] for item in message["attachments"]], ["image/png"])


if __name__ == "__main__":
    unittest.main()
