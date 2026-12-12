from __future__ import annotations

import os
import tempfile
import unittest
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import application
import approval_app
import approval_security
import auth_bridge
import captain_auth_socket
import invite_prompt
import oidc
from test_signin_support import production_sign_in

SESSION_COOKIE = "__Host-qd-approval"
ORIGIN = "https://approval.example.invalid"
READ_PATHS = ("/captain/api/chats", "/captain/api/meta", "/captain/media/" + "ab" * 32, "/captain/fleets")
READ_BURST = 2 * approval_security.AUTH_SESSION_LIMIT + 1


class Clock:
    def __init__(self, value: float = 1_000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


class FakeOidc:
    def authorization_url(self, **parameters: object) -> str:
        return "https://identity.example.invalid/auth?" + urlencode(
            {"state": parameters["state"], "nonce": parameters["nonce"], "code_challenge": parameters["challenge"]}
        )

    def exchange_code(self, code: str, _verifier: str, _nonce: str, *, auth_started: float) -> oidc.FreshIdentity:
        if code != "accepted-code":
            raise approval_security.ApprovalRefusedError("stand-in refusal")
        return oidc.FreshIdentity("captain-subject", auth_started)


class Backend:
    def pending(self) -> list[dict[str, str | float]]:
        return []

    def invites(self) -> list[dict[str, str | float | None]]:
        return []

    def create_invite(self, _bot_name: str | None) -> dict[str, str | float | None]:
        raise AssertionError("not expected")

    def cancel_invite(self, _invite_id: str) -> bool:
        raise AssertionError("not expected")

    def approve(self, _code: str) -> bool:
        raise AssertionError("not expected")

    def refuse(self, _code: str) -> bool:
        raise AssertionError("not expected")


def private_folder(test: unittest.TestCase) -> Path:
    temporary = tempfile.TemporaryDirectory()
    test.addCleanup(temporary.cleanup)
    base = Path(temporary.name)
    base.chmod(0o700)
    return base


class ReadOnlyPolicyTests(unittest.TestCase):
    def test_get_and_head_are_read_only_and_every_other_method_is_not(self) -> None:
        for method in ("GET", "HEAD"):
            for path in (*READ_PATHS, "/captain/api/chats?after=7", "/captain/pending"):
                with self.subTest(method=method, path=path):
                    self.assertTrue(approval_security.is_read_only(method, path))
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "get"):
            with self.subTest(method=method):
                self.assertFalse(approval_security.is_read_only(method, "/captain/api/chats"))

    def test_the_step_up_page_is_never_read_only(self) -> None:
        for path in (approval_security.STEP_UP_PATH, approval_security.STEP_UP_PATH + "?next=/captain/chat"):
            for method in ("GET", "HEAD"):
                with self.subTest(method=method, path=path):
                    self.assertFalse(approval_security.is_read_only(method, path))


class SessionCheckBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.state = approval_security.ApprovalState(
            private_folder(self) / "state.sqlite", bytes([75]) * 32, clock=self.clock
        )
        self.token = self.session()

    def session(self) -> str:
        token = self.state.start_identity_session("captain-subject")
        assert token is not None
        return token

    def read(self, token: str) -> bytes | None:
        return self.state.authorize_session(token, read_only=True)

    def test_sixty_one_rapid_read_only_checks_pass_and_leave_the_write_budget_whole(self) -> None:
        self.assertGreater(READ_BURST, 60)
        for _ in range(READ_BURST):
            self.assertIsNotNone(self.read(self.token))
        for _ in range(approval_security.AUTH_SESSION_LIMIT):
            self.assertIsNotNone(self.state.authorize_session(self.token))
        with self.assertRaises(approval_security.ApprovalRateLimitedError):
            self.state.authorize_session(self.token)

    def test_a_write_burst_throttles_at_the_strict_cap_while_reads_keep_passing(self) -> None:
        for _ in range(approval_security.AUTH_SESSION_LIMIT):
            self.assertIsNotNone(self.state.authorize_session(self.token))
        for _ in range(3):
            with self.assertRaises(approval_security.ApprovalRateLimitedError):
                self.state.authorize_session(self.token)
        self.assertIsNotNone(self.read(self.token))
        self.clock.value += approval_security.AUTH_WINDOW
        self.assertIsNotNone(self.state.authorize_session(self.token))

    def test_read_only_checks_stop_at_their_own_cap_and_resume_after_the_window(self) -> None:
        for _ in range(approval_security.AUTH_SESSION_READ_LIMIT):
            self.assertIsNotNone(self.read(self.token))
        with self.assertRaises(approval_security.ApprovalRateLimitedError):
            self.read(self.token)
        self.assertIsNotNone(self.state.authorize_session(self.token))
        self.clock.value += approval_security.AUTH_WINDOW
        self.assertIsNotNone(self.read(self.token))

    def test_read_only_checks_never_count_toward_the_global_write_cap(self) -> None:
        others = [self.session() for _ in range(4)]
        for _ in range(approval_security.AUTH_SESSION_READ_LIMIT):
            self.assertIsNotNone(self.read(self.token))
        per_session = approval_security.AUTH_GLOBAL_LIMIT // 5
        for token in (self.token, *others):
            for _ in range(per_session):
                self.assertIsNotNone(self.state.authorize_session(token))
        with self.assertRaises(approval_security.ApprovalRateLimitedError):
            self.state.authorize_session(others[0])
        self.assertIsNotNone(self.read(others[0]))

    def test_an_unknown_session_is_refused_the_same_way_for_reads_and_writes(self) -> None:
        unknown = "A" * 43
        self.assertIsNone(self.read(unknown))
        self.assertIsNone(self.state.authorize_session(unknown))
        self.assertIsNone(self.read("not a token"))


class SocketSessionCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        base = private_folder(self)
        self.state = approval_security.ApprovalState(base / "state.sqlite", b"s" * 32)
        self.sign_in = production_sign_in(self.state, FakeOidc())
        self.app = approval_app.ApprovalApplication(
            self.state,
            self.sign_in,
            Backend(),
            invite_prompt.ReleaseConfig(
                "https://releases.example.invalid/quarterdeck_mcp-1.2.3-py3-none-any.whl",
                "1.2.3",
                "ab" * 32,
                ORIGIN,
            ),
            trusted_proxy="proxy.internal",
            public_origin=ORIGIN,
        )
        socket_folder = base / "captain-auth"
        socket_folder.mkdir()
        socket_folder.chmod(0o2770)
        service = captain_auth_socket.CaptainAuthSocketService(
            self.sign_in,
            self.app,
            socket_folder / "auth.sock",
            expected_uid=os.getuid(),
            socket_mode=0o660,
            socket_gid=os.getgid(),
        )
        service.start()
        self.addCleanup(service.close)
        self.gate = auth_bridge.SocketApprovalGate(auth_bridge.ApprovalAuthClient(str(socket_folder / "auth.sock")))
        self.cookie = f"{SESSION_COOKIE}={self.login()}"

    @staticmethod
    def request(
        method: str, path: str, *, cookie: str | None = None, origin: str | None = None
    ) -> approval_app.Request:
        headers = {
            "X-Forwarded-For": "198.51.100.20",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "approval.example.invalid",
        }
        if cookie:
            headers["Cookie"] = cookie
        if origin:
            headers["Origin"] = origin
        return approval_app.Request(method, path, headers, bytearray(), "proxy.internal")

    @staticmethod
    def cookie_value(response: approval_app.Response, name: str) -> str:
        values: SimpleCookie = SimpleCookie()
        for header, value in response.headers:
            if header.lower() == "set-cookie":
                values.load(value)
        return values[name].value

    def login(self) -> str:
        started = self.app.handle(self.request("GET", "/captain/login"))
        browser = self.cookie_value(started, "__Host-qd-login")
        device = self.cookie_value(started, "__Host-qd-device")
        state = parse_qs(urlsplit(dict(started.headers)["Location"]).query, strict_parsing=True)["state"][0]
        completed = self.app.handle(
            self.request(
                "GET",
                f"/captain/oidc/callback?code=accepted-code&state={state}",
                cookie=f"__Host-qd-login={browser}; __Host-qd-device={device}",
            )
        )
        return self.cookie_value(completed, SESSION_COOKIE)

    def read(self, path: str) -> auth_bridge.SessionGrant:
        return self.gate.authenticate(self.request("GET", path, cookie=self.cookie))

    def post(self, csrf: str) -> auth_bridge.SessionGrant:
        return self.gate.authorize_post(
            self.request("POST", "/captain/api/chat", cookie=self.cookie, origin=ORIGIN), csrf
        )

    def test_reconnect_media_and_polling_reads_pass_then_a_post_burst_is_throttled(self) -> None:
        for index in range(READ_BURST):
            self.read(READ_PATHS[index % len(READ_PATHS)])
        grant = self.read(READ_PATHS[0])
        posted = 0
        with self.assertRaises(application.SessionRefused):
            for _ in range(approval_security.AUTH_SESSION_LIMIT + 1):
                grant = self.post(grant.csrf)
                posted += 1
        self.assertGreater(posted, 0)
        self.assertLessEqual(posted, approval_security.AUTH_SESSION_LIMIT)
        self.read(READ_PATHS[0])

    def test_a_step_up_burst_is_throttled_at_the_strict_cap(self) -> None:
        step_up = approval_security.STEP_UP_PATH + "?next=/captain/chat"
        statuses = [
            self.app.handle(self.request("GET", step_up, cookie=self.cookie)).status
            for _ in range(approval_security.AUTH_SESSION_LIMIT + 1)
        ]
        self.assertEqual(statuses[:-1], [303] * approval_security.AUTH_SESSION_LIMIT)
        self.assertEqual(statuses[-1], 429)
        self.read(READ_PATHS[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
