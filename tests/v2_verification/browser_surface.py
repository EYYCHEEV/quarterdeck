import json
import os
import pathlib
import select
import shutil
import subprocess
import time

import verification_contract as vc
from verification_contract import JSON, Op, Reply

HERE = pathlib.Path(__file__).resolve().parent
COOKIE_ENV = "QD_VERIFY_CAPTAIN_COOKIE"
BASE_URL_ENV = "QD_VERIFY_BASE_URL"
REPLY_TIMEOUT = 90.0


def browser_command(engine: str) -> tuple[str, ...]:
    node = os.environ.get("QD_NODE") or shutil.which("node") or "node"
    return (node, str(HERE / "browser_probe.mjs"), "--browser", engine, "--contract", str(HERE / "ui_contract.json"))


class BrowserSurface:
    def __init__(self, command: tuple[str, ...], base_url: str, cookie: str = "") -> None:
        self._command = command
        self._environment = {**os.environ, BASE_URL_ENV: base_url, COOKIE_ENV: cookie}
        self._process: subprocess.Popen[bytes] | None = None
        self._buffer = b""

    def close(self) -> None:
        process, self._process, self._buffer = self._process, None, b""
        if process is None:
            return
        if process.stdin is not None:
            process.stdin.close()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        if process.stdout is not None:
            process.stdout.close()

    def request(self, op: Op) -> Reply:
        try:
            line = self._round_trip(json.dumps(op).encode("utf-8") + b"\n")
        except OSError as error:
            self.close()
            return Reply(0, "unsupported", {"reason": f"browser probe failed: {type(error).__name__}"})
        if not line:
            self.close()
            return Reply(0, "unsupported", {"reason": "browser probe gave no answer"})
        try:
            parsed: JSON = json.loads(line.decode("utf-8"))
        except ValueError:
            return Reply(0, "unsupported", {"reason": "browser probe answer is not JSON"})
        return vc.reply_from_json(parsed)

    def _start(self) -> subprocess.Popen[bytes]:
        if self._process is None or self._process.poll() is not None:
            self._buffer = b""
            self._process = subprocess.Popen(
                list(self._command),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                env=self._environment,
                bufsize=0,
            )
        return self._process

    def _round_trip(self, request: bytes) -> bytes:
        process = self._start()
        if process.stdin is None or process.stdout is None:
            return b""
        process.stdin.write(request)
        process.stdin.flush()
        deadline = time.monotonic() + REPLY_TIMEOUT
        while b"\n" not in self._buffer:
            ready, _, _ = select.select([process.stdout], [], [], max(0.0, deadline - time.monotonic()))
            chunk = os.read(process.stdout.fileno(), 65536) if ready else b""
            if not chunk:
                return b""
            self._buffer += chunk
        line, _, self._buffer = self._buffer.partition(b"\n")
        return line
