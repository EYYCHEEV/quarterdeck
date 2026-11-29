import base64
import hashlib
import importlib
import json
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
CANARY = b"placeholder-admin-canary-wake-2c-only"
COMMAND = ["/usr/bin/docker", "exec", "-i", "--user", "2200:2200", "quarterdeck-helper-1", "/bin/sh", "-s"]


class ManagementFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="wake-2c-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.calls = []
        self.observed = []
        self.status = 200
        self.payload = None
        self.chunks = None
        self.chunk_delays = []
        self.before_answer = None
        self.headers = {}
        self.runtime = self.root / "var/lib/quarterdeck-helper/runtime.json"
        self.credential = self.root / "run/quarterdeck-admin/credential"
        self.credential.parent.mkdir(parents=True, mode=0o700)
        self.credential.write_bytes(CANARY)
        self.credential.chmod(0o600)
        code = ROOT.parent / "helper/management_transport.py"
        raw = code.read_bytes()
        if hashlib.sha256(raw).hexdigest() != "f4f9fe39c0472efd5d0bac580b94b59fbf0aacac50c8f0c6d33f0a22a161e19f":
            raise RuntimeError("helper source pin mismatch")
        target = self.root / "opt/quarterdeck/helper/management_transport.py"
        target.parent.mkdir(parents=True, mode=0o700)
        target.write_bytes(raw)
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *arguments):
                return

            def do_GET(self):
                try:
                    self.answer(None)
                except (BrokenPipeError, ConnectionResetError):
                    return

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                try:
                    self.answer(json.loads(body))
                except (BrokenPipeError, ConnectionResetError):
                    return

            def answer(self, body):
                expected = "Basic " + base64.b64encode(b"captain:" + CANARY).decode()
                owner.observed.append({"method": self.command, "path": self.path, "auth_ok": self.headers.get("Authorization") == expected, "body": body})
                if owner.before_answer is not None:
                    owner.before_answer(body)
                raw = owner.payload
                if raw is None:
                    if body is None:
                        raw = b"{}"
                    else:
                        method = body["methodCalls"][0][0]
                        if method == "x:WebHook/get":
                            result = {"list": [{"id": "one", "enable": False, "signatureKey": {"@type": "File", "filePath": "/placeholder/inbound"}}]}
                        else:
                            result = {"created": {"qd-wake": {"id": "new"}}, "updated": {"one": None}, "destroyed": ["one"]}
                        raw = json.dumps({"methodResponses": [[method, result, "wake"]]}).encode()
                self.send_response(owner.status)
                for name, value in owner.headers.items():
                    self.send_header(name, value)
                if owner.chunks is None:
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                else:
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    chunks = owner.chunks
                    delays = owner.chunk_delays
                    for index, chunk in enumerate(chunks):
                        if index < len(delays):
                            time.sleep(delays[index])
                        self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.runtime.parent.mkdir(parents=True, mode=0o700)
        self.runtime.write_text(json.dumps({"management": {"username": "captain", "address": self.server.server_address[0], "port": self.server.server_address[1]}, "paths": {"adminSecret": "/run/quarterdeck-admin/credential"}}))
        self.runtime.chmod(0o600)
        original_connect = socket.create_connection
        original_resolve = socket.getaddrinfo

        def connect(address, *args, **kwargs):
            if tuple(address) != self.server.server_address:
                raise AssertionError("unexpected network destination")
            return original_connect(address, *args, **kwargs)

        def resolve(host, port, *args, **kwargs):
            if (host, port) != self.server.server_address:
                raise AssertionError("unexpected DNS destination")
            return original_resolve(host, port, *args, **kwargs)

        for name, replacement in (("subprocess.run", self.forbidden), ("subprocess.Popen", self.forbidden), ("socket.create_connection", connect), ("socket.getaddrinfo", resolve)):
            guard = patch(name, replacement)
            guard.start()
            self.addCleanup(guard.stop)

    @staticmethod
    def forbidden(*args, **kwargs):
        raise AssertionError("unreplaced process boundary")

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        if self.thread.is_alive():
            raise AssertionError("stand-in listener did not stop")

    def execute(self, arguments, **options):
        self.calls.append((list(arguments), options))
        if list(arguments) != COMMAND or options.get("timeout") != 20 or options.get("env") != {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}:
            raise AssertionError("management process contract mismatch")
        raw = options["input"]
        prefix = b"exec 3<<'QD_WAKE_MANAGEMENT_REQUEST'\n"
        marker = b"\nQD_WAKE_MANAGEMENT_REQUEST\n"
        if not raw.startswith(prefix):
            raise AssertionError("management request carrier mismatch")
        encoded, remainder = raw[len(prefix):].split(marker, 1)
        if remainder != b"exec /usr/local/bin/python3 -B -I - <<'QD_WAKE_MANAGEMENT_PROGRAM'\n" + (ROOT / "runner/helper_request.py").read_bytes() + b"\nQD_WAKE_MANAGEMENT_PROGRAM\n":
            raise AssertionError("management program is not fixed")
        request = json.loads(base64.b64decode(encoded, validate=True))
        helper = importlib.import_module("runner.helper_request")
        try:
            body = helper.perform(request, root=self.root)
            output = json.dumps({"body": base64.b64encode(body).decode()}).encode()
            return subprocess.CompletedProcess(arguments, 0, output, b"")
        except Exception:
            return subprocess.CompletedProcess(arguments, 1, b'{"class":"4xx"}', b"")
