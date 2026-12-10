import contextlib
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import localguard
from localroutes import LocalApp, Request, Response

REQUEST_SECONDS = 30
POLL_SECONDS = 0.5
FAILURE = b'{"error":"bad_request"}'
VERBS = ("GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE", "CONNECT")
CLOSE_FLAG = "close_connection"


class LocalServer(ThreadingHTTPServer):
    def __init__(self, host: str, port: int, app: LocalApp, poll_seconds: float = POLL_SECONDS) -> None:
        self.app = app
        self._poll_seconds = poll_seconds
        self.stopping = threading.Event()
        self._thread: threading.Thread | None = None
        super().__init__((localguard.check_bind(host), port), LocalHandler)
        self.port = int(self.server_address[1])
        app.port = self.port

    def start(self) -> None:
        self._thread = threading.Thread(target=self.serve_forever, args=(self._poll_seconds,), daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.stopping.set()
        self.app.wake()
        if self._thread is not None:
            self.shutdown()
            self._thread.join(2.0)
            self._thread = None
        self.server_close()


class LocalHandler(BaseHTTPRequestHandler):
    timeout = REQUEST_SECONDS
    server: LocalServer

    def _stay_silent(self, *_details: object) -> None:
        return

    def _refuse(self, code: int, *_details: object) -> None:
        setattr(self, CLOSE_FLAG, True)
        with contextlib.suppress(OSError):
            self.send_response_only(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(FAILURE)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(FAILURE)

    def _write(self, response: Response) -> None:
        self.send_response_only(response.status)
        for name, value in response.headers:
            self.send_header(name, value)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(response.body)
        if response.stream is None:
            return
        self.wfile.flush()
        for chunk in response.stream(self.server.stopping):
            self.wfile.write(chunk)
            self.wfile.flush()

    def _serve(self) -> None:
        setattr(self, CLOSE_FLAG, True)
        headers = tuple(self.headers.items())
        request = Request(self.command, self.path, headers, self.rfile.read)
        response = self.server.app.handle(request)
        with contextlib.suppress(OSError):
            self._write(response)


def _attach(owner: type, members: Mapping[str, object]) -> None:
    for name, member in members.items():
        setattr(owner, name, member)


_attach(LocalServer, {"daemon_threads": False, "allow_reuse_address": True, "block_on_close": True})
_attach(
    LocalHandler,
    {
        "protocol_version": "HTTP/1.1",
        "default_request_version": "HTTP/1.0",
        "server_version": "qd-local",
        "sys_version": "",
        "log_message": LocalHandler._stay_silent,
        "send_error": LocalHandler._refuse,
        **{f"do_{verb}": LocalHandler._serve for verb in VERBS},
    },
)
