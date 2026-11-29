import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import look_host
from look_host import ACCOUNT, BOOT_ID, CANARY, FIREWALL_TEXT, HELPER_IMAGE, HELPER_PID, MAIL_IMAGE, NETWORK_ID, Host, sha

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "look" / "wake_look_2d.sh"
FIXED_WORDS = {
    "host-read-only", "present", "absent", "unverified", "yes", "no", "enabled", "direct", "found", "none", "ambiguous",
    "unrestricted", "limited", "not-collected-on-host", "no-pin-given", "unsafe-value", "directory", "file", "symlink", "other",
    "include", "quarterdeck", "stalwart", "helper", "disabled", "static", "masked",
}
LEAF_PATTERNS = [
    re.compile(pattern)
    for pattern in (
        r"[0-9a-f]{64}", r"sha256:[0-9a-f]{64}", r"[0-7]{4}", r"/[A-Za-z0-9._@+/-]{1,200}", r"[A-Za-z0-9][A-Za-z0-9._@+-]{0,100}",
        r"[0-9]{1,10}:[0-9]{1,10}", r"br-[0-9a-f]{12}", r"[A-Za-z0-9._-]{1,32}\.service",
    )
]
FORBIDDEN_VERBS = {"exec", "run", "start", "stop", "restart", "rm", "create", "up", "down", "enable", "disable", "reload", "daemon-reload", "kill", "cp", "pull", "build"}
FORBIDDEN_SOURCE = (
    "os.remove", "os.unlink", ".unlink(", "rmtree", ".write_text", ".write_bytes", "os.chmod", "os.chown", "os.rename", "os.replace",
    "shutil.copy", "shutil.move", ".mkdir(", ".touch(", "os.system", "shell=True", "os.environ", "getenv", "environ",
)


class LookTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="wake-look-")
        self.addCleanup(self.temporary.cleanup)
        self.host = Host(self.temporary.name)
        self.namespace = look_host.program(ROOT)

    def facts(self, **options):
        with patch.dict(os.environ, look_host.environment_canary()):
            return self.host.collect(self.namespace, **options)

    def metadata(self, path, mode):
        return {"path": path, "state": "present", "owner": os.getuid(), "group": os.getgid(), "mode": mode, "kind": "directory"}

    def test_item_1_config_folders_and_entry_names(self):
        facts = self.facts()
        self.assertEqual(facts["path.etc_quarterdeck"], self.metadata("/etc/quarterdeck", "0700"))
        self.assertEqual(facts["path.etc_quarterdeck_wake"], self.metadata("/etc/quarterdeck/wake", "0700"))
        self.assertEqual(facts["path.etc_quarterdeck_secrets"], self.metadata("/etc/quarterdeck/secrets", "0700"))
        self.assertEqual(facts["entries.etc_quarterdeck"], {"names": ["secrets", "wake"], "other": 1})

    def test_item_1_absent_folders_are_reported_absent(self):
        bare = tempfile.mkdtemp(prefix="wake-look-bare-", dir=self.temporary.name)
        facts = self.namespace["Collector"](bare, run=self.host.run, which=self.host.which).collect(mail_image_id=None, ssh_account=None)
        self.assertEqual(facts["path.etc_quarterdeck"], {"path": "/etc/quarterdeck", "state": "absent"})
        self.assertEqual(facts["entries.etc_quarterdeck"], {"names": [], "other": 0})

    def test_item_2_spool_folders(self):
        facts = self.facts()
        self.assertEqual(facts["path.spool"], self.metadata("/var/spool/qd-notify", "0755"))
        self.assertEqual(facts["path.spool_wake_verify"], self.metadata("/var/spool/qd-notify/wake-verify", "2770"))
        self.assertEqual(facts["path.spool_wake_broker"], self.metadata("/var/spool/qd-notify/wake-broker", "2770"))
        self.assertEqual(facts["path.spool_backup"], {"path": "/var/spool/qd-notify/backup", "state": "absent"})

    def test_item_3_users_and_groups(self):
        facts = self.facts(bots=["bot-a"])
        expected = {
            "qdw-bot-a": ("present", "present"),
            "qd-wake-intake": ("present", "present"),
            "qd-wake-verify": ("absent", "absent"),
            "qd-wake-broker": ("absent", "absent"),
            "qd-wake-senders": ("absent", "present"),
        }
        for name, (user, group) in expected.items():
            with self.subTest(name=name):
                self.assertEqual(facts["user." + name], user)
                self.assertEqual(facts["group." + name], group)

    def test_item_4_mail_user_and_user_remapping(self):
        facts = self.facts()
        self.assertEqual(facts["mail.user"], "2000:2000")
        self.assertEqual(facts["docker.userns_remap"], "yes")

    def test_item_5_compose_model_hashes_and_start_method(self):
        facts = self.facts()
        files = [
            {"path": "/srv/quarterdeck/compose.yml", "sha256": sha(self.host.compose_text)},
            {"path": "/srv/quarterdeck/compose.override.yml", "sha256": sha(self.host.override_text)},
        ]
        for role, service in (("mail", "stalwart"), ("helper", "helper")):
            with self.subTest(role=role):
                self.assertEqual(facts["compose." + role], {"project": "quarterdeck", "service": service, "working_dir": "/srv/quarterdeck", "files": files})
        self.assertEqual(facts["compose.same_model"], "yes")
        self.assertEqual(facts["compose.start"], {"units": ["quarterdeck.service"], "scripts": ["up.sh"]})
        self.assertEqual(facts["mail.mount_targets"], ["/etc/stalwart", "/opt/stalwart"])

    def test_item_5_a_changed_compose_file_changes_only_its_hash(self):
        before = self.facts()["compose.mail"]["files"]
        self.host.put("/srv/quarterdeck/compose.override.yml", "services: {}\n")
        after = self.facts()["compose.mail"]["files"]
        self.assertEqual(before[0], after[0])
        self.assertNotEqual(before[1]["sha256"], after[1]["sha256"])
        self.assertEqual(after[1]["sha256"], sha("services: {}\n"))

    def test_item_6_helper_identity(self):
        facts = self.facts()
        self.assertEqual(
            facts["helper"],
            {"image_id": HELPER_IMAGE, "project": "quarterdeck", "service": "helper", "user": "2200:2200", "network_mode_names_mail": "yes"},
        )
        self.host.helper_mode = "container:" + "ff" * 32
        self.assertEqual(self.facts()["helper"]["network_mode_names_mail"], "no")
        self.host.helper_mode = "bridge"
        self.assertEqual(self.facts()["helper"]["network_mode_names_mail"], "no")

    def test_item_7_boot_id_is_compared_between_host_and_helper(self):
        self.assertEqual(self.facts()["clock.same_boot_id"], "yes")
        self.host.put(f"/proc/{HELPER_PID}/root/proc/sys/kernel/random/boot_id", "00000000-0000-4000-8000-000000000000\n")
        self.assertEqual(self.facts()["clock.same_boot_id"], "no")
        self.assertNotIn(BOOT_ID, look_host.render(self.namespace, self.facts()))

    def test_item_8_firewall_file_boot_step_and_live_match(self):
        facts = self.facts()
        self.assertEqual(facts["firewall.qd_host_file"], {"state": "found", "path": "/etc/nftables.conf", "sha256": sha(FIREWALL_TEXT), "candidates": 1})
        self.assertEqual(facts["firewall.qd_host_boot_step"], {"unit": "nftables.service", "enabled": "enabled", "loads_file": "direct"})
        self.assertEqual(facts["firewall.qd_host_live_matches_file"], {"match": "yes", "file_rules": 3, "live_rules": 3})

    def test_item_8_a_changed_live_rule_is_not_a_match(self):
        self.host.live_chain = self.host.live_chain.replace("tcp dport 443 accept", "tcp dport 8443 accept")
        self.assertEqual(self.facts()["firewall.qd_host_live_matches_file"], {"match": "no", "file_rules": 3, "live_rules": 3})
        self.host.live_chain = self.host.live_chain.replace("\t}\n}", "\t\ttcp dport 80 accept\n\t}\n}")
        self.assertEqual(self.facts()["firewall.qd_host_live_matches_file"], {"match": "no", "file_rules": 3, "live_rules": 4})

    def test_item_8_two_files_with_the_table_are_ambiguous(self):
        self.host.put("/etc/nftables.d/extra.nft", FIREWALL_TEXT)
        facts = self.facts()
        self.assertEqual(facts["firewall.qd_host_file"], {"state": "ambiguous", "path": None, "sha256": None, "candidates": 2})
        self.assertEqual(facts["firewall.qd_host_live_matches_file"]["match"], "unverified")

    def test_item_9_bridge_name_only(self):
        self.assertEqual(self.facts()["mail.networks"], [{"network": "quarterdeck_default", "bridge": "br-" + NETWORK_ID[:12]}])

    def test_item_10_running_image_against_the_pin(self):
        self.assertEqual(self.facts()["mail.image_pin"], "yes")
        self.assertEqual(self.facts(mail_image_id="sha256:" + "00" * 32)["mail.image_pin"], "no")
        self.assertEqual(self.facts(mail_image_id=None)["mail.image_pin"], "no-pin-given")
        self.assertNotIn(MAIL_IMAGE, look_host.render(self.namespace, self.facts()))

    def test_item_11_wake_unit_count_and_clean_listing(self):
        self.assertEqual(self.facts()["units.qd_wake"], {"count": 2, "clean": "yes"})
        self.host.units_code = 1
        self.assertEqual(self.facts()["units.qd_wake"], {"count": 0, "clean": "no"})

    def test_item_12_sudo_is_one_word(self):
        self.assertEqual(self.facts()["sudo.ssh_account"], "unrestricted")
        self.host.sudo = look_host.SUDO_LIMITED
        self.assertEqual(self.facts()["sudo.ssh_account"], "limited")
        self.host.sudo = look_host.SUDO_PASSWORD
        self.assertEqual(self.facts()["sudo.ssh_account"], "none")
        self.assertEqual(self.facts(ssh_account=None)["sudo.ssh_account"], "unverified")

    def test_item_13_recreate_timing_is_not_collected_on_the_host(self):
        self.assertEqual(self.facts()["recreate.duration"], "not-collected-on-host")

    def test_every_leaf_is_a_fixed_word_or_a_pattern_checked_value(self):
        facts = self.facts()
        for name, value in facts.items():
            for leaf in look_host.leaves(value):
                with self.subTest(name=name, leaf=leaf):
                    if leaf is None or isinstance(leaf, bool):
                        continue
                    if isinstance(leaf, int):
                        self.assertGreaterEqual(leaf, 0)
                        continue
                    self.assertTrue(leaf in FIXED_WORDS or any(pattern.fullmatch(leaf) for pattern in LEAF_PATTERNS), leaf)

    def test_hostile_names_are_shown_as_a_fixed_word(self):
        original = self.host.inspect_answers
        hostile = "bad name; " + CANARY

        def answers():
            value = original()
            value[("quarterdeck-stalwart-1", look_host.PROJECT)] = (0, '"' + hostile + '"')
            value[("quarterdeck-stalwart-1", look_host.USER)] = (0, '"' + hostile + '"')
            return value

        self.host.inspect_answers = answers
        facts = self.facts()
        self.assertEqual(facts["compose.mail"]["project"], "unsafe-value")
        self.assertEqual(facts["mail.user"], "unsafe-value")
        self.assertNotIn(CANARY, look_host.render(self.namespace, facts))

    def test_canary_in_environment_and_planted_files_never_appears(self):
        text = look_host.render(self.namespace, self.facts())
        self.assertGreater(len(text.splitlines()), 20)
        self.assertNotIn(CANARY, text)
        self.assertNotIn("canary", text.lower())
        for command in self.host.commands:
            self.assertNotIn(CANARY, " ".join(command))

    def test_only_read_only_commands_and_fixed_inspect_templates_are_used(self):
        self.facts()
        self.assertGreater(len(self.host.commands), 25)
        for command in self.host.commands:
            with self.subTest(command=command[:3]):
                tool, rest = Path(command[0]).name, command[1:]
                self.assertIn(tool, {"docker", "getent", "systemctl", "nft", "sudo"})
                self.assertFalse(FORBIDDEN_VERBS & set(rest[:2]))
                if tool == "docker" and rest[0] == "inspect":
                    self.assertEqual(rest[1], "--format")
                    self.assertIn(rest[2], look_host.ALL_TEMPLATES)
                    self.assertEqual(len(rest), 4)
                if tool == "docker" and rest[0] == "network":
                    self.assertEqual(rest[:3], ["network", "inspect", "--format"])
                    self.assertIn(rest[3], look_host.ALL_TEMPLATES)
                if tool == "sudo":
                    self.assertEqual(rest, ["-n", "-l", "-U", ACCOUNT])
                if tool == "nft":
                    self.assertEqual(rest, ["list", "chain", "inet", "qd_host", "input"])

    def test_the_script_has_no_write_or_control_calls(self):
        source = SCRIPT.read_text()
        for token in FORBIDDEN_SOURCE:
            with self.subTest(token=token):
                self.assertNotIn(token, source)
        self.assertIsNone(re.search(r"open\([^)]*[\"'][wax+]", source))

    def test_real_command_runner_passes_a_minimal_environment_and_no_input(self):
        captured = []

        def fake_run(arguments, **options):
            captured.append((arguments, options))
            return subprocess.CompletedProcess(arguments, 0, b"{}", b"")

        with patch.dict(os.environ, look_host.environment_canary()), patch.object(self.namespace["subprocess"], "run", fake_run):
            self.assertEqual(self.namespace["command"](["/fake/bin/docker", "info"]), (0, "{}"))
        arguments, options = captured[0]
        self.assertEqual(options["stdin"], subprocess.DEVNULL)
        self.assertLessEqual(set(options["env"]), {"PATH", "LC_ALL", "HOME", "DOCKER_CONFIG", "PYTHONDONTWRITEBYTECODE"})
        self.assertNotIn(CANARY, repr(options))
        self.assertFalse(options.get("shell", False))

    def test_arguments_are_strict(self):
        parse = self.namespace["parse_arguments"]
        self.assertEqual(parse([]), (0, {"mail_image_id": None, "ssh_account": None, "bots": []}))
        self.assertEqual(parse(["--mail-image-id", MAIL_IMAGE, "--ssh-account", ACCOUNT]), (0, {"mail_image_id": MAIL_IMAGE, "ssh_account": ACCOUNT, "bots": []}))
        self.assertEqual(parse(["--bots", "bot-a"]), (0, {"mail_image_id": None, "ssh_account": None, "bots": ["bot-a"]}))
        self.assertEqual(parse(["--bots", "bot-a,bot-b", "--ssh-account", ACCOUNT])[1]["bots"], ["bot-a", "bot-b"])
        self.assertEqual(parse(["--bots", "a" * 28])[0], 0)
        for bad in (
            ["--mail-image-id"], ["--mail-image-id", "latest"], ["--mail-image-id", MAIL_IMAGE, "--mail-image-id", MAIL_IMAGE],
            ["--ssh-account", "bad name"], ["--ssh-account", "-x"], ["--other", "value"], ["stray"],
            ["--bots"], ["--bots", ""], ["--bots", "bot-a,"], ["--bots", ",bot-a"], ["--bots", "Bot-A"], ["--bots", "bot-a,bot-a"], ["--bots", "a" * 29], ["--bots", "bot-a bot-b"], ["--bots", "bot-a", "--bots", "bot-b"], ["--bots", "1bot"],
        ):
            with self.subTest(arguments=bad):
                self.assertEqual(parse(bad)[0], 1)

    def test_a_non_root_run_prints_one_fixed_line(self):
        output = self.capture_main([], effective_user=1000)
        self.assertEqual(output, 'QD_WAKE_LOOK run.user "not-root"\n')

    def test_a_failed_collection_prints_one_fixed_line(self):
        class Broken:
            def __init__(self, *arguments, **options):
                raise RuntimeError(CANARY)

        self.namespace["Collector"] = Broken
        self.assertEqual(self.capture_main([], effective_user=0), 'QD_WAKE_LOOK run.status "collection-incomplete"\n')

    def test_bad_arguments_print_one_fixed_line(self):
        self.assertEqual(self.capture_main(["--mail-image-id", CANARY], effective_user=0), 'QD_WAKE_LOOK run.arguments "invalid"\n')

    def capture_main(self, arguments, effective_user):
        import contextlib
        import io

        output = io.StringIO()
        with patch.object(os, "geteuid", return_value=effective_user), contextlib.redirect_stdout(output), patch.dict(self.namespace, {"emit": self.bound_emit(output)}):
            self.namespace["main"](arguments)
        return output.getvalue()

    def bound_emit(self, output):
        original = self.namespace["emit"]
        return lambda facts, output=output: original(facts, output=output)

    def test_missing_tools_give_unverified_not_a_crash(self):
        self.host.missing = {"docker", "systemctl", "nft", "getent", "sudo"}
        facts = self.facts(bots=["bot-a"])
        self.assertEqual(facts["tool.docker"], "absent")
        self.assertEqual(facts["docker.userns_remap"], "unverified")
        self.assertEqual(facts["sudo.ssh_account"], "unverified")
        self.assertEqual(facts["units.qd_wake"], {"count": 0, "clean": "no"})
        self.assertEqual(facts["mail.networks"], [])
        self.assertEqual(facts["mail.image_pin"], "unverified")
        self.assertEqual(facts["user.qdw-bot-a"], "unverified")
        self.assertEqual(facts["clock.same_boot_id"], "unverified")
        self.assertEqual(facts["firewall.qd_host_live_matches_file"]["match"], "unverified")
        self.assertEqual(facts["compose.same_model"], "unverified")
        look_host.render(self.namespace, facts)

    def test_output_lines_are_fact_lines_that_round_trip(self):
        text = look_host.render(self.namespace, self.facts())
        for line in text.splitlines():
            self.assertRegex(line, r"^QD_WAKE_LOOK [a-z0-9_.-]+ .+$")
        self.assertEqual(self.facts()["run.scope"], "host-read-only")

    def test_no_sender_account_name_is_built_in(self):
        keys = {key for key in self.facts() if key.startswith(("user.", "group."))}
        self.assertEqual(keys, {"user." + name for name in ("qd-wake-intake", "qd-wake-verify", "qd-wake-broker", "qd-wake-senders")} | {"group." + name for name in ("qd-wake-intake", "qd-wake-verify", "qd-wake-broker", "qd-wake-senders")})
        facts = self.facts(bots=["bot-b", "bot-c"])
        self.assertEqual(facts["user.qdw-bot-b"], "absent")
        self.assertEqual(facts["group.qdw-bot-c"], "absent")
        self.assertNotIn("user.qdw-bot-a", facts)


if __name__ == "__main__":
    unittest.main()
