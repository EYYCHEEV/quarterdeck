import contextlib
import io
import json
import os
import stat
import subprocess
from pathlib import Path
from unittest.mock import patch

import test_key_entry as fixtures
from support import SafeTest


class KeyFailureTests(SafeTest):
    server = fixtures.KeyEntryTests.server

    def push(self, environment, transport=None, arguments=None):
        import wake_key_push
        output = io.StringIO()
        with patch.dict(os.environ, environment, clear=True), patch.object(wake_key_push.subprocess, "run", transport or self.forbidden), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = wake_key_push.main(arguments or ["bot-a", "--host", fixtures.TARGET])
        for canary in (fixtures.URL, fixtures.KEY_VALUE):
            self.assertFalse(canary in output.getvalue(), "credential escaped into an error or traceback")
        return result, output.getvalue()

    def payload(self, url=fixtures.URL, key=fixtures.KEY_VALUE):
        return json.dumps({"url": url, "style": "bearer", "key": key}).encode()

    def test_missing_unresolved_and_invalid_environment_refuses_without_a_process(self):
        values = ({}, {"QD_WAKE_URL": fixtures.URL}, {"QD_WAKE_KEY": fixtures.KEY_VALUE}, {"QD_WAKE_URL": "op://placeholder/item/url", "QD_WAKE_KEY": fixtures.KEY_VALUE}, {"QD_WAKE_URL": fixtures.URL, "QD_WAKE_KEY": "op://placeholder/item/key"}, {"QD_WAKE_URL": fixtures.URL, "QD_WAKE_KEY": "x" * 4097}, {"QD_WAKE_URL": fixtures.URL, "QD_WAKE_KEY": "bad\nkey"})
        for environment in values:
            with self.subTest(case=list(environment)):
                result, output = self.push(environment)
                self.assertEqual(result, 1)
                self.assertRegex(output, r"\Aclass=(credentials|invalid-body)\n\Z")
        environment = {"QD_WAKE_URL": fixtures.URL, "QD_WAKE_KEY": fixtures.KEY_VALUE}
        for arguments in (["bot-a"], ["bot-a", "--host", "-option"], ["bot-a", "--host", "host;command"], ["bot-a", "--host", "host\ncommand"], ["../bot-a", "--host", "host"]):
            result, output = self.push(environment, arguments=arguments)
            self.assertEqual((result, output), (1, "class=usage\n"))
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_transport_failure_exception_and_timeout_never_echo_remote_output(self):
        environment = {"QD_WAKE_URL": fixtures.URL, "QD_WAKE_KEY": fixtures.KEY_VALUE}
        for failure in (OSError(fixtures.KEY_VALUE + fixtures.URL), subprocess.TimeoutExpired([fixtures.URL], 30, output=fixtures.KEY_VALUE), None):
            def transport(argv, **options):
                for canary in (fixtures.URL, fixtures.KEY_VALUE):
                    self.assertFalse(canary in repr(argv))
                    self.assertFalse(canary in repr(options["env"]))
                self.assertEqual(options["stdout"], subprocess.DEVNULL)
                self.assertEqual(options["stderr"], subprocess.DEVNULL)
                if failure is not None:
                    raise failure
                return subprocess.CompletedProcess(argv, 99, fixtures.KEY_VALUE, fixtures.URL)
            self.assertEqual(self.push(environment, transport), (1, "class=transport\n"))
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_shared_url_refusal_set_is_enforced_at_both_boundaries(self):
        import common
        import wake_key
        import wake_key_push
        self.assertIs(wake_key.endpoint, common.endpoint)
        self.assertIs(wake_key_push.endpoint, common.endpoint)
        values = ("http://wake.example.invalid/x", "https://USER:placeholder@wake.example.invalid/x", "https://wake.example.invalid:80/x", "https://Wake.example.invalid/x", "https://wake.example.invalid./x", "https://wake.example.invalid:/x", "https://wake.example.invalid/x#", "https://wake.example.invalid/x#f", "https://wake.example.invalid\\@other.invalid/x", "https://wake.example.invalid\n/x", "https://127.0.0.1/x", "https://127.1/x", "https://2130706433/x", "https://0177.0.0.1/x", "https://0x7f000001/x", "https://0x7f.1/x", "https://[::1]/x", "https://[::ffff:127.0.0.1]/x", "https://[fe80::1%25eth0]/x", "https://-bad.invalid/x", "https://bad..invalid/x", "https://a_underscore.invalid/x", "https://%77ake.invalid/x")
        for index, url in enumerate(values):
            with self.subTest(case=index):
                environment = {"QD_WAKE_URL": url, "QD_WAKE_KEY": fixtures.KEY_VALUE}
                self.assertEqual(self.push(environment), (1, "class=refused-url\n"))
                self.assertEqual(self.server(["set", "bot-a"], self.payload(url)), (1, "class=refused-url\n"))
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_bad_json_oversize_fields_and_read_errors_keep_old_files(self):
        self.assertEqual(self.server(["set", "bot-a"], self.payload())[0], 0)
        target = self.directory / "server/etc/quarterdeck/secrets/wake-sender/bot-a"
        hosts = self.directory / "server/etc/quarterdeck/wake/hosts"
        before = (target.read_bytes(), hosts.read_bytes())
        values = (b"{", b"x" * 16385, b"[]", b"null", b'{"url":"x","url":"y","style":"bearer","key":"z"}', json.dumps({"url": fixtures.URL, "style": "signed", "key": fixtures.KEY_VALUE}).encode(), json.dumps({"url": fixtures.URL, "style": "bearer", "key": fixtures.KEY_VALUE, "extra": fixtures.KEY_VALUE}).encode(), self.payload(key="x" * 4097), self.payload(key="bad\nkey"))
        for index, raw in enumerate(values):
            with self.subTest(case=index):
                result, output = self.server(["set", "bot-a"], raw)
                self.assertEqual((result, output), (1, "class=invalid-body\n"))
                self.assertTrue((target.read_bytes(), hosts.read_bytes()) == before, "invalid body changed existing files")
        import wake_key
        class Broken:
            def read(self, count):
                raise OSError(fixtures.URL + fixtures.KEY_VALUE)
        output = io.StringIO()
        with patch.object(wake_key, "ROOT_UID", os.getuid()), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = wake_key.main(["set", "bot-a"], stdin=Broken(), root=self.directory / "server")
        self.assertEqual((result, output.getvalue()), (1, "class=io\n"))
        self.assertTrue((target.read_bytes(), hosts.read_bytes()) == before)

    def test_stdin_read_is_bounded_and_nonroot_never_reads_it(self):
        import wake_key
        calls = []
        class Measured:
            def read(self, count):
                calls.append(count)
                return b"x" * count
        output = io.StringIO()
        with patch.object(wake_key, "ROOT_UID", os.getuid()), contextlib.redirect_stdout(output):
            result = wake_key.main(["set", "bot-a"], stdin=Measured(), root=self.directory / "server")
        self.assertEqual(calls, [16385])
        self.assertEqual((result, output.getvalue()), (1, "class=invalid-body\n"))
        calls.clear()
        output = io.StringIO()
        with patch.object(wake_key.os, "geteuid", return_value=wake_key.ROOT_UID + 1), contextlib.redirect_stdout(output):
            result = wake_key.main(["set", "bot-a"], stdin=Measured(), root=self.directory / "server")
        self.assertEqual((result, output.getvalue()), (1, "class=permissions\n"))
        self.assertEqual(calls, [])

    def test_links_at_each_file_and_parent_are_refused_without_following(self):
        for index, suffix in enumerate(("etc/quarterdeck/secrets/wake-sender/bot-a", "etc/quarterdeck/secrets/wake-sender", "etc/quarterdeck/secrets", "etc/quarterdeck/wake/hosts", "etc/quarterdeck/wake", "etc/quarterdeck")):
            with self.subTest(case=index):
                self.directory = Path(self.temporary.name) / str(index)
                self.directory.mkdir()
                self.assertEqual(self.server(["set", "bot-a"], self.payload())[0], 0)
                path = self.directory / "server" / suffix
                saved = path.with_name(path.name + ".preserved")
                path.rename(saved)
                path.symlink_to(saved, target_is_directory=saved.is_dir())
                result, output = self.server(["set", "bot-a"], self.payload())
                self.assertEqual(result, 1)
                self.assertRegex(output, r"\Aclass=(refused-path|io)\n\Z")
                self.assertTrue(path.is_symlink(), "helper replaced a refused link")
                self.assertTrue(saved.exists())

    def test_all_write_boundaries_before_and_after_keep_old_pair_and_retry(self):
        import wake_key
        old = self.payload("https://old.example.invalid/old", "placeholder-old")
        base = Path(self.temporary.name)
        self.directory = base / "baseline"
        self.directory.mkdir()
        self.assertEqual(self.server(["set", "bot-a"], old)[0], 0)
        counts = {}
        for name in ("fchmod", "fsync", "link", "replace"):
            original = getattr(os, name)
            with patch.object(wake_key.os, name, wraps=original) as counted:
                self.assertEqual(self.server(["set", "bot-a"], self.payload())[0], 0)
            counts[name] = counted.call_count
        for name, count in counts.items():
            original = getattr(os, name)
            for position in range(1, count + 1):
                for after in (False, True):
                    with self.subTest(operation=name, position=position, after=after):
                        self.directory = base / f"{name}-{position}-{after}"
                        self.directory.mkdir()
                        self.assertEqual(self.server(["set", "bot-a"], old)[0], 0)
                        target = self.directory / "server/etc/quarterdeck/secrets/wake-sender/bot-a"
                        hosts = self.directory / "server/etc/quarterdeck/wake/hosts"
                        before = (target.read_bytes(), hosts.read_bytes())
                        observed = [0]
                        def interrupted(*args, **kwargs):
                            observed[0] += 1
                            fail = observed[0] == position
                            if fail and not after:
                                raise OSError(fixtures.KEY_VALUE + fixtures.URL)
                            result = original(*args, **kwargs)
                            if fail:
                                raise OSError(fixtures.KEY_VALUE + fixtures.URL)
                            return result
                        with patch.object(wake_key.os, name, interrupted):
                            result, output = self.server(["set", "bot-a"], self.payload())
                        self.assertEqual((result, output), (1, "class=io\n"))
                        self.assertTrue((target.read_bytes(), hosts.read_bytes()) == before, "failed write changed old pair")
                        self.assertEqual(self.server(["set", "bot-a"], self.payload())[0], 0)
                        for path in (self.directory / "server/etc/quarterdeck").rglob("*"):
                            self.assertEqual(path.stat().st_mode & 0o777, 0o700 if path.is_dir() else 0o600)

    def test_first_install_failure_quarantines_only_its_new_files(self):
        import wake_key
        original = os.replace
        count = [0]
        def interrupted(*args, **kwargs):
            count[0] += 1
            if count[0] == 2:
                raise OSError(fixtures.KEY_VALUE)
            return original(*args, **kwargs)
        with patch.object(wake_key.os, "replace", interrupted):
            self.assertEqual(self.server(["set", "bot-a"], self.payload()), (1, "class=io\n"))
        target = self.directory / "server/etc/quarterdeck/secrets/wake-sender/bot-a"
        hosts = self.directory / "server/etc/quarterdeck/wake/hosts"
        self.assertFalse(target.exists())
        self.assertFalse(hosts.exists())
        self.assertEqual(self.server(["set", "bot-a"], self.payload())[0], 0)

    def test_rollback_failure_is_reported_then_a_retry_reaches_new_pair(self):
        import wake_key
        self.assertEqual(self.server(["set", "bot-a"], self.payload("https://old.example.invalid/x", "placeholder-old"))[0], 0)
        original = os.replace
        count = [0]
        def interrupted(*args, **kwargs):
            count[0] += 1
            if count[0] in {2, 3}:
                raise OSError(fixtures.URL + fixtures.KEY_VALUE)
            return original(*args, **kwargs)
        with patch.object(wake_key.os, "replace", interrupted):
            self.assertEqual(self.server(["set", "bot-a"], self.payload()), (1, "class=rollback\n"))
        self.assertEqual(self.server(["set", "bot-a"], self.payload())[0], 0)
        self.assertEqual(self.server(["status"])[0], 0)

    def test_status_opens_no_key_content_and_preserves_other_bots(self):
        import wake_key
        self.assertEqual(self.server(["set", "bot-b"], self.payload("https://bot-b.example.invalid/x", "placeholder-bot-b"))[0], 0)
        self.assertEqual(self.server(["set", "bot-a"], self.payload())[0], 0)
        with patch.object(wake_key.secrets, "token_bytes", return_value=b"placeholder-fixed-entropy"):
            self.assertEqual(self.server(["inbound"])[0], 0)
        original = os.open
        def no_key_reads(path, *args, **kwargs):
            if path in {"bot-a", "bot-b", "inbound"}:
                self.fail("status opened key content")
            return original(path, *args, **kwargs)
        with patch.object(wake_key.os, "open", no_key_reads):
            result, output = self.server(["status"])
        self.assertEqual(result, 0)
        self.assertIn("host=bot-b.example.invalid", output)
        self.assertIn("host=wake.example.invalid", output)
        self.assertIn("inbound present=yes", output)
        hosts = json.loads((self.directory / "server/etc/quarterdeck/wake/hosts").read_bytes())
        self.assertEqual(set(hosts), {"bot-b", "bot-a"})

    def test_wrong_file_mode_owner_or_state_is_refused_and_kept(self):
        import wake_key
        from types import SimpleNamespace
        self.assertEqual(self.server(["set", "bot-a"], self.payload())[0], 0)
        target = self.directory / "server/etc/quarterdeck/secrets/wake-sender/bot-a"
        before = target.read_bytes()
        target.chmod(0o644)
        self.assertEqual(self.server(["set", "bot-a"], self.payload()), (1, "class=permissions\n"))
        self.assertTrue(target.read_bytes() == before)
        target.chmod(0o600)
        original = os.stat
        def wrong_owner(path, *args, **kwargs):
            info = original(path, *args, **kwargs)
            if path == "bot-a":
                return SimpleNamespace(st_mode=info.st_mode, st_uid=os.getuid() + 1)
            return info
        with patch.object(wake_key.os, "stat", wrong_owner):
            self.assertEqual(self.server(["set", "bot-a"], self.payload()), (1, "class=permissions\n"))
        hosts = self.directory / "server/etc/quarterdeck/wake/hosts"
        hosts.write_bytes(b"{placeholder-corrupt")
        self.assertEqual(self.server(["set", "bot-a"], self.payload()), (1, "class=invalid-state\n"))
        self.assertEqual(hosts.read_bytes(), b"{placeholder-corrupt")
        self.assertTrue(target.read_bytes() == before)

    def test_failed_inbound_generation_or_link_does_not_change_old_key(self):
        import wake_key
        with patch.object(wake_key.secrets, "token_bytes", return_value=b"placeholder-fixed-entropy"):
            self.assertEqual(self.server(["inbound"])[0], 0)
        path = self.directory / "server/etc/quarterdeck/secrets/wake-intake/inbound"
        before = path.read_bytes()
        with patch.object(wake_key.secrets, "token_bytes", side_effect=OSError(fixtures.KEY_VALUE)):
            self.assertEqual(self.server(["inbound", "--replace"]), (1, "class=io\n"))
        self.assertTrue(path.read_bytes() == before)
        preserved = path.with_name("inbound.preserved")
        path.rename(preserved)
        path.symlink_to(preserved)
        with patch.object(wake_key.secrets, "token_bytes", side_effect=self.forbidden):
            self.assertEqual(self.server(["inbound", "--replace"]), (1, "class=refused-path\n"))
        self.assertTrue(path.is_symlink())
        self.assertTrue(preserved.read_bytes() == before)
