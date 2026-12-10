import json
import re
import stat
import unittest

import support
from localguard import (
    BOOTSTRAP_FILE,
    SESSION_COOKIE,
    BindRefused,
    check_bind,
    mint_bootstrap,
)
from localroutes import Request

GET_ROUTES = (
    "/captain/api/meta",
    "/captain/api/preferences",
    "/captain/fleets",
    "/captain/cards",
    "/captain/api/chats",
    "/captain/api/chat/bot-a",
    "/captain/media/" + "a" * 64,
    "/captain/events",
)
POST_ROUTES = (
    ("PUT", "/captain/api/preferences", {"theme": "dark"}),
    (
        "POST",
        f"/captain/cards/fleet:{support.LEDGER_A}:3:card-a42-3/answer",
        {"rev": 3, "offerHash": "x", "pick": "A", "note": "", "requestKey": "k" * 8},
    ),
    (
        "POST",
        f"/captain/asks/{support.LEDGER_A}:3:a42/rank",
        {"captainRank": 1, "requestKey": "k" * 8},
    ),
    (
        "POST",
        f"/captain/asks/{support.LEDGER_A}:3:a42/fetch-proof",
        {"proofSha256": "a" * 64, "requestKey": "k" * 8},
    ),
    ("POST", "/captain/api/chat/bot-a/send", {"text": "hello", "clientId": "c1"}),
    (
        "POST",
        "/captain/api/chat/bot-a/forward",
        {"fromSeatId": "bot-b", "messageId": "m1", "clientId": "c2"},
    ),
)


class GuardCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = support.Home()
        self.addCleanup(self.home.close)


class BindTest(unittest.TestCase):
    def test_only_the_loopback_address_is_accepted(self) -> None:
        self.assertEqual(check_bind("127.0.0.1"), "127.0.0.1")
        for host in ("0.0.0.0", "::", "", "192.0.2.10", "localhost", "::1", None):
            with self.subTest(host=host), self.assertRaises(BindRefused):
                check_bind(host)


class HostTest(GuardCase):
    def test_wrong_missing_and_duplicate_host_are_misdirected(self) -> None:
        cases: dict[str, list[tuple[str, str]]] = {
            "missing": [],
            "evil": [("Host", f"evil.example.test:{support.PORT}")],
            "other port": [("Host", "127.0.0.1:9")],
            "no port": [("Host", "127.0.0.1")],
            "upper": [("Host", f"LOCALHOST:{support.PORT}")],
            "duplicate": [("Host", support.HOST), ("host", support.HOST)],
            "two names": [("Host", support.HOST), ("Host", "evil.example.test")],
        }
        for name, headers in cases.items():
            with self.subTest(name=name):
                reply = self.home.raw("GET", "/captain/api/meta", headers)
                self.assertEqual(reply.status, 421)
                self.assertEqual(reply.json, {"error": "misdirected"})

    def test_both_loopback_names_reach_the_session_check(self) -> None:
        for host in (support.HOST, f"localhost:{support.PORT}"):
            reply = self.home.raw("GET", "/captain/api/meta", [("Host", host)])
            self.assertEqual(reply.status, 401)


class FetchTest(GuardCase):
    def _post(self, headers: dict[str, str | None]) -> support.Reply:
        sent = {
            "Host": support.HOST,
            "Origin": support.ORIGIN,
            "Sec-Fetch-Site": "same-origin",
            "Content-Type": "application/json",
            "Content-Length": "64",
        }
        for name, value in headers.items():
            if value is None:
                del sent[name]
            else:
                sent[name] = value
        request = Request(
            "POST",
            "/captain/api/session",
            tuple(sent.items()),
            support.forbidden_read,
        )
        response = self.home.app.handle(request)
        return support.Reply(response.status, response.headers, response.body, response)

    def test_unsafe_requests_need_origin_and_fetch_site_before_the_body(self) -> None:
        cases: dict[str, dict[str, str | None]] = {
            "no origin": {"Origin": None},
            "other origin": {"Origin": "http://evil.example.test"},
            "other port": {"Origin": "http://127.0.0.1:9"},
            "other name": {"Origin": f"http://localhost:{support.PORT}"},
            "null origin": {"Origin": "null"},
            "no site": {"Sec-Fetch-Site": None},
            "cross site": {"Sec-Fetch-Site": "cross-site"},
            "same site": {"Sec-Fetch-Site": "same-site"},
            "none": {"Sec-Fetch-Site": "none"},
        }
        for name, headers in cases.items():
            with self.subTest(name=name):
                reply = self._post(headers)
                self.assertEqual(reply.status, 403)
                self.assertEqual(reply.json, {"error": "forbidden"})
                self.assertFalse(reply.response.drain)

    def test_a_misdirected_post_does_not_read_the_body(self) -> None:
        reply = self._post({"Host": f"evil.example.test:{support.PORT}"})
        self.assertEqual(reply.status, 421)
        self.assertFalse(reply.response.drain)

    def test_the_stub_reader_fails_once_the_gate_is_passed(self) -> None:
        with self.assertRaises(AssertionError):
            self._post({})

    def test_safe_requests_from_another_site_are_refused(self) -> None:
        for site in ("cross-site", "same-site"):
            reply = self.home.call(
                "GET", "/captain/api/meta", headers={"Sec-Fetch-Site": site}
            )
            self.assertEqual((reply.status, reply.json), (403, {"error": "forbidden"}))
        reply = self.home.call(
            "GET", "/captain/api/meta", headers={"Origin": "http://evil.example.test"}
        )
        self.assertEqual(reply.status, 403)
        for site in ("same-origin", "none"):
            reply = self.home.call(
                "GET", "/captain/api/meta", headers={"Sec-Fetch-Site": site}
            )
            self.assertEqual(reply.status, 401)


class BootstrapTest(GuardCase):
    def test_the_token_is_128_bits_in_a_private_file(self) -> None:
        token = mint_bootstrap(self.home.home, self.home.clock)
        self.assertIsNotNone(re.fullmatch(r"[0-9a-f]{32}", token))
        path = self.home.home / BOOTSTRAP_FILE
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(path.read_text())["token"], token)
        other = mint_bootstrap(self.home.home, self.home.clock)
        self.assertNotEqual(token, other)

    def test_the_exchange_sets_a_strict_cookie_and_a_csrf_token(self) -> None:
        reply = self.home.login()
        self.assertEqual(reply.status, 200)
        self.assertEqual(set(reply.json), {"csrf"})
        cookie = reply.header("Set-Cookie") or ""
        self.assertIsNotNone(
            re.fullmatch(
                r"qd-local-session=[0-9a-f]{64}; HttpOnly; SameSite=Strict; Path=/",
                cookie,
            )
        )
        self.assertFalse((self.home.home / BOOTSTRAP_FILE).exists())
        self.assertEqual(self.home.call("GET", "/captain/api/meta").status, 200)

    def test_the_token_is_single_use(self) -> None:
        token = mint_bootstrap(self.home.home, self.home.clock)
        body = {"bootstrap": token}
        first = self.home.call("POST", "/captain/api/session", body, session=False)
        again = self.home.call("POST", "/captain/api/session", body, session=False)
        self.assertEqual((first.status, again.status), (200, 403))
        self.assertEqual(again.json, {"error": "forbidden"})
        self.assertIsNone(again.header("Set-Cookie"))

    def test_a_wrong_token_is_refused_and_the_real_one_still_works(self) -> None:
        token = mint_bootstrap(self.home.home, self.home.clock)
        for wrong in ("0" * 32, token[:-1], token.upper() + "g", 7, None):
            body = {"bootstrap": wrong}
            reply = self.home.call("POST", "/captain/api/session", body, session=False)
            self.assertEqual(reply.status, 403)
        body = {"bootstrap": token}
        reply = self.home.call("POST", "/captain/api/session", body, session=False)
        self.assertEqual(reply.status, 200)

    def test_the_token_expires_after_120_seconds(self) -> None:
        token = mint_bootstrap(self.home.home, self.home.clock)
        self.home.clock.advance(121)
        body = {"bootstrap": token}
        reply = self.home.call("POST", "/captain/api/session", body, session=False)
        self.assertEqual(reply.status, 403)
        self.assertFalse((self.home.home / BOOTSTRAP_FILE).exists())

    def test_a_token_file_others_can_read_is_not_honoured(self) -> None:
        token = mint_bootstrap(self.home.home, self.home.clock)
        (self.home.home / BOOTSTRAP_FILE).chmod(0o644)
        body = {"bootstrap": token}
        reply = self.home.call("POST", "/captain/api/session", body, session=False)
        self.assertEqual(reply.status, 403)

    def test_sessions_do_not_survive_a_restart(self) -> None:
        self.home.login()
        cookie = self.home.cookie
        self.home.reopen()
        self.home.cookie = cookie
        self.assertEqual(self.home.call("GET", "/captain/api/meta").status, 401)


class SessionTest(GuardCase):
    def test_every_captain_route_needs_the_cookie(self) -> None:
        for target in GET_ROUTES:
            with self.subTest(target=target):
                reply = self.home.call("GET", target)
                self.assertEqual(
                    (reply.status, reply.json), (401, {"error": "session"})
                )
        for method, target, body in POST_ROUTES:
            with self.subTest(target=target):
                reply = self.home.call(method, target, body)
                self.assertEqual(
                    (reply.status, reply.json), (401, {"error": "session"})
                )
                self.assertTrue(reply.response.drain)

    def test_a_made_up_or_doubled_cookie_is_no_session(self) -> None:
        self.home.login()
        good = f"{SESSION_COOKIE}={self.home.cookie}"
        cases = (
            f"{SESSION_COOKIE}={'0' * 64}",
            f"{good}; {good}",
            f"{SESSION_COOKIE}=",
            "other=1",
        )
        for cookie in cases:
            reply = self.home.call(
                "GET", "/captain/api/meta", headers={"Cookie": cookie}
            )
            self.assertEqual(reply.status, 401)
        reply = self.home.call(
            "GET", "/captain/api/meta", headers={"Cookie": f"other=1; {good}"}
        )
        self.assertEqual(reply.status, 200)

    def test_state_changes_need_the_csrf_token_of_the_session(self) -> None:
        self.home.login()
        for method, target, body in POST_ROUTES:
            for csrf in ("0" * 64, "", None, 5):
                with self.subTest(target=target, csrf=csrf):
                    sent = {**body, "csrf": csrf}
                    reply = self.home.call(method, target, sent, csrf=False)
                    self.assertEqual(
                        (reply.status, reply.json), (403, {"error": "forbidden"})
                    )
            with self.subTest(target=target, csrf="absent"):
                reply = self.home.call(method, target, body, csrf=False)
                self.assertEqual(reply.status, 403)

    def test_the_csrf_token_of_another_session_is_refused(self) -> None:
        self.home.login()
        first = self.home.csrf
        self.home.login()
        body = {"theme": "dark", "csrf": first}
        reply = self.home.call("PUT", "/captain/api/preferences", body, csrf=False)
        self.assertEqual(reply.status, 403)


class HeaderTest(GuardCase):
    def _replies(self) -> list[support.Reply]:
        self.home.register()
        blob = self.home.upload("bot-a", support.HTML_PAGE)
        replies = [
            self.home.call("GET", "/captain/api/meta", session=False),
            self.home.raw("GET", "/captain/api/meta", [("Host", "evil.example.test")]),
            self.home.call("OPTIONS", "/captain/api/meta"),
            self.home.call(
                "OPTIONS",
                "/captain/api/chat/bot-a/send",
                headers={
                    "Origin": "http://evil.example.test",
                    "Access-Control-Request-Method": "POST",
                },
            ),
            self.home.call("POST", "/captain/api/session", {"bootstrap": "0" * 32}),
            self.home.call("GET", "/nowhere"),
        ]
        self.home.login()
        replies.extend(self.home.call("GET", target) for target in GET_ROUTES)
        replies.append(self.home.call("GET", "/captain/media/" + blob["sha256"]))
        replies.extend(
            self.home.call(method, target, body) for method, target, body in POST_ROUTES
        )
        return replies

    def test_no_response_carries_a_cors_header(self) -> None:
        for reply in self._replies():
            names = [name.lower() for name, _ in reply.headers]
            self.assertFalse([name for name in names if name.startswith("access-")])

    def test_every_response_carries_the_three_fixed_headers(self) -> None:
        for reply in self._replies():
            self.assertIn("no-store", reply.header("Cache-Control") or "")
            self.assertEqual(reply.header("X-Content-Type-Options"), "nosniff")
            self.assertEqual(reply.header("Referrer-Policy"), "no-referrer")

    def test_options_is_answered_405(self) -> None:
        reply = self.home.call("OPTIONS", "/captain/api/meta")
        self.assertEqual(reply.status, 405)
        for method in ("DELETE", "PATCH", "TRACE"):
            self.assertEqual(self.home.call(method, "/captain/api/meta").status, 405)


class BodyTest(GuardCase):
    def setUp(self) -> None:
        super().setUp()
        self.home.login()
        self.payload = json.dumps({"theme": "dark", "csrf": self.home.csrf}).encode()

    def _put(self, changed: list[tuple[str, str]], drop: tuple[str, ...] = ()) -> int:
        headers = [
            ("Host", support.HOST),
            ("Origin", support.ORIGIN),
            ("Sec-Fetch-Site", "same-origin"),
            ("Cookie", f"{SESSION_COOKIE}={self.home.cookie}"),
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(self.payload))),
        ]
        kept = [pair for pair in headers if pair[0] not in drop]
        reply = self.home.raw(
            "PUT", "/captain/api/preferences", kept + changed, self.payload
        )
        return reply.status

    def test_a_plain_json_body_is_accepted(self) -> None:
        self.assertEqual(self._put([]), 200)
        typed = [("Content-Type", "application/json; charset=utf-8")]
        self.assertEqual(self._put(typed, ("Content-Type",)), 200)

    def test_transfer_encoding_is_refused(self) -> None:
        self.assertEqual(self._put([("Transfer-Encoding", "chunked")]), 400)

    def test_a_second_content_length_is_refused(self) -> None:
        self.assertEqual(self._put([("Content-Length", str(len(self.payload)))]), 400)
        self.assertEqual(self._put([], ("Content-Length",)), 400)
        self.assertEqual(
            self._put([("Content-Length", "-1")], ("Content-Length",)), 400
        )

    def test_a_body_over_one_mebibyte_is_too_large(self) -> None:
        headers = [
            ("Host", support.HOST),
            ("Origin", support.ORIGIN),
            ("Sec-Fetch-Site", "same-origin"),
            ("Cookie", f"{SESSION_COOKIE}={self.home.cookie}"),
            ("Content-Type", "application/json"),
            ("Content-Length", str(1024 * 1024 + 1)),
        ]
        request = Request(
            "PUT", "/captain/api/preferences", tuple(headers), support.forbidden_read
        )
        response = self.home.app.handle(request)
        self.assertEqual(response.status, 413)
        self.assertEqual(json.loads(response.body), {"error": "too_large"})

    def test_a_body_that_is_not_json_is_refused(self) -> None:
        for kind in ("text/plain", "application/x-www-form-urlencoded", "json"):
            self.assertEqual(
                self._put([("Content-Type", kind)], ("Content-Type",)), 400
            )
        self.assertEqual(self._put([], ("Content-Type",)), 400)
        for payload in (b"[1]", b"{", b"\xff\xfe", b"[" * 100_000):
            self.payload = payload
            self.assertEqual(self._put([]), 400)


if __name__ == "__main__":
    unittest.main()
