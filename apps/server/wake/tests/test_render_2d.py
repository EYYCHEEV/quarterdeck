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
MAIL_BASE = [
    "docker", "compose", "-p", "quarterdeck",
    "-f", "/srv/quarterdeck/compose.yml", "-f", "/srv/quarterdeck/compose.override.yml", "-f", "/srv/quarterdeck/compose.qd-wake.json",
]
HELPER_BASE = [
    "docker", "compose", "-p", "quarterdeck",
    "-f", "/srv/quarterdeck/helper/compose.yml", "-f", "/srv/quarterdeck/helper/compose.step13.yml",
]
LOOK = {
    "project": "quarterdeck",
    "mail_service": "stalwart",
    "helper_service": "helper",
    "files": [{"path": "/srv/quarterdeck/compose.yml", "sha256": "11" * 32}, {"path": "/srv/quarterdeck/compose.override.yml", "sha256": "22" * 32}],
    "helper_files": [{"path": "/srv/quarterdeck/helper/compose.yml", "sha256": "33" * 32}, {"path": "/srv/quarterdeck/helper/compose.step13.yml", "sha256": "44" * 32}],
    "mount_targets": ["/etc/stalwart", "/opt/stalwart"],
    "mount_path": "/run/qd-wake-mail",
    "overlay_path": "/srv/quarterdeck/compose.qd-wake.json",
}


def file_arguments(line):
    return [path for flag, path in zip(line, line[1:]) if flag == "-f"]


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

    def test_the_restart_recreates_the_mail_server_from_its_files_and_the_helper_from_its_own(self):
        result = self.module.render(LOOK)
        self.assertEqual(
            result["restart_command"],
            [
                MAIL_BASE + ["up", "-d", "--force-recreate", "--no-deps", "stalwart"],
                HELPER_BASE + ["up", "-d", "--force-recreate", "--no-deps", "helper"],
            ],
        )

    def test_two_sets_give_two_different_file_lists_and_the_helper_line_has_no_overlay(self):
        mail_line, helper_line = self.module.render(LOOK)["restart_command"]
        self.assertEqual(file_arguments(mail_line), [item["path"] for item in LOOK["files"]] + [LOOK["overlay_path"]])
        self.assertEqual(file_arguments(helper_line), [item["path"] for item in LOOK["helper_files"]])
        self.assertNotIn(LOOK["overlay_path"], helper_line)

    def test_the_compose_file_list_is_the_mail_files_then_the_helper_files_then_the_overlay(self):
        result = self.module.render(LOOK)
        overlay = {"path": "/srv/quarterdeck/compose.qd-wake.json", "sha256": hashlib.sha256(result["overlay"].encode()).hexdigest()}
        self.assertEqual(result["compose_files"], LOOK["files"] + LOOK["helper_files"] + [overlay])

    def test_a_helper_file_that_is_also_a_mail_file_is_listed_once_and_the_overlay_stays_last(self):
        shared = dict(LOOK, helper_files=[LOOK["files"][0], LOOK["helper_files"][1]])
        result = self.module.render(shared)
        overlay = {"path": "/srv/quarterdeck/compose.qd-wake.json", "sha256": hashlib.sha256(result["overlay"].encode()).hexdigest()}
        self.assertEqual(result["compose_files"], LOOK["files"] + [LOOK["helper_files"][1], overlay])
        self.assertEqual(file_arguments(result["restart_command"][1]), [LOOK["files"][0]["path"], LOOK["helper_files"][1]["path"]])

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

    def test_the_sets_are_checked_with_compose_config_on_the_given_command_only(self):
        calls = []

        def command(arguments, **options):
            calls.append((arguments, options))
            return subprocess.CompletedProcess(arguments, 0, b"", b"")

        result = self.module.render(LOOK)
        self.module.validate(LOOK, result, command)
        self.assertEqual(len(calls), 2)
        for arguments, options in calls:
            self.assertIn("timeout", options)
            self.assertFalse(options.get("shell", False))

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

    def test_a_bad_helper_list_is_refused(self):
        two_sums = [{"path": "/srv/quarterdeck/helper/compose.yml", "sha256": "33" * 32}, {"path": "/srv/quarterdeck/helper/compose.yml", "sha256": "44" * 32}]
        against_mail = [{"path": LOOK["files"][0]["path"], "sha256": "55" * 32}]
        for value in ([], [{"path": "/a", "sha256": "zz"}], [{"path": "rel", "sha256": "33" * 32}], two_sums, against_mail):
            with self.subTest(value=value):
                with self.assertRaises(Refused):
                    self.module.render(dict(LOOK, helper_files=value))
        with self.subTest(value="missing"):
            with self.assertRaises(Refused):
                self.module.render({key: value for key, value in LOOK.items() if key != "helper_files"})

    def test_the_config_check_runs_once_per_set_and_a_failing_helper_check_refuses(self):
        result = self.module.render(LOOK)
        calls = []

        def passing(arguments, **options):
            calls.append(arguments)
            return subprocess.CompletedProcess(arguments, 0, b"", b"")

        self.module.validate(LOOK, result, passing)
        self.assertEqual(calls, [MAIL_BASE + ["config", "--quiet"], HELPER_BASE + ["config", "--quiet"]])

        seen = []

        def helper_fails(arguments, **options):
            seen.append(arguments)
            return subprocess.CompletedProcess(arguments, 1 if LOOK["helper_files"][1]["path"] in arguments else 0, b"", b"placeholder-private-error")

        with self.assertRaises(Refused):
            self.module.validate(LOOK, result, helper_fails)
        self.assertEqual(seen, [MAIL_BASE + ["config", "--quiet"], HELPER_BASE + ["config", "--quiet"]])

    def test_a_failing_mail_check_refuses(self):
        def mail_fails(arguments, **options):
            return subprocess.CompletedProcess(arguments, 1 if LOOK["overlay_path"] in arguments else 0, b"", b"placeholder-private-error")

        with self.assertRaises(Refused):
            self.module.validate(LOOK, self.module.render(LOOK), mail_fails)

    def test_the_mail_check_uses_the_last_overlay_path_of_the_result_and_the_helper_check_has_none(self):
        calls = []

        def command(arguments, **options):
            calls.append(arguments)
            return subprocess.CompletedProcess(arguments, 0, b"", b"")

        result = self.module.render(LOOK)
        trial_path = "/run/qd-wake-trial/compose.qd-wake.json"
        trial = dict(result, compose_files=result["compose_files"][:-1] + [{"path": trial_path, "sha256": "66" * 32}])
        self.module.validate(LOOK, trial, command)
        self.assertEqual(calls, [MAIL_BASE[:-1] + [trial_path, "config", "--quiet"], HELPER_BASE + ["config", "--quiet"]])
        for arguments in calls:
            self.assertNotIn(LOOK["overlay_path"], arguments)

    def test_a_mail_set_that_names_one_path_twice_is_refused(self):
        first = LOOK["files"][0]
        for second in (first, dict(first, sha256="77" * 32)):
            with self.subTest(second=second):
                with self.assertRaises(Refused) as caught:
                    self.module.render(dict(LOOK, files=[first, second]))
                self.assertEqual(caught.exception.category, "4xx")

    def test_a_helper_set_that_names_one_path_twice_is_refused(self):
        first = LOOK["helper_files"][0]
        for second in (first, dict(first, sha256="77" * 32)):
            with self.subTest(second=second):
                with self.assertRaises(Refused) as caught:
                    self.module.render(dict(LOOK, helper_files=[first, second]))
                self.assertEqual(caught.exception.category, "4xx")

    def test_an_overlay_path_that_the_mail_set_also_names_is_refused(self):
        real_sum = hashlib.sha256(self.module.render(LOOK)["overlay"].encode()).hexdigest()
        for digest in ("88" * 32, real_sum):
            with self.subTest(digest=digest):
                with self.assertRaises(Refused) as caught:
                    self.module.render(dict(LOOK, files=LOOK["files"] + [{"path": LOOK["overlay_path"], "sha256": digest}]))
                self.assertEqual(caught.exception.category, "4xx")

    def test_an_overlay_path_that_the_helper_set_also_names_is_refused(self):
        real_sum = hashlib.sha256(self.module.render(LOOK)["overlay"].encode()).hexdigest()
        for digest in ("88" * 32, real_sum):
            with self.subTest(digest=digest):
                with self.assertRaises(Refused) as caught:
                    self.module.render(dict(LOOK, helper_files=LOOK["helper_files"] + [{"path": LOOK["overlay_path"], "sha256": digest}]))
                self.assertEqual(caught.exception.category, "4xx")
