import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parents[1] / "mail"))

import file_v1_adapter
import qd
import qd_connect
from fake_stalwart import FakeStalwart

ADAPTER = Path(file_v1_adapter.__file__).resolve()
BOT = "bot-a"
ITEM = "bot-a.apikey"
KEY = "API_" + "A" * 43
SESSION = "https://quarterdeck.example.test/.well-known/jmap"
JOIN = "https://quarterdeck.example.test"
FOLDERS_OPEN = "qd: connect folders too open (folders 0700, files 0600)\n"
CONFIG_INVALID = "qd: connect configuration is invalid\n"
KEY_UNREADABLE = "qd: connect key could not be read\n"
CATCH_ALL = "qd: request could not be completed\n"
REAL_INVOCATION = qd_connect.FileV1Adapter.invocation


def through_python(adapter, operation):
    argv, environment, cwd = REAL_INVOCATION(adapter, operation)
    return [sys.executable, "-B", *argv], environment, cwd


class SetupCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.written = 0
        self.keys = self.base / "keys"
        self.join = self.base / "join"
        self.keys.mkdir(mode=0o700)
        self.join.mkdir(mode=0o700)
        self.key = self.keys / ITEM
        self.pointer = self.join / "bot-a.pointer"
        self.registry = self.base / "adapters.json"
        self.private(self.key, KEY)
        self.private(self.pointer, self.pointer_text(ITEM))
        self.private(self.registry, self.registry_text(BOT))
        self.config = self.write_config(self.document())
        self.server = FakeStalwart([BOT, "bot-b", "captain"])
        self.server.keys[KEY] = BOT
        for patch in (
            mock.patch.object(qd_connect.FileV1Adapter, "invocation", through_python),
            mock.patch.object(qd_connect.qd_jmap, "HttpTransport", lambda: self.server),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def private(self, path, text):
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)

    def replace(self, path, text):
        path.unlink()
        self.private(path, text)

    def pointer_text(self, place):
        return json.dumps({"adapter": "file-v1", "place": place}, separators=(",", ":"), sort_keys=True) + "\n"

    def registry_text(self, bot):
        entry = {"adapter": "file-v1", "bot": bot, "root": str(self.keys), "item": ITEM, "pointer": str(self.pointer)}
        return json.dumps({"version": 1, "entries": {"primary": entry}})

    def document(self, **adapter):
        return {
            "format": 1,
            "session": SESSION,
            "join": JOIN,
            "adapter": {
                "name": "file-v1",
                "executable": str(ADAPTER),
                "registry": str(self.registry),
                "bot": BOT,
                "entry": "primary",
                **adapter,
            },
        }

    def write_config(self, document):
        self.written += 1
        path = self.base / f"connect-config-{self.written}.json"
        self.private(path, document if isinstance(document, str) else json.dumps(document))
        return path

    def chmod_for_this_test(self, path, mode):
        os.chmod(path, mode)
        self.addCleanup(os.chmod, path, 0o700 if path.is_dir() else 0o600)

    def run_cli(self, *argv, config=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
            code = qd.main(["--config", str(config if config is not None else self.config), *argv])
        for text in (out.getvalue(), err.getvalue()):
            self.assertNotIn(str(self.base), text)
            self.assertNotIn(KEY, text)
            self.assertNotIn("adapters.json", text)
            self.assertNotIn(ITEM, text)
        return code, out.getvalue(), err.getvalue()

    def assert_owed_prints(self, expected, config=None):
        self.assertEqual(self.run_cli("owed", config=config), (2, "", expected))


class WorkingSetupTests(SetupCase):
    def test_a_working_setup_still_answers_with_exit_zero(self):
        self.assertEqual(self.run_cli("wait", "--timeout", "0"), (0, "", ""))

    def test_a_down_mail_server_still_prints_the_catch_all(self):
        self.server.down = True
        self.assertEqual(self.run_cli("wait", "--timeout", "0"), (2, "", CATCH_ALL))

    def test_a_mail_refusal_after_a_good_setup_still_prints_the_catch_all(self):
        self.assertEqual(self.run_cli("ack", "no-such-message"), (2, "", CATCH_ALL))


class TooOpenTests(SetupCase):
    def test_a_0755_key_folder_where_the_client_checks_a_folder_names_the_modes(self):
        for folder in (self.keys, self.join):
            with self.subTest(folder=folder.name):
                os.chmod(folder, 0o755)
                try:
                    self.assert_owed_prints(FOLDERS_OPEN)
                finally:
                    os.chmod(folder, 0o700)
        self.assertEqual(self.run_cli("wait", "--timeout", "0"), (0, "", ""))

    def test_a_key_folder_open_to_the_group_or_others_names_the_modes(self):
        for mode in (0o770, 0o750, 0o701):
            with self.subTest(mode=oct(mode)):
                os.chmod(self.keys, mode)
                try:
                    self.assert_owed_prints(FOLDERS_OPEN)
                finally:
                    os.chmod(self.keys, 0o700)

    def test_a_0644_config_names_the_modes(self):
        for mode in (0o644, 0o640, 0o604):
            with self.subTest(mode=oct(mode)):
                os.chmod(self.config, mode)
                try:
                    self.assert_owed_prints(FOLDERS_OPEN)
                finally:
                    os.chmod(self.config, 0o600)

    def test_a_too_open_key_pointer_or_registry_file_names_the_modes(self):
        for path in (self.key, self.pointer, self.registry):
            with self.subTest(file=path.name):
                os.chmod(path, 0o644)
                try:
                    self.assert_owed_prints(FOLDERS_OPEN)
                finally:
                    os.chmod(path, 0o600)

    def test_a_file_linked_twice_names_the_modes(self):
        for path in (self.config, self.key, self.pointer, self.registry):
            with self.subTest(file=path.name):
                second = path.with_name("second-" + path.name)
                os.link(path, second)
                try:
                    self.assert_owed_prints(FOLDERS_OPEN)
                finally:
                    second.unlink()

    def test_every_read_side_command_names_the_modes(self):
        self.chmod_for_this_test(self.keys, 0o755)
        for argv, stdin in (
            (("owed",), ""),
            (("wait", "--timeout", "0"), ""),
            (("ack", "m-1"), ""),
            (("send", "--to", "bot-b", "--subject", "s", "--resend-id", "r1"), "body"),
            (("chat", "--resend-id", "r2"), "hello\n"),
        ):
            with self.subTest(command=argv[0]), mock.patch.object(sys, "stdin", io.StringIO(stdin)):
                self.assertEqual(self.run_cli(*argv), (2, "", FOLDERS_OPEN))
        self.assertEqual(self.server.requests, [])


class OtherSetupRefusalTests(SetupCase):
    def test_a_config_that_cannot_be_used_names_the_configuration(self):
        folder_config = self.base / "folder-config"
        folder_config.mkdir(mode=0o700)
        linked = self.base / "linked-config.json"
        linked.symlink_to(self.config)
        broken = (
            self.write_config("{not json"),
            self.write_config(json.dumps([1])),
            self.write_config({**self.document(), "extra": 1}),
            self.write_config(self.document(name="file-v2")),
            self.write_config({**self.document(), "session": "http://quarterdeck.example.test/.well-known/jmap"}),
            self.write_config({**self.document(), "join": "http://quarterdeck.example.test"}),
            self.write_config(self.document(executable="relative-adapter")),
            self.write_config(self.document(bot="Bot A")),
        )
        for config in (self.base / "absent-config.json", folder_config, linked, *broken):
            with self.subTest(config=config.name):
                self.assert_owed_prints(CONFIG_INVALID, config=config)
        self.assertEqual(self.server.requests, [])

    def test_a_key_that_cannot_be_read_names_the_key(self):
        cases = (
            ("missing key", lambda: self.key.unlink(), lambda: self.private(self.key, KEY)),
            ("not a key", lambda: self.replace(self.key, "NOT_A_KEY"), lambda: self.replace(self.key, KEY)),
            (
                "pointer to another place",
                lambda: self.replace(self.pointer, self.pointer_text("other.apikey")),
                lambda: self.replace(self.pointer, self.pointer_text(ITEM)),
            ),
            (
                "registry for another bot",
                lambda: self.replace(self.registry, self.registry_text("bot-b")),
                lambda: self.replace(self.registry, self.registry_text(BOT)),
            ),
            ("closed key folder", lambda: os.chmod(self.keys, 0o500), lambda: os.chmod(self.keys, 0o700)),
            ("read-only key file", lambda: os.chmod(self.key, 0o400), lambda: os.chmod(self.key, 0o600)),
        )
        for label, breaking, mending in cases:
            with self.subTest(case=label):
                breaking()
                try:
                    self.assert_owed_prints(KEY_UNREADABLE)
                finally:
                    mending()
        self.assertEqual(self.server.requests, [])
        self.assertEqual(self.run_cli("wait", "--timeout", "0"), (0, "", ""))

    def test_an_adapter_that_cannot_start_names_the_key(self):
        config = self.write_config(self.document(executable=str(self.base / "absent-adapter")))
        with mock.patch.object(qd_connect.FileV1Adapter, "invocation", REAL_INVOCATION):
            self.assert_owed_prints(KEY_UNREADABLE, config=config)


if __name__ == "__main__":
    unittest.main(verbosity=2)
