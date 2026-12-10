import json
import socket
import tempfile
import unittest
from pathlib import Path

import support
from localguard import BindRefused, mint_bootstrap
from localhttp import LocalServer
from localmain import Runtime


def exchange(port: int, raw: bytes, *, finish: bool = True) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5.0) as client:
        client.sendall(raw)
        if finish:
            client.shutdown(socket.SHUT_WR)
        heard = b""
        while chunk := client.recv(65536):
            heard += chunk
    return heard


def split(raw: bytes) -> tuple[int, dict[str, str], bytes]:
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.lower()] = value.strip()
    return int(lines[0].split(" ")[1]), headers, body


class BindTest(unittest.TestCase):
    def test_the_server_refuses_every_address_but_loopback(self) -> None:
        home = support.Home()
        self.addCleanup(home.close)
        for host in ("0.0.0.0", "::", "", "192.0.2.10", "localhost", "::1"):
            with self.subTest(host=host), self.assertRaises(BindRefused):
                LocalServer(host, 0, home.app)

    def test_the_runtime_refuses_them_before_it_touches_the_home(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder) / "home"
            for host in ("0.0.0.0", "::", "", "198.51.100.7", "localhost"):
                with self.subTest(host=host), self.assertRaises(BindRefused):
                    Runtime(home, Path(folder) / "sfleet", port=0, host=host)
            self.assertFalse(home.exists())


class ServerCase(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.runtime = Runtime(
            self.root / "home", self.root / "sfleet", port=0, poll_seconds=0.02
        )
        self.runtime.start()
        self.addCleanup(self.runtime.stop)
        self.port = self.runtime.server.port
        self.host = f"127.0.0.1:{self.port}"
        self.cookie = ""
        self.csrf = ""

    def _request(
        self,
        method: str,
        target: str,
        body: support.Json | None = None,
        *,
        host: str | None = None,
        extra: str = "",
        finish: bool = True,
    ) -> tuple[int, dict[str, str], bytes]:
        lines = [f"{method} {target} HTTP/1.1", f"Host: {host or self.host}"]
        payload = b""
        if method not in ("GET", "HEAD"):
            lines.append(f"Origin: http://{self.host}")
            lines.append("Sec-Fetch-Site: same-origin")
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            lines.append("Content-Type: application/json")
            lines.append(f"Content-Length: {len(payload)}")
        if self.cookie:
            lines.append(f"Cookie: qd-local-session={self.cookie}")
        if extra:
            lines.append(extra)
        raw = "\r\n".join(lines).encode("latin-1") + b"\r\n\r\n" + payload
        return split(exchange(self.port, raw, finish=finish))

    def _login(self) -> None:
        token = mint_bootstrap(self.root / "home")
        status, headers, body = self._request(
            "POST", "/captain/api/session", {"bootstrap": token}
        )
        self.assertEqual(status, 200)
        self.cookie = headers["set-cookie"].partition(";")[0].partition("=")[2]
        self.csrf = json.loads(body)["csrf"]


class ListenTest(ServerCase):
    def test_the_listener_is_bound_to_loopback_only(self) -> None:
        bound = self.runtime.server.socket.getsockname()
        self.assertEqual(bound[0], "127.0.0.1")
        self.assertEqual(self.runtime.app.port, bound[1])

    def test_a_wrong_host_is_misdirected(self) -> None:
        for host in (f"evil.example.test:{self.port}", "127.0.0.1", "127.0.0.1:1"):
            status, headers, body = self._request("GET", "/captain/api/meta", host=host)
            self.assertEqual(
                (status, json.loads(body)), (421, {"error": "misdirected"})
            )
            self.assertEqual(headers["cache-control"], "no-store")
            self.assertEqual(headers["x-content-type-options"], "nosniff")
            self.assertEqual(headers["referrer-policy"], "no-referrer")
        raw = b"GET /captain/api/meta HTTP/1.1\r\n\r\n"
        self.assertEqual(split(exchange(self.port, raw))[0], 421)
        doubled = (
            f"GET /captain/api/meta HTTP/1.1\r\nHost: {self.host}\r\n"
            f"Host: {self.host}\r\n\r\n"
        )
        self.assertEqual(split(exchange(self.port, doubled.encode()))[0], 421)

    def test_a_cross_site_post_is_answered_before_its_body_arrives(self) -> None:
        raw = (
            f"POST /captain/api/session HTTP/1.1\r\nHost: {self.host}\r\n"
            "Origin: http://evil.example.test\r\nSec-Fetch-Site: cross-site\r\n"
            "Content-Type: application/json\r\nContent-Length: 4096\r\n\r\n"
        )
        status, headers, body = split(exchange(self.port, raw.encode(), finish=False))
        self.assertEqual((status, json.loads(body)), (403, {"error": "forbidden"}))
        self.assertEqual(headers["connection"], "close")
        self.assertNotIn("set-cookie", headers)

    def test_a_missing_fetch_site_is_refused_the_same_way(self) -> None:
        raw = (
            f"POST /captain/api/session HTTP/1.1\r\nHost: {self.host}\r\n"
            f"Origin: http://{self.host}\r\n"
            "Content-Type: application/json\r\nContent-Length: 4096\r\n\r\n"
        )
        status, _, _ = split(exchange(self.port, raw.encode(), finish=False))
        self.assertEqual(status, 403)

    def test_a_session_is_opened_and_used_over_http(self) -> None:
        status, _, body = self._request("GET", "/captain/api/meta")
        self.assertEqual((status, json.loads(body)), (401, {"error": "session"}))
        self._login()
        status, headers, body = self._request("GET", "/captain/api/meta")
        meta = json.loads(body)
        self.assertEqual(
            (status, meta["mode"], meta["csrf"]), (200, "local", self.csrf)
        )
        self.assertEqual(headers["content-type"], "application/json")
        self.assertEqual(headers["content-length"], str(len(body)))
        self.assertFalse(
            [name for name in headers if name.startswith("access-control")]
        )
        change = {"theme": "dark", "csrf": self.csrf}
        status, _, body = self._request("PUT", "/captain/api/preferences", change)
        self.assertEqual(
            (status, json.loads(body)["preferences"]), (200, {"theme": "dark"})
        )

    def test_a_session_less_post_is_answered_401(self) -> None:
        status, _, body = self._request(
            "PUT", "/captain/api/preferences", {"theme": "dark", "csrf": "x"}
        )
        self.assertEqual((status, json.loads(body)), (401, {"error": "session"}))

    def test_a_refusal_does_not_wait_for_a_promised_body(self) -> None:
        cases = (("PUT /captain/api/preferences", 401), ("POST /captain/nowhere", 404))
        for line, wanted in cases:
            raw = (
                f"{line} HTTP/1.1\r\nHost: {self.host}\r\n"
                f"Origin: http://{self.host}\r\nSec-Fetch-Site: same-origin\r\n"
                "Content-Type: application/json\r\nContent-Length: 100\r\n\r\n"
            )
            with self.subTest(line=line):
                heard = exchange(self.port, raw.encode(), finish=False)
                status, headers, _ = split(heard)
                self.assertEqual((status, headers["connection"]), (wanted, "close"))

    def test_options_and_unknown_methods_get_no_cors_answer(self) -> None:
        for method in ("OPTIONS", "DELETE", "PATCH"):
            status, headers, _ = self._request(
                method,
                "/captain/api/meta",
                extra="Access-Control-Request-Method: POST",
            )
            self.assertEqual(status, 405)
            self.assertFalse([name for name in headers if name.startswith("access-")])
        status, headers, _ = self._request("BREW", "/captain/api/meta")
        self.assertEqual(status, 501)
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        self.assertEqual(split(exchange(self.port, b"nonsense\r\n\r\n"))[0], 400)

    def test_the_event_stream_needs_the_cookie_and_carries_events(self) -> None:
        status, _, _ = self._request("GET", "/captain/events")
        self.assertEqual(status, 401)
        self._login()
        raw = (
            f"GET /captain/events HTTP/1.1\r\nHost: {self.host}\r\n"
            f"Cookie: qd-local-session={self.cookie}\r\n"
            "Last-Event-ID: 987654\r\n\r\n"
        )
        with socket.create_connection(("127.0.0.1", self.port), timeout=5.0) as client:
            client.sendall(raw.encode())
            reader = client.makefile("rb")
            head = b""
            while not head.endswith(b"\r\n\r\n"):
                head += reader.readline()
            status, headers, _ = split(head)
            self.assertEqual(
                (status, headers["content-type"]), (200, "text/event-stream")
            )
            self.assertNotIn("content-length", headers)
            first = [reader.readline() for _ in range(4)]
            self.assertEqual(first[1], b"event: reset_required\n")
            self.runtime.store.set_preference("theme", "light")
            second = [reader.readline() for _ in range(4)]
            self.assertEqual(
                second[1:],
                [b"event: preferences\n", b'data: {"theme":"light"}\n', b"\n"],
            )
            reader.close()

    def test_media_is_served_over_http_with_a_range(self) -> None:
        self._login()
        blob = self.runtime.blobs.ingest(
            lambda count: b"0123456789"[:count], 10, "seat:bot-a", clean=False
        )
        target = f"/captain/media/{blob.sha256}"
        status, headers, body = self._request("GET", target, extra="Range: bytes=2-5")
        self.assertEqual((status, body), (206, b"2345"))
        self.assertEqual(headers["content-range"], "bytes 2-5/10")
        self.assertEqual(
            headers["content-security-policy"], support.contract()["mediaCsp"]
        )
        self.cookie = ""
        status, _, _ = self._request("GET", target, extra="Range: bytes=2-5")
        self.assertEqual(status, 401)

    def test_the_root_is_404_without_a_bundle(self) -> None:
        status, _, body = self._request("GET", "/")
        self.assertEqual((status, json.loads(body)), (404, {"error": "not_found"}))


if __name__ == "__main__":
    unittest.main()
