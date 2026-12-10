import base64
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from localbundle import Bundle, BundleRefusedError
from localguard import SESSION_COOKIE
from media_rules import MAX_MEDIA_BYTES

import support


class RouteCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = support.Home()
        self.addCleanup(self.home.close)
        self.home.register("bot-a")
        self.home.login()


class PreferenceTest(RouteCase):
    def _get(self) -> support.Json:
        reply = self.home.call("GET", "/captain/api/preferences")
        self.assertEqual(reply.status, 200)
        body: support.Json = reply.json
        return body

    def test_the_default_theme_is_system(self) -> None:
        self.assertEqual(
            self._get(),
            {
                "preferences": {"theme": "system"},
                "updatedAt": None,
                "csrf": self.home.csrf,
            },
        )
        meta = self.home.call("GET", "/captain/api/meta").json
        self.assertEqual(meta["preferences"], {"theme": "system"})

    def test_a_put_stores_the_theme_and_answers_like_a_get(self) -> None:
        for theme in ("dark", "light", "system"):
            reply = self.home.call("PUT", "/captain/api/preferences", {"theme": theme})
            self.assertEqual(reply.status, 200)
            self.assertEqual(reply.json, self._get())
            self.assertEqual(reply.json["preferences"], {"theme": theme})
            self.assertEqual(reply.json["updatedAt"], int(self.home.clock()))

    def test_an_unknown_theme_is_refused(self) -> None:
        for theme in ("blue", "", "DARK", 1, None, ["dark"]):
            reply = self.home.call("PUT", "/captain/api/preferences", {"theme": theme})
            self.assertEqual((reply.status, reply.json), (400, {"error": "bad_request"}))
        extra = {"theme": "dark", "accent": "red"}
        self.assertEqual(self.home.call("PUT", "/captain/api/preferences", extra).status, 400)
        self.assertEqual(self._get()["preferences"], {"theme": "system"})

    def test_the_theme_survives_a_restart_and_a_new_session(self) -> None:
        self.home.call("PUT", "/captain/api/preferences", {"theme": "dark"})
        first_cookie = self.home.cookie
        self.home.login()
        self.assertNotEqual(self.home.cookie, first_cookie)
        self.assertEqual(self._get()["preferences"], {"theme": "dark"})
        self.home.reopen()
        self.assertEqual(self.home.call("GET", "/captain/api/preferences").status, 401)
        self.home.login()
        kept = self._get()
        self.assertEqual(kept["preferences"], {"theme": "dark"})
        self.assertEqual(kept["updatedAt"], int(self.home.clock()))
        meta = self.home.call("GET", "/captain/api/meta").json
        self.assertEqual(meta["preferences"], {"theme": "dark"})

    def test_a_change_is_broadcast_as_a_preferences_event(self) -> None:
        self.home.call("PUT", "/captain/api/preferences", {"theme": "light"})
        newest = self.home.store.event(self.home.store.newest_seq())
        self.assertIsNotNone(newest)
        if newest is not None:
            self.assertEqual((newest.kind, newest.entity_id), ("preferences", "theme:light"))


class PathTest(RouteCase):
    def test_path_like_inputs_are_refused(self) -> None:
        sha256 = self.home.upload("bot-a", b"data")["sha256"]
        targets = (
            "/captain/media/..%2F..%2Fqd.db",
            "/captain/media/%2Fetc%2Fhosts",
            f"/captain/media/{sha256}%2F..",
            f"/captain/media/{sha256}/..",
            f"/captain/media/blobs%2F{sha256}",
            f"/captain/media/{sha256.upper()}",
            "/captain/media/" + sha256[:-1],
            "/captain/api/chat/..%2Fqd.db",
            "/captain/api/chat/%2e%2e",
            "/captain/api/chat/bot-a%00",
            "/captain/api/chat/%ff",
            "/captain/../captain/api/meta",
            "/captain//api/meta",
            "//captain/api/meta",
        )
        for target in targets:
            with self.subTest(target=target):
                reply = self.home.call("GET", target)
                self.assertEqual((reply.status, reply.json), (404, {"error": "not_found"}))
        posts = (
            "/captain/asks/..%2F..%2Fx/rank",
            f"/captain/asks/{support.LEDGER_A}:3:..%2Fa42/fetch-proof",
            f"/captain/asks/{support.LEDGER_A}:3:A42/fetch-proof",
            "/captain/cards/fleet:..%2F..:3:card/answer",
            f"/captain/cards/fleet:{support.LEDGER_A}:3:card%2Fa/answer",
            "/captain/cards/%2Ftmp%2Fcard/answer",
        )
        for target in posts:
            with self.subTest(target=target):
                reply = self.home.call("POST", target, {"requestKey": "k" * 8})
                self.assertEqual(reply.status, 404)

    def test_a_target_that_is_not_a_plain_path_is_refused(self) -> None:
        for target in ("captain/api/meta", "http://example.test/", "/a b", "/a#b", "*"):
            with self.subTest(target=target):
                self.assertEqual(self.home.call("GET", target).status, 400)

    def test_unknown_query_keys_and_values_are_refused(self) -> None:
        targets = (
            "/captain/api/meta?path=/etc/hosts",
            "/captain/fleets?file=fleet-1.json",
            "/captain/api/chat/bot-a?before=../x",
            "/captain/api/chat/bot-a?before=a&before=b",
            "/captain/api/chat/bot-a?limit=5",
            "/captain/events?since=1",
            "/captain/cards?x",
        )
        for target in targets:
            with self.subTest(target=target):
                self.assertEqual(self.home.call("GET", target).status, 400)
        target = "/captain/api/preferences?theme=dark"
        reply = self.home.call("PUT", target, {"theme": "dark"})
        self.assertEqual(reply.status, 400)

    def test_an_encoded_id_reaches_the_same_route(self) -> None:
        plain = self.home.call("GET", "/captain/api/chat/bot-a")
        encoded = self.home.call("GET", "/captain/api/chat/bot%2Da")
        self.assertEqual((plain.status, encoded.status), (200, 200))
        target = f"/captain/cards/fleet%3A{support.LEDGER_A}%3A3%3Acard-a42-3/answer"
        body = {
            "rev": 3,
            "offerHash": "x",
            "pick": "A",
            "note": "",
            "requestKey": "k" * 8,
        }
        self.assertEqual(self.home.call("POST", target, body).json, {"error": "not_found"})

    def test_a_known_path_with_another_method_is_405(self) -> None:
        cases = (
            ("POST", "/captain/api/meta"),
            ("PUT", "/captain/fleets"),
            ("GET", "/captain/api/chat/bot-a/send"),
            ("GET", "/captain/api/session"),
            ("PUT", "/captain/api/session"),
            ("HEAD", "/captain/events"),
        )
        for method, target in cases:
            with self.subTest(target=target):
                reply = self.home.call(method, target, None)
                self.assertEqual(reply.status, 405)
        self.assertEqual(self.home.call("GET", "/captain/nothing").status, 404)
        self.assertEqual(self.home.call("GET", "/").status, 404)

    def test_head_answers_like_get_without_a_body(self) -> None:
        got = self.home.call("GET", "/captain/api/meta")
        head = self.home.call("HEAD", "/captain/api/meta")
        self.assertEqual((head.status, head.body), (200, b""))
        self.assertEqual(head.header("Content-Length"), str(len(got.body)))


class UploadTest(RouteCase):
    def _post(self, data: bytes, **changed: str) -> support.Reply:
        sent = {
            "Host": support.HOST,
            "Origin": support.ORIGIN,
            "Sec-Fetch-Site": "same-origin",
            "Cookie": f"{SESSION_COOKIE}={self.home.cookie}",
            "Content-Length": str(len(data)),
            "X-Csrf-Token": self.home.csrf,
            **changed,
        }
        return self.home.raw("POST", sent.pop("target", "/captain/media"), list(sent.items()), data)

    def test_a_picture_is_cleaned_kept_and_sent_beside_a_quote(self) -> None:
        reply = self._post(support.png())
        kept = reply.json
        self.assertEqual((reply.status, sorted(kept)), (200, sorted(support.contract()["shapes"]["upload"])))
        self.assertEqual((kept["mime"], kept["csrf"]), ("image/png", self.home.csrf))
        stored = self.home.call("GET", f"/captain/media/{kept['sha256']}").content()
        self.assertEqual((hashlib.sha256(stored).hexdigest(), len(stored)), (kept["sha256"], kept["size"]))
        self.assertNotIn(b"example.test", stored)
        source = self.home.say("bot-a", "the suite is green", "c1")
        picture = {"sha256": kept["sha256"], "mime": kept["mime"], "size": kept["size"], "name": "shot.png"}
        quote = {"id": source["id"], "text": "the suite"}
        sent = self.home.say("bot-a", "", "c2", quote=quote, attachments=[picture])
        self.assertEqual(sent["attachments"], [picture])
        self.assertEqual((sent["quote"]["id"], sent["quote"]["text"]), (source["id"], "the suite"))
        self.assertTrue(self.home.store.has_grant(kept["sha256"], "captain"))

    def test_an_upload_needs_the_csrf_header_a_session_and_a_body_within_the_limit(self) -> None:
        refusals = (
            ({"X-Csrf-Token": "0" * 32}, 403, "forbidden"),
            ({"target": "/captain/media?seat=bot-a"}, 400, "bad_request"),
            ({"Content-Length": "0"}, 400, "bad_request"),
            ({"Content-Length": "9"}, 400, "bad_request"),
            ({"Transfer-Encoding": "chunked"}, 400, "bad_request"),
            ({"Content-Length": str(MAX_MEDIA_BYTES + 1)}, 413, "too_large"),
            ({"Sec-Fetch-Site": "cross-site"}, 403, "forbidden"),
            ({"Cookie": ""}, 401, "session"),
        )
        for changed, status, code in refusals:
            with self.subTest(changed=changed):
                reply = self._post(b"x", **changed)
                self.assertEqual((reply.status, reply.json), (status, {"error": code}))
        self.assertIsNone(self.home.store.blob(hashlib.sha256(b"x").hexdigest()))
        self.assertEqual(self.home.call("GET", "/captain/media").status, 405)


class BundleTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.site = Path(folder.name)
        self.page = b"<!doctype html><script>start()</script><script src=/app.js></script>"
        (self.site / "index.html").write_bytes(self.page)
        (self.site / "app.js").write_bytes(b"start = () => 1;")
        (self.site / "chunk-ABCD1234.js").write_bytes(b"export {};")
        (self.site / "assets").mkdir()
        (self.site / "assets" / "app.css").write_bytes(b"body{}")
        (self.site / "assets" / "index-B-Xnnwyu.js").write_bytes(b"export {};")
        (self.site / ".env").write_bytes(b"hidden")
        (self.site / "notes.sh").write_bytes(b"hidden")
        (self.site / "captain").mkdir()
        (self.site / "captain" / "fleets.json").write_bytes(b"{}")
        (self.site / "link.js").symlink_to(self.site / ".env")
        self.home = support.Home(bundle=self.site)
        self.addCleanup(self.home.close)

    def test_the_page_is_served_for_the_root_and_the_app_paths(self) -> None:
        inline = hashlib.sha256(b"start()").digest()
        for target in ("/", "/queue", "/chat/bot-a", "/settings", "/index.html"):
            reply = self.home.call("GET", target)
            self.assertEqual((reply.status, reply.body), (200, self.page), target)
            self.assertEqual(reply.header("Content-Type"), "text/html; charset=utf-8")
            self.assertEqual(reply.header("Cache-Control"), "no-store")
            policy = reply.header("Content-Security-Policy") or ""
            self.assertTrue(policy.startswith("default-src 'self'; "))
            self.assertIn(f"'sha256-{base64.b64encode(inline).decode()}'", policy)
            self.assertEqual(reply.header("X-Content-Type-Options"), "nosniff")

    def test_files_are_served_by_path_with_their_own_cache_header(self) -> None:
        script = self.home.call("GET", "/app.js")
        self.assertEqual((script.status, script.body), (200, b"start = () => 1;"))
        self.assertEqual(script.header("Cache-Control"), "no-cache")
        self.assertEqual(script.header("Content-Type"), "text/javascript; charset=utf-8")
        chunk = self.home.call("GET", "/assets/index-B-Xnnwyu.js")
        self.assertIn("immutable", chunk.header("Cache-Control") or "")
        loose = self.home.call("GET", "/chunk-ABCD1234.js")
        self.assertEqual(loose.header("Cache-Control"), "no-cache")
        style = self.home.call("GET", "/assets/app.css")
        self.assertEqual((style.status, style.body), (200, b"body{}"))
        tag = script.header("ETag") or ""
        cached = self.home.call("GET", "/app.js", headers={"If-None-Match": tag})
        self.assertEqual((cached.status, cached.body), (304, b""))
        head = self.home.call("HEAD", "/app.js")
        self.assertEqual((head.status, head.body), (200, b""))

    def test_nothing_else_leaves_the_bundle_folder(self) -> None:
        targets = (
            "/.env",
            "/notes.sh",
            "/link.js",
            "/captain/fleets.json",
            "/../index.html",
            "/assets/../.env",
            "/assets/..%2F.env",
            "/%2e%2e/qd.db",
            "/missing.js",
            "/index.html?x=1",
        )
        for target in targets:
            with self.subTest(target=target):
                self.assertEqual(self.home.call("GET", target).status, 404)
        self.assertEqual(self.home.call("POST", "/", {}).status, 404)

    def test_the_static_site_still_checks_the_host(self) -> None:
        reply = self.home.raw("GET", "/", [("Host", "evil.example.test")])
        self.assertEqual(reply.status, 421)

    def test_a_folder_without_a_page_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(BundleRefusedError):
                Bundle.load(Path(folder))
            with self.assertRaises(BundleRefusedError):
                Bundle.load(Path(folder) / "missing")


if __name__ == "__main__":
    unittest.main()
