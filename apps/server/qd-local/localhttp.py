import contextlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import localguard
from localroutes import BODY_BYTES, LENGTH, LocalApp, Request, Response

REQUEST_SECONDS = 30
POLL_SECONDS = 0.5
FAILURE = b'{"error":"bad_request"}'


class LocalServer(ThreadingHTTPServer):
    daemon_threads = False
    block_on_close = True
    allow_reuse_address = True

    def __init__(
        self, host: str, port: int, app: LocalApp, poll_seconds: float = POLL_SECONDS
    ) -> None:
        self.app = app
        self._poll_seconds = poll_seconds
        self.stopping = threading.Event()
        self._thread: threading.Thread | None = None
        super().__init__((localguard.check_bind(host), port), LocalHandler)
        self.port = int(self.server_address[1])
        app.port = self.port

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self.serve_forever, args=(self._poll_seconds,), daemon=True
        )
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
    protocol_version = "HTTP/1.1"
    default_request_version = "HTTP/1.0"
    server_version = "qd-local"
    sys_version = ""
    timeout = REQUEST_SECONDS
    server: LocalServer

    def log_message(self, *_details: object) -> None:
        return

    def send_error(self, code: int, *_details: object) -> None:
        self.close_connection = True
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

    def _unread(self, taken: int) -> int:
        lengths = localguard.header_values(self.headers.items(), "content-length")
        if len(lengths) != 1 or LENGTH.fullmatch(lengths[0]) is None:
            return 0
        return max(0, int(lengths[0]) - taken)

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
        taken = [0]

        def read(count: int) -> bytes:
            data = self.rfile.read(count)
            taken[0] += len(data)
            return data

        self.close_connection = True
        headers = tuple(self.headers.items())
        request = Request(self.command, self.path, headers, read)
        response = self.server.app.handle(request)
        with contextlib.suppress(OSError):
            unread = self._unread(taken[0])
            if response.drain and 0 < unread <= BODY_BYTES:
                self.rfile.read(unread)
            self._write(response)

    do_GET = _serve
    do_HEAD = _serve
    do_POST = _serve
    do_PUT = _serve
    do_DELETE = _serve
    do_PATCH = _serve
    do_OPTIONS = _serve
    do_TRACE = _serve
    do_CONNECT = _serve
