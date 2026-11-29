import contextlib
import io
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import common
from support import SafeTest

URL = "https://wake.example.invalid/canary-private-route?token=canary-url-value"
KEY_VALUE = "placeholder-canary-key-not-real"
TARGET = "standin-target"


class KeyEntryTests(SafeTest):
    def test_push_uses_only_stdin_and_discards_all_child_output(self):
        import wake_key_push
        captured = []
        def transport(argv, **kwargs):
            captured.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0)
        output = io.StringIO()
        with patch.dict(os.environ, {"QD_WAKE_URL": URL, "QD_WAKE_KEY": KEY_VALUE, "UNRELATED_SECRET": KEY_VALUE}), patch.object(wake_key_push.subprocess, "run", transport), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = wake_key_push.main(["bot-a", "--host", TARGET])
        self.assertEqual(result, 0)
        self.assertEqual(output.getvalue(), "QD_WAKE_KEY_SET bot=bot-a host=wake.example.invalid\n")
        self.assertEqual(len(captured), 1)
        argv, options = captured[0]
        self.assertEqual(argv, ["tailscale", "ssh", TARGET, "sudo", "-n", "python3", "-B", "-I", "/usr/local/lib/qd-wake/wake_key.py", "set", "bot-a"])
        self.assertEqual(json.loads(options["input"]), {"url": URL, "style": "bearer", "key": KEY_VALUE})
        for value in (URL, KEY_VALUE):
            self.assertFalse(value in repr(argv), "credential escaped into argv")
            self.assertFalse(value in repr(options["env"]), "credential escaped into child environment")
            self.assertFalse(value in output.getvalue(), "credential escaped into output")
        self.assertEqual(options["stdout"], subprocess.DEVNULL)
        self.assertEqual(options["stderr"], subprocess.DEVNULL)
        self.assertFalse(options.get("shell", False))
        self.assertEqual(list(self.directory.iterdir()), [])

    def server(self, arguments, raw=b""):
        import wake_key
        output = io.StringIO()
        with patch.object(wake_key, "ROOT_UID", os.getuid()), patch.object(common, "MAIL_GID", os.getgid()), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = wake_key.main(arguments, stdin=io.BytesIO(raw), root=self.directory / "server")
        self.assertFalse(URL in output.getvalue(), "URL escaped server output")
        self.assertFalse(KEY_VALUE in output.getvalue(), "key escaped server output")
        return result, output.getvalue()

    def test_root_set_and_status_write_private_sources_without_reading_key(self):
        raw = json.dumps({"url": URL, "style": "bearer", "key": KEY_VALUE}).encode()
        self.assertEqual(self.server(["set", "bot-a"], raw), (0, "wake.example.invalid\n"))
        root = self.directory / "server"
        target = root / "etc/quarterdeck/secrets/wake-sender/bot-a"
        hosts = root / "etc/quarterdeck/wake/hosts"
        self.assertEqual(json.loads(target.read_bytes()), {"url": URL, "style": "bearer", "key": KEY_VALUE})
        self.assertEqual(json.loads(hosts.read_bytes()), {"bot-a": {"host": "wake.example.invalid", "budget": "grok"}})
        for path in (target, hosts):
            self.assertEqual(path.stat().st_uid, os.getuid())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for suffix in ("etc/quarterdeck", "etc/quarterdeck/secrets", "etc/quarterdeck/secrets/wake-sender", "etc/quarterdeck/wake"):
            path = root / suffix
            self.assertEqual(path.stat().st_uid, os.getuid())
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        result, output = self.server(["status"])
        self.assertEqual(result, 0)
        self.assertIn(f"bot=bot-a present=yes owner={os.getuid()} mode=0600 host=wake.example.invalid\n", output)
        self.assertIn("inbound present=no owner=- mode=-\n", output)

    def test_inbound_generates_once_and_requires_explicit_replace(self):
        import base64
        import wake_key
        with patch.object(wake_key.secrets, "token_bytes", return_value=b"placeholder-inbound-bytes-test") as generate:
            self.assertEqual(self.server(["inbound"]), (0, "inbound present=yes\n"))
            path = self.directory / "server/etc/quarterdeck/secrets/wake-intake/inbound"
            before = path.read_bytes()
            self.assertEqual(before, base64.b64encode(b"placeholder-inbound-bytes-test"))
            self.assertEqual(generate.call_count, 1)
            self.assertEqual(self.server(["inbound"]), (1, "class=exists\n"))
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(generate.call_count, 1)
            self.assertEqual(self.server(["inbound", "--replace"]), (0, "inbound present=yes\n"))
            self.assertEqual(generate.call_count, 2)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(path.stat().st_uid, os.getuid())

    def test_commit_failure_after_each_rename_restores_old_pair_and_retries(self):
        import wake_key
        old = json.dumps({"url": "https://old.example.invalid/old", "style": "bearer", "key": "placeholder-old-key"}).encode()
        new = json.dumps({"url": URL, "style": "bearer", "key": KEY_VALUE}).encode()
        original_replace = os.replace
        for position in (1, 2):
            with self.subTest(position=position):
                self.directory = Path(self.temporary.name) / str(position)
                self.directory.mkdir()
                self.assertEqual(self.server(["set", "bot-a"], old)[0], 0)
                target = self.directory / "server/etc/quarterdeck/secrets/wake-sender/bot-a"
                hosts = self.directory / "server/etc/quarterdeck/wake/hosts"
                before = (target.read_bytes(), hosts.read_bytes())
                count = [0]
                def fail_after(source, destination, **kwargs):
                    result = original_replace(source, destination, **kwargs)
                    count[0] += 1
                    if count[0] == position:
                        raise OSError(KEY_VALUE + URL)
                    return result
                with patch.object(wake_key.os, "replace", fail_after):
                    result, output = self.server(["set", "bot-a"], new)
                self.assertEqual(result, 1)
                self.assertEqual(output, "class=io\n")
                self.assertTrue((target.read_bytes(), hosts.read_bytes()) == before, "failed set changed the old pair")
                self.assertEqual(self.server(["set", "bot-a"], new)[0], 0)
                self.assertEqual(json.loads(target.read_bytes())["url"], URL)
