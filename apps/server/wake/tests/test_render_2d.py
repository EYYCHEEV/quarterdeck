import copy
import hashlib
import importlib
import json
import subprocess
from pathlib import Path

import install_host
from common import Refused
from support import SafeTest

ROOT = Path(__file__).parents[1]
TEMPLATE = ROOT / "install" / "config.template.json"
BASE = [
    "docker", "compose", "-p", "quarterdeck",
    "-f", "/srv/quarterdeck/compose.yml", "-f", "/srv/quarterdeck/compose.override.yml", "-f", "/srv/quarterdeck/compose.qd-wake.json",
]
LOOK = {
    "project": "quarterdeck",
    "mail_service": "stalwart",
    "helper_service": "helper",
    "files": [{"path": "/srv/quarterdeck/compose.yml", "sha256": "11" * 32}, {"path": "/srv/quarterdeck/compose.override.yml", "sha256": "22" * 32}],
    "mount_targets": ["/etc/stalwart", "/opt/stalwart"],
    "mount_path": "/run/qd-wake-mail",
    "overlay_path": "/srv/quarterdeck/compose.qd-wake.json",
}


class ConfigTemplate(SafeTest):
    def setUp(self):
        super().setUp()
        self.module = importlib.import_module("install.config")

    def sample(self):
        return dict(install_host.config(self), stalwart_address="192.0.2.3", recipients={}, classes={})

    def test_the_template_names_every_field_the_validator_knows(self):
        template = json.loads(TEMPLATE.read_text())
        self.assertEqual(set(template), set(self.module.REQUIRED) | set(self.module.OPTIONAL))
        self.assertEqual(
            set(self.module.REQUIRED),
            {
                "mail_address", "mail_subnet", "resolver", "broker_uid", "port", "bots", "intake_url", "restart_command", "stalwart_inbound_file",
                "mail_container", "helper_container", "compose_project", "helper_service", "helper_image_id", "mail_copy_dir", "compose_files",
            },
        )

    def test_the_template_as_it_stands_is_refused(self):
        with self.assertRaises(Refused):
            self.module.validate(json.loads(TEMPLATE.read_text()))

    def test_the_template_names_bots_only_by_placeholder(self):
        self.assertEqual(json.loads(TEMPLATE.read_text())["bots"], ["bot-a", "bot-b", "bot-c"])

    def test_a_complete_config_is_accepted(self):
        self.module.validate(self.sample())
        value = self.sample()
        value["restart_command"] = [["docker", "compose", "up"], ["docker", "compose", "up", "helper"]]
        self.module.validate(value)

    def test_each_missing_required_field_is_refused(self):
        for field in self.module.REQUIRED:
            with self.subTest(field=field):
                value = self.sample()
                del value[field]
                with self.assertRaises(Refused):
                    self.module.validate(value)

    def test_bad_values_are_refused(self):
        cases = (
            ("helper_image_id", "latest"), ("helper_image_id", "sha256:abc"), ("mail_copy_dir", "run/qd-wake-mail"), ("mail_copy_dir", "/run/qd-wake-mail/"),
            ("stalwart_inbound_file", "/run/other/inbound"), ("compose_files", []), ("compose_files", [{"path": "/x", "sha256": "zz"}]),
            ("compose_files", [{"path": "relative", "sha256": "11" * 32}]), ("restart_command", []), ("restart_command", "restart"), ("restart_command", [["ok"], "bad"]),
            ("compose_project", "Bad Name"), ("helper_container", ""), ("mail_container", "a;b"), ("bots", []), ("bots", "bot-a"),
        )
        for field, value in cases:
            with self.subTest(field=field, value=value):
                config = self.sample()
                config[field] = value
                with self.assertRaises(Refused):
                    self.module.validate(config)


class Rendering(SafeTest):
    def setUp(self):
        super().setUp()
        self.module = importlib.import_module("install.render")

    def test_the_overlay_adds_only_the_read_only_mail_copy_mount(self):
        result = self.module.render(LOOK)
        self.assertEqual(
            json.loads(result["overlay"]),
            {"services": {"stalwart": {"volumes": [{"type": "bind", "source": "/etc/quarterdeck/secrets/wake-mail", "target": "/run/qd-wake-mail", "read_only": True}]}}},
        )

    def test_the_restart_recreates_the_mail_server_and_then_the_helper(self):
        result = self.module.render(LOOK)
        self.assertEqual(
            result["restart_command"],
            [BASE + ["up", "-d", "--force-recreate", "--no-deps", "stalwart"], BASE + ["up", "-d", "--force-recreate", "--no-deps", "helper"]],
        )

    def test_the_compose_file_list_ends_with_the_overlay_and_its_hash(self):
        result = self.module.render(LOOK)
        self.assertEqual(
            result["compose_files"],
            LOOK["files"] + [{"path": "/srv/quarterdeck/compose.qd-wake.json", "sha256": hashlib.sha256(result["overlay"].encode()).hexdigest()}],
        )

    def test_the_input_is_not_changed(self):
        before = copy.deepcopy(LOOK)
        self.module.render(LOOK)
        self.assertEqual(LOOK, before)

    def test_a_mount_that_collides_with_an_existing_mount_is_refused(self):
        for path in ("/opt/stalwart", "/opt/stalwart/wake", "/opt", "/etc/stalwart/x", "/", "relative", "/run/qd wake"):
            with self.subTest(path=path):
                with self.assertRaises(Refused):
                    self.module.render(dict(LOOK, mount_path=path))
        self.module.render(dict(LOOK, mount_path="/run/qd-wake-mail"))

    def test_bad_look_answers_are_refused(self):
        for key, value in (
            ("files", []), ("files", [{"path": "/a", "sha256": "zz"}]), ("files", [{"path": "rel", "sha256": "11" * 32}]), ("project", "Bad Name"),
            ("mail_service", "a b"), ("helper_service", ""), ("overlay_path", "relative"),
        ):
            with self.subTest(key=key, value=value):
                with self.assertRaises(Refused):
                    self.module.render(dict(LOOK, **{key: value}))

    def test_the_overlay_is_checked_with_compose_config_on_the_given_command_only(self):
        calls = []

        def command(arguments, **options):
            calls.append((arguments, options))
            return subprocess.CompletedProcess(arguments, 0, b"", b"")

        result = self.module.render(LOOK)
        self.module.validate(LOOK, result, command)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], BASE + ["config", "--quiet"])
        self.assertIn("timeout", calls[0][1])
        self.assertFalse(calls[0][1].get("shell", False))

    def test_a_failed_compose_check_refuses(self):
        def command(arguments, **options):
            return subprocess.CompletedProcess(arguments, 1, b"", b"placeholder-private-error")

        with self.assertRaises(Refused):
            self.module.validate(LOOK, self.module.render(LOOK), command)

    def test_a_command_that_raises_refuses_with_a_fixed_class(self):
        def command(arguments, **options):
            raise OSError("placeholder-private-error")

        with self.assertRaises(Refused) as caught:
            self.module.validate(LOOK, self.module.render(LOOK), command)
        self.assertNotIn("placeholder", str(caught.exception))
