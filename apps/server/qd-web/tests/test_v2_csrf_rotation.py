import importlib
import json
import os
import sys
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
support: Any = importlib.import_module("v2_support")
hosted: Any = importlib.import_module("test_v2_http")
approval_app: Any = importlib.import_module("approval_app")
approval_security: Any = importlib.import_module("approval_security")
auth_bridge: Any = importlib.import_module("auth_bridge")
invite_prompt: Any = importlib.import_module("invite_prompt")
HOST = "qd.example.test"
ORIGIN = f"https://{HOST}"
FETCH_PATH = support.ASK_PATH + "/fetch-proof"
BACKGROUND_READS = ("/captain/fleets", "/captain/api/chats", "/captain/api/meta")
SPENT = (401, {"error": "session"})


def approval_service() -> tuple[Any, Any] | None:
    server = support.lane_paths.SERVER
    if server is None:
        return None
    folders = [str(Path(server) / name) for name in ("approval", "captain-app")]
    sys.path.extend(folders)
    try:
        return (
            importlib.import_module("captain_auth"),
            importlib.import_module("captain_auth_socket"),
        )
    finally:
        for folder in folders:
            sys.path.remove(folder)


class RotatedTokenTests(hosted.HostedCase):
    def new_gate(self) -> Any:
        modules = approval_service()
        if modules is None:
            self.skipTest("the approval service is not in the lane tree")
        captain_auth, captain_auth_socket = modules
        folder = self.root / "approval"
        folder.mkdir(mode=0o700)
        self.session_clock = support.Clock(self.clock.now)
        state = approval_security.ApprovalState(
            folder / "state.sqlite", support.SEED, clock=self.session_clock
        )
        captain_auth._authority = None
        captain_auth.install(state, mock.Mock())
        self.addCleanup(setattr, captain_auth, "_authority", None)
        approval = approval_app.ApprovalApplication(
            state,
            captain_auth,
            mock.Mock(),
            invite_prompt.ReleaseConfig(None, None, None, ORIGIN),
            trusted_proxy="127.0.0.1",
            public_origin=ORIGIN,
        )
        socket_path = folder / "auth" / "auth.sock"
        socket_path.parent.mkdir()
        os.chmod(socket_path.parent, 0o2770)
        service = captain_auth_socket.CaptainAuthSocketService(
            captain_auth,
            approval,
            socket_path,
            expected_uid=os.getuid(),
            socket_mode=0o660,
            socket_gid=os.getgid(),
        )
        service.start()
        self.addCleanup(service.close)
        session = state.start_identity_session("captain-1")
        self.cookie = f"__Host-qd-approval={session}"
        return auth_bridge.SocketApprovalGate(
            auth_bridge.ApprovalAuthClient(str(socket_path))
        )

    def setUp(self) -> None:
        super().setUp()
        machine = support.enrol(self.store, "m-1")
        document = {"session_nonce": "nonce-one", "snapshot": support.snapshot(5)}
        synced = self.hosted.bots.handle(
            "POST",
            "/bot/fleet/snapshot",
            support.bearer_headers(machine),
            json.dumps(document).encode(),
        )
        self.assertEqual(synced.status, 200)
        self.serve()

    def ask(self, method: str, path: str, document: Any = None) -> tuple[int, Any]:
        headers = {
            "Cookie": self.cookie,
            "X-Forwarded-For": "198.51.100.20",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": HOST,
        }
        body = None
        if document is not None:
            body = json.dumps(document).encode()
            headers.update({"Content-Type": "application/json", "Origin": ORIGIN})
        status, _, raw = self.call(method, path, body, headers)
        return status, json.loads(raw)

    def fetch(self, request_key: str, csrf: str) -> tuple[int, Any]:
        document = {
            "proofSha256": support.PROOF,
            "requestKey": request_key,
            "csrf": csrf,
        }
        return self.ask("POST", FETCH_PATH, document)

    def test_a_rotated_token_outlives_25_background_reads_and_stays_single_use(
        self,
    ) -> None:
        status, meta = self.ask("GET", "/captain/api/meta")
        self.assertEqual(status, 200, meta)
        status, first = self.fetch("req-0001", meta["csrf"])
        self.assertEqual(status, 200, first)
        for turn in range(25):
            self.session_clock.now += 3
            path = BACKGROUND_READS[turn % len(BACKGROUND_READS)]
            status, body = self.ask("GET", path)
            self.assertEqual(status, 200, (path, body))
        status, second = self.fetch("req-0002", first["csrf"])
        self.assertEqual(status, 200, second)
        self.session_clock.now += approval_security.AUTH_WINDOW + 1
        self.assertEqual(self.fetch("req-0003", meta["csrf"]), SPENT)
        self.assertEqual(self.fetch("req-0003", first["csrf"]), SPENT)
        status, third = self.fetch("req-0003", second["csrf"])
        self.assertEqual(status, 200, third)
