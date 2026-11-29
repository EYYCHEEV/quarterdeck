import base64
import contextlib
import http.client
import io
import json
import os
import subprocess
from unittest.mock import patch

from common import Refused
from runner.operations import Management
from management_support import CANARY, ManagementFixture


class CredentialTests(ManagementFixture):
    def refused(self):
        api = Management(command=self.execute)
        with self.assertRaises(Refused) as failure:
            api.health()
        self.assertEqual(str(failure.exception), "4xx")
        self.assertEqual(self.observed, [])

    def test_missing_credential_is_refused(self):
        self.credential.unlink()
        self.refused()

    def test_unreadable_credential_is_refused(self):
        self.credential.chmod(0)
        self.refused()

    def test_wrong_mode_credential_is_refused(self):
        self.credential.chmod(0o644)
        self.refused()

    def test_linked_credential_is_refused(self):
        os.link(self.credential, self.credential.with_name("other"))
        self.refused()

    def test_symlink_credential_is_refused(self):
        target = self.credential.with_name("owned-target")
        self.credential.rename(target)
        self.credential.symlink_to(target)
        self.refused()

    def test_existing_helper_password_format_is_retained(self):
        for raw in (b"", b"word\n", b"two words", b"x" * 513, b"\x80"):
            self.credential.write_bytes(raw)
            self.refused()

    def test_credentials_do_not_enter_arguments_environment_stdin_or_output(self):
        output = io.StringIO()
        api = Management(command=self.execute)
        with patch.dict(os.environ, {"UNRELATED_PLACEHOLDER": CANARY.decode()}, clear=True), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            self.assertTrue(api.health())
        self.assertEqual(output.getvalue(), "")
        for arguments, options in self.calls:
            self.assertNotIn(CANARY.decode(), repr(arguments))
            self.assertNotIn(CANARY.decode(), repr(options["env"]))
            self.assertNotIn(CANARY, options["input"])
        self.assertNotIn(CANARY.decode(), repr(vars(api)))

    def test_reflected_credentials_are_refused_without_output(self):
        self.payload = CANARY
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            with self.assertRaises(Refused) as failure:
                Management(command=self.execute).health()
        self.assertEqual(str(failure.exception), "4xx")
        self.assertEqual(output.getvalue(), "")

    def test_nonloopback_or_bad_runtime_is_refused_before_connect(self):
        original = json.loads(self.runtime.read_text())
        cases = [
            {"address": "192.0.2.1"},
            {"port": True},
            {"port": 80},
            {"username": "bad:name"},
        ]
        for change in cases:
            runtime = json.loads(json.dumps(original))
            runtime["management"].update(change)
            self.runtime.write_text(json.dumps(runtime))
            self.refused()

    def test_redirects_and_non200_are_refused(self):
        for status in (301, 307, 401, 500):
            self.status = status
            self.headers = {"Location": "http://never-contact.example.invalid/"}
            with self.assertRaises(Refused):
                Management(command=self.execute).health()
        self.assertEqual(len(self.observed), 4)

    def test_oversized_response_is_refused(self):
        self.payload = b"x" * 1048577
        with self.assertRaises(Refused):
            Management(command=self.execute).health()

    def test_invalid_or_duplicate_response_json_is_refused(self):
        for raw in (b"invalid", b'{"methodResponses":[],"methodResponses":[]}'):
            self.payload = raw
            with self.assertRaises(Refused):
                Management(command=self.execute).objects()

    def test_wrong_method_or_call_id_is_refused(self):
        for response in (("wrong", {}, "wake"), ("x:WebHook/get", {}, "other")):
            self.payload = json.dumps({"methodResponses": [response]}).encode()
            with self.assertRaises(Refused):
                Management(command=self.execute).objects()

    def test_existing_create_update_remove_and_failure_checks_remain(self):
        api = Management(command=self.execute)
        self.assertEqual(api.create({"enable": False}), "new")
        api.update("one", {"enable": True})
        api.remove("one")
        self.assertTrue(all(item["auth_ok"] for item in self.observed))
        failures = [
            (lambda: api.create({}), {"notCreated": {"qd-wake": {}}}),
            (lambda: api.update("one", {}), {"notUpdated": {"one": {}}}),
            (lambda: api.remove("one"), {"destroyed": []}),
        ]
        for operation, result in failures:
            self.payload = json.dumps({"methodResponses": [["x:WebHook/set", result, "wake"]]}).encode()
            with self.assertRaises(Refused):
                operation()

    def test_socket_is_twelve_and_host_backstop_stays_twenty_seconds(self):
        real = http.client.HTTPConnection
        timeouts = []

        def connection(*args, **kwargs):
            timeouts.append(kwargs["timeout"])
            return real(*args, **kwargs)

        with patch("runner.helper_request.http.client.HTTPConnection", side_effect=connection):
            self.assertTrue(Management(command=self.execute).health())
        self.assertEqual(timeouts, [12])
        self.assertEqual(self.calls[0][1]["timeout"], 20)

    def test_process_failure_timeout_and_bad_output_are_fixed(self):
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds

        for error in (OSError(CANARY.decode()), subprocess.TimeoutExpired("stand-in", 20, output=CANARY)):
            def execute(*args, **kwargs):
                raise error
            with self.assertRaises(Refused) as failure:
                Management(command=execute, clock=lambda: now[0], sleep=sleep).health()
            self.assertEqual(str(failure.exception), "4xx")
        for raw in (CANARY, b'{"body":"!"}', b'{"class":"4xx"}', json.dumps({"body": base64.b64encode(b"x" * 1048577).decode()}).encode()):
            def execute(arguments, **kwargs):
                return subprocess.CompletedProcess(arguments, 0, raw, CANARY)
            with self.assertRaises(Refused) as failure:
                Management(command=execute).health()
            self.assertEqual(str(failure.exception), "4xx")
