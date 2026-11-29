import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import common
import install_host
import runner.__main__ as entry
import test_runner_acceptance as fixtures
from common import Refused
from runner.operations import RUNTIME, LocalOperations
from runner.switch import SwitchOn
from support import SafeTest
from test_runner import Operations

ROOT = Path(__file__).parents[1]
REAL_RUN = subprocess.run
REAL_POPEN = subprocess.Popen
SENDER_USER_LINES = ("g qdw-{bot} -", "u qdw-{bot} -:qdw-{bot} - /nonexistent", "m qdw-{bot} qd-wake-senders")


class MailCopyG1(SafeTest):
    def server(self, arguments, gid=None):
        import wake_key

        output = io.StringIO()
        common.reset_journal(self.clock)
        gid = os.getgid() if gid is None else gid
        with patch.object(wake_key, "ROOT_UID", os.getuid()), patch.object(common, "MAIL_GID", gid, create=True), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = wake_key.main(arguments, stdin=io.BytesIO(b""), root=self.directory / "server")
        return result, output.getvalue()

    def paths(self):
        base = self.directory / "server/etc/quarterdeck/secrets"
        return base / "wake-intake/inbound", base / "wake-mail/inbound", base / "wake-mail"

    def test_inbound_writes_a_root_copy_and_a_byte_identical_mail_copy(self):
        self.assertEqual(self.server(["inbound"]), (0, "inbound present=yes\n"))
        root_copy, mail_copy, folder = self.paths()
        self.assertTrue(mail_copy.exists())
        self.assertEqual(root_copy.read_bytes(), mail_copy.read_bytes())
        self.assertEqual(root_copy.stat().st_mode & 0o7777, 0o600)
        self.assertEqual(mail_copy.stat().st_mode & 0o7777, 0o440)
        self.assertEqual(folder.stat().st_mode & 0o7777, 0o750)
        for path in (mail_copy, folder):
            self.assertEqual((path.stat().st_uid, path.stat().st_gid), (os.getuid(), os.getgid()))

    def test_each_copy_is_replaced_whole_and_a_failed_replace_with_a_working_rollback_leaves_one_pair(self):
        self.server(["inbound"])
        root_copy, mail_copy, _ = self.paths()
        before = root_copy.read_bytes()
        self.assertEqual(self.server(["inbound", "--replace"]), (0, "inbound present=yes\n"))
        self.assertNotEqual(root_copy.read_bytes(), before)
        self.assertEqual(root_copy.read_bytes(), mail_copy.read_bytes())
        kept = root_copy.read_bytes()
        real = os.replace
        count = []

        def flaky(source, destination, **options):
            if destination == "inbound":
                count.append(1)
                if len(count) == 2:
                    raise OSError("placeholder-second-replace")
            return real(source, destination, **options)

        with patch.object(os, "replace", flaky):
            self.assertEqual(self.server(["inbound", "--replace"]), (1, "class=io\n"))
        self.assertEqual((root_copy.read_bytes(), mail_copy.read_bytes()), (kept, kept))
        self.assertEqual(self.server(["keycheck"]), (0, "keycheck ok\n"))
        self.assertFalse((root_copy.parent / "inbound.intent").exists())

    def test_a_crash_between_the_two_replaces_leaves_a_mixed_pair_that_the_gate_catches_and_a_new_replace_repairs(self):
        self.server(["inbound"])
        root_copy, mail_copy, _ = self.paths()
        real = os.replace
        count = []

        def crash(source, destination, **options):
            if destination == "inbound":
                count.append(1)
                if len(count) == 2:
                    raise KeyboardInterrupt
            return real(source, destination, **options)

        with patch.object(os, "replace", crash), self.assertRaises(KeyboardInterrupt):
            self.server(["inbound", "--replace"])
        self.assertNotEqual(root_copy.read_bytes(), mail_copy.read_bytes())
        self.assertTrue((root_copy.parent / "inbound.intent").exists())
        self.assertEqual(self.server(["keycheck"]), (1, "QD_WAKE_FAIL bot=all class=wake-key-mismatch\n"))
        self.assertEqual(self.server(["inbound", "--replace"]), (0, "inbound present=yes\n"))
        self.assertEqual(root_copy.read_bytes(), mail_copy.read_bytes())
        self.assertEqual(self.server(["keycheck"]), (0, "keycheck ok\n"))
        self.assertFalse((root_copy.parent / "inbound.intent").exists())

    def test_wrong_folder_or_file_shape_is_refused_and_nothing_changes(self):
        self.server(["inbound"])
        root_copy, mail_copy, folder = self.paths()
        kept = root_copy.read_bytes()
        for target, mode in ((folder, 0o700), (folder, 0o755), (mail_copy, 0o640), (mail_copy, 0o400)):
            with self.subTest(path=target.name, mode=oct(mode)):
                original = target.stat().st_mode & 0o7777
                target.chmod(mode)
                self.assertEqual(self.server(["inbound", "--replace"]), (1, "class=permissions\n"))
                self.assertEqual(root_copy.read_bytes(), kept)
                target.chmod(original)
        self.assertEqual(self.server(["inbound", "--replace"], gid=os.getgid() + 1), (1, "class=permissions\n"))
        self.assertEqual(root_copy.read_bytes(), kept)

    def test_status_reports_both_copies(self):
        (self.directory / "server").mkdir(mode=0o700)
        result, text = self.server(["status"])
        self.assertIn("inbound-mail present=no owner=- mode=-\n", text)
        self.server(["inbound"])
        result, text = self.server(["status"])
        self.assertIn(f"inbound present=yes owner={os.getuid()} mode=0600\n", text)
        self.assertIn(f"inbound-mail present=yes owner={os.getuid()} mode=0440 group={os.getgid()}\n", text)


class SenderUserG2(SafeTest):
    def setUp(self):
        super().setUp()
        guard = patch("runner.operations.time.sleep", return_value=None)
        guard.start()
        self.addCleanup(guard.stop)

    def test_sysusers_creates_each_bot_sender_user_in_the_same_call(self):
        host = install_host.Host()
        config = install_host.config(self, bots=["bot-a", "bot-b"])
        LocalOperations(config, fixtures.Api(), root=self.directory, command=host).install_disabled()
        calls = [call for call in host.calls if call[0] == "systemd-sysusers"]
        self.assertEqual(len(calls), 1)
        for bot in ("bot-a", "bot-b"):
            for line in SENDER_USER_LINES:
                with self.subTest(bot=bot, line=line):
                    self.assertIn(line.format(bot=bot), calls[0][2:])

    def test_undo_leaves_the_users_in_place(self):
        host = install_host.Host()
        operations = LocalOperations(install_host.config(self), fixtures.Api(), root=self.directory, command=host)
        desired = Operations().desired
        desired["url"] = operations.config["intake_url"]
        runner = SwitchOn(operations, desired)
        self.assertTrue(runner.run())
        before = len(host.calls)
        self.assertTrue(runner.rollback())
        for call in host.calls[before:]:
            self.assertNotIn(call[0], {"userdel", "groupdel", "deluser", "delgroup", "systemd-sysusers"})


class StageG3G4(SafeTest):
    def setUp(self):
        super().setUp()
        guard = patch("runner.operations.time.sleep", return_value=None)
        guard.start()
        self.addCleanup(guard.stop)
        self.constructed = []
        self.host = install_host.Host()
        self.api = install_host.Api()
        self.config = install_host.config(self)
        self.config_path = self.directory / "config.json"
        self.config_path.write_text(json.dumps(self.config))
        self.host_root = self.directory / "host"
        self.host_root.mkdir(mode=0o755)

    def main(self, *flags):
        output = io.StringIO()
        arguments = ["--config", str(self.config_path), *flags]

        def management():
            self.constructed.append(1)
            return self.api

        with contextlib.redirect_stdout(output), patch("runner.__main__.Management", side_effect=management), patch.object(common, "MAIL_GID", os.getgid(), create=True):
            try:
                status = entry.main(arguments, root=self.host_root, command=self.host, owner=os.getuid())
            except SystemExit as stop:
                status = stop.code
        return status, output.getvalue()

    def tree(self):
        return sorted(str(path.relative_to(self.host_root)) for path in self.host_root.rglob("*"))

    def put(self, name, raw, mode):
        path = self.host_root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            path.chmod(0o600)
        path.write_bytes(raw)
        path.chmod(mode)

    def keys(self, skip=None):
        entries = {
            "hosts": ("etc/quarterdeck/wake/hosts", 0o600),
            "inbound": ("etc/quarterdeck/secrets/wake-intake/inbound", 0o600),
            "mail": ("etc/quarterdeck/secrets/wake-mail/inbound", 0o440),
            "sender": ("etc/quarterdeck/secrets/wake-sender/bot-a", 0o600),
        }
        for name, (path, mode) in entries.items():
            if name != skip:
                self.put(path, b"placeholder-key-bytes", mode)
        for folder, mode in (("wake", 0o700), ("secrets/wake-intake", 0o700), ("secrets/wake-sender", 0o700), ("secrets/wake-mail", 0o750)):
            path = self.host_root / "etc/quarterdeck" / folder
            if path.exists():
                path.chmod(mode)
        self.put("srv/quarterdeck/compose.yml", install_host.COMPOSE_TEXT.encode(), 0o644)

    def test_stage_copies_runtime_and_key_tool_and_makes_private_folders(self):
        self.assertEqual(self.main("--stage"), (0, "QD_WAKE_STAGE ok\n"))
        runtime = self.host_root / "usr/local/lib/qd-wake"
        for name in (*RUNTIME, "wake_key.py"):
            with self.subTest(name=name):
                path = runtime / name
                self.assertEqual(path.read_bytes(), (ROOT / name).read_bytes())
                self.assertEqual(path.stat().st_mode & 0o7777, 0o644)
        for folder in (runtime, runtime / "verify", runtime / "broker"):
            self.assertEqual(folder.stat().st_mode & 0o7777, 0o755)
        for suffix in ("etc/quarterdeck", "etc/quarterdeck/wake", "etc/quarterdeck/secrets"):
            self.assertEqual((self.host_root / suffix).stat().st_mode & 0o7777, 0o700)
        self.assertEqual(self.host.all_calls, [])
        self.assertEqual(self.constructed, [])
        self.assertEqual(self.main("--stage"), (0, "QD_WAKE_STAGE ok\n"))

    def test_stage_refuses_an_existing_private_folder_with_another_mode(self):
        (self.host_root / "etc/quarterdeck").mkdir(parents=True, mode=0o755)
        (self.host_root / "etc/quarterdeck").chmod(0o755)
        self.assertEqual(self.main("--stage"), (3, "QD_WAKE_FAIL bot=all class=4xx\nQD_WAKE_REFUSED stage\n"))
        self.assertFalse((self.host_root / "usr").exists())
        self.assertEqual((self.host.all_calls, self.constructed), ([], []))

    def test_the_key_tool_runs_from_the_staged_path_with_only_staged_files(self):
        self.assertEqual(self.main("--stage")[0], 0)
        staged = self.host_root / "usr/local/lib/qd-wake"
        program = "import os, sys; sys.path.insert(0, sys.argv[1]); import wake_key; wake_key.ROOT_UID = os.getuid(); raise SystemExit(wake_key.main(['status'], root=sys.argv[2]))"
        with patch.object(subprocess, "Popen", REAL_POPEN):
            result = REAL_RUN([sys.executable, "-B", "-I", "-c", program, str(staged), str(self.host_root)], capture_output=True, text=True, cwd=str(self.directory), timeout=60)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertIn("inbound present=no", result.stdout)

    def test_execute_refuses_before_any_change_unless_stage_and_every_key_are_in_place(self):
        before = self.tree()
        self.assertEqual(self.main("--execute"), (3, "QD_WAKE_FAIL bot=all class=4xx\nQD_WAKE_REFUSED stage\n"))
        self.assertEqual((self.host.all_calls, self.constructed, self.tree()), ([], [], before))
        self.assertEqual(self.main("--stage")[0], 0)
        staged = self.tree()
        self.assertEqual(self.main("--execute"), (3, "QD_WAKE_FAIL bot=all class=4xx\nQD_WAKE_REFUSED keys\n"))
        self.assertEqual((self.host.all_calls, self.constructed, self.tree()), ([], [], staged))

    def test_each_missing_or_wrongly_shaped_key_stops_the_run(self):
        self.assertEqual(self.main("--stage")[0], 0)
        for skip in ("hosts", "inbound", "mail", "sender"):
            with self.subTest(missing=skip):
                for path in self.host_root.joinpath("etc/quarterdeck").rglob("*"):
                    if path.is_file() and path.name != ".key-entry.lock":
                        path.chmod(0o600)
                        path.unlink()
                self.keys(skip=skip)
                self.assertEqual(self.main("--execute"), (3, "QD_WAKE_FAIL bot=all class=4xx\nQD_WAKE_REFUSED keys\n"))
                self.assertEqual((self.host.all_calls, self.constructed), ([], []))
        for name, mode in (("etc/quarterdeck/secrets/wake-mail/inbound", 0o640), ("etc/quarterdeck/secrets/wake-intake/inbound", 0o644), ("etc/quarterdeck/secrets/wake-sender/bot-a", 0o640), ("etc/quarterdeck/wake/hosts", 0o644)):
            with self.subTest(name=name, mode=oct(mode)):
                self.keys()
                (self.host_root / name).chmod(mode)
                self.assertEqual(self.main("--execute")[1], "QD_WAKE_FAIL bot=all class=4xx\nQD_WAKE_REFUSED keys\n")
                self.assertEqual((self.host.all_calls, self.constructed), ([], []))

    def test_execute_refuses_when_a_live_compose_file_hash_differs(self):
        self.assertEqual(self.main("--stage")[0], 0)
        self.keys()
        self.put("srv/quarterdeck/compose.yml", b"services: {}\n", 0o644)
        self.assertEqual(self.main("--execute"), (3, "QD_WAKE_FAIL bot=all class=4xx\nQD_WAKE_REFUSED compose\n"))
        self.assertEqual((self.host.all_calls, self.constructed), ([], []))

    def test_execute_runs_when_stage_keys_and_compose_files_are_in_place(self):
        self.assertEqual(self.main("--stage")[0], 0)
        self.keys()
        status, text = self.main("--execute")
        self.assertEqual(status, 0)
        self.assertEqual(self.constructed, [1])
        self.assertTrue(self.host.all_calls)

    def test_a_config_missing_a_new_field_is_refused_before_anything(self):
        for field in ("helper_image_id", "compose_project", "helper_service", "mail_copy_dir", "compose_files", "mail_container", "helper_container"):
            with self.subTest(field=field):
                config = dict(self.config)
                del config[field]
                self.config_path.write_text(json.dumps(config))
                self.assertEqual(self.main("--stage"), (3, "QD_WAKE_FAIL bot=all class=4xx\nQD_WAKE_REFUSED config\n"))
                self.assertEqual((self.host.all_calls, self.constructed, self.tree()), ([], [], []))

    def stage_with(self, name):
        self.config_path.write_text(json.dumps(dict(self.config, bots=[name])))
        return self.main("--stage")

    def test_a_bot_name_with_a_sender_user_name_over_32_characters_is_refused_before_anything(self):
        refused = (3, "QD_WAKE_FAIL bot=all class=4xx\nQD_WAKE_REFUSED config\n")
        self.assertEqual(self.stage_with("a" * 29), refused)
        self.assertEqual((self.host.all_calls, self.constructed, self.tree()), ([], [], []))
        self.assertEqual(self.stage_with("a" * 28), (0, "QD_WAKE_STAGE ok\n"))

    def test_the_length_rule_stops_a_long_name_even_when_the_name_pattern_would_let_it_by(self):
        refused = (3, "QD_WAKE_FAIL bot=all class=4xx\nQD_WAKE_REFUSED config\n")
        with patch.object(common, "BOT", re.compile(r"[a-z][a-z0-9-]{0,60}\Z")):
            for length in (29, 30, 60):
                with self.subTest(length=length):
                    self.assertEqual(self.stage_with("a" * length), refused)
                    self.assertEqual((self.host.all_calls, self.constructed, self.tree()), ([], [], []))
            with self.assertRaises(Refused):
                LocalOperations(dict(self.config, bots=["a" * 29]), self.api, root=self.directory, command=self.host)
            self.assertEqual(self.stage_with("a" * 28), (0, "QD_WAKE_STAGE ok\n"))

    def test_a_mixed_or_unfinished_key_pair_stops_the_run(self):
        self.assertEqual(self.main("--stage")[0], 0)
        self.keys()
        base = "etc/quarterdeck/secrets/"
        self.put(base + "wake-intake/inbound.intent", b"1\n", 0o600)
        self.assertEqual(self.main("--execute"), (3, "QD_WAKE_FAIL bot=all class=4xx\nQD_WAKE_REFUSED keys\n"))
        (self.host_root / base / "wake-intake/inbound.intent").unlink()
        self.put(base + "wake-mail/inbound", b"placeholder-other-bytes", 0o600)
        (self.host_root / base / "wake-mail/inbound").chmod(0o440)
        self.assertEqual(self.main("--execute"), (3, "QD_WAKE_FAIL bot=all class=4xx\nQD_WAKE_REFUSED keys\n"))
        self.assertEqual((self.host.all_calls, self.constructed), ([], []))


class NotifierPathsG5(SafeTest):
    def test_every_notifier_path_in_a_unit_is_optional_and_nothing_else_is(self):
        seen = 0
        for name in ("qd-wake-verify.service", "qd-wake-broker.service", "qd-wake-sender@.service"):
            for line in (ROOT / "units" / name).read_text().splitlines():
                key, _, value = line.partition("=")
                if key not in {"ReadWritePaths", "InaccessiblePaths"}:
                    continue
                for path in value.split():
                    with self.subTest(unit=name, path=path):
                        if "/var/spool/qd-notify" in path:
                            seen += 1
                            self.assertTrue(path.startswith("-/var/spool/qd-notify"))
                        else:
                            self.assertFalse(path.startswith("-"))
        self.assertEqual(seen, 7)

    def test_a_notice_that_cannot_land_fails_closed_into_the_journal_with_a_fixed_class(self):
        from outbox import Outbox

        outbox = Outbox(path=self.directory / "missing", source="wake-verify", clock=self.clock)
        output = io.StringIO()
        results = []
        with contextlib.redirect_stdout(output):
            for _ in range(2):
                try:
                    results.append(outbox.write("bot-a", "failing"))
                except OSError:
                    results.append("raised")
        self.assertEqual(results, [False, False])
        self.assertEqual(output.getvalue(), "QD_WAKE_FAIL bot=all class=spool-unavailable\n")


class RestartG6(SafeTest):
    def setUp(self):
        super().setUp()
        self.clock_now = [0.0]
        self.sleeps = []

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.clock_now[0] += seconds

    def operations(self, api=None, host=None):
        return LocalOperations(install_host.config(self), api or install_host.Api(), root=self.directory, command=host or install_host.Host(), sleep=self.sleep)

    def test_the_restart_has_its_own_150_second_limit(self):
        host = install_host.Host()
        self.operations(host=host).restart()
        restarts = [options for call, options in zip(host.all_calls, host.all_options) if list(call) == host.restart]
        self.assertEqual([options["timeout"] for options in restarts], [150])

    def test_readiness_is_polled_every_3_seconds_and_fails_only_after_120(self):
        polls = []
        api = install_host.Api()
        api.health = lambda: polls.append(self.clock_now[0]) or False
        with patch("runner.operations.time.monotonic", lambda: self.clock_now[0]):
            self.assertFalse(self.operations(api=api).health())
        self.assertEqual(self.sleeps, [3] * 40)
        self.assertEqual(polls, [3.0 * number for number in range(41)])

    def test_readiness_that_arrives_late_is_accepted_and_refusals_count_as_not_ready(self):
        polls = []

        def health():
            polls.append(self.clock_now[0])
            if len(polls) < 3:
                raise Refused("4xx")
            return len(polls) >= 7

        api = install_host.Api()
        api.health = health
        with patch("runner.operations.time.monotonic", lambda: self.clock_now[0]):
            self.assertTrue(self.operations(api=api).health())
        self.assertEqual(self.sleeps, [3] * 6)


class UndoG7(SafeTest):
    def test_a_failure_before_the_enable_never_restarts_the_mail_server_in_the_undo(self):
        for step in ("snapshot", "install", "apply", "readback"):
            with self.subTest(step=step):
                operations = Operations(fail=step)
                runner = SwitchOn(operations, operations.desired)
                self.assertFalse(runner.run())
                self.assertNotIn("restart", operations.calls)
                self.assertEqual(operations.config, operations.previous)

    def test_a_failure_after_the_enable_was_attempted_restarts_in_the_undo(self):
        for step in ("enable", "restart", "health", "network"):
            with self.subTest(step=step):
                operations = Operations(fail=step)
                runner = SwitchOn(operations, operations.desired)
                self.assertFalse(runner.run())
                undo = operations.calls[operations.calls.index("remove"):]
                self.assertIn("restart", undo)
                self.assertEqual(operations.config, operations.previous)

    def test_a_rollback_without_a_recorded_run_restarts(self):
        operations = Operations()
        runner = SwitchOn(operations, operations.desired)
        runner.previous = operations.snapshot()
        self.assertTrue(runner.rollback())
        self.assertIn("restart", operations.calls)


class IdentityG8(SafeTest):
    def setUp(self):
        super().setUp()
        self.events = []
        self.host = install_host.Host(events=self.events)
        self.api = install_host.Api(events=self.events)

    def operations(self, **updates):
        return LocalOperations(install_host.config(self, **updates), self.api, root=self.directory, command=self.host, sleep=lambda seconds: None)

    def test_a_matching_helper_is_accepted_before_the_first_management_call(self):
        self.operations().snapshot()
        self.assertEqual(self.events[-1], "objects")
        self.assertEqual(len(self.events), 7)
        self.assertEqual({event[1] for event in self.events[:-1]}, install_host.IDENTITY_TEMPLATES)

    def test_every_mismatch_refuses_before_any_management_call(self):
        cases = (
            (install_host.IMAGE, "sha256:" + "00" * 32),
            (install_host.PROJECT, "other"),
            (install_host.SERVICE, "other"),
            (install_host.USER, "0:0"),
            (install_host.MODE, "bridge"),
            (install_host.MODE, "container:" + "00" * 32),
        )
        for template, value in cases:
            with self.subTest(template=template, value=value):
                self.events.clear()
                self.host.docker[(install_host.HELPER, template)] = value
                with self.assertRaises(Refused):
                    self.operations().snapshot()
                self.assertNotIn("objects", self.events)
                self.host.docker[(install_host.HELPER, template)] = {
                    install_host.IMAGE: install_host.HELPER_IMAGE, install_host.PROJECT: "quarterdeck", install_host.SERVICE: "helper",
                    install_host.USER: "2200:2200", install_host.MODE: "container:" + install_host.MAIL_ID,
                }[template]

    def test_the_check_repeats_after_every_restart_and_runs_before_the_first_poll(self):
        operations = self.operations()
        self.events.clear()
        operations.restart()
        names = [event if isinstance(event, str) else "inspect" for event in self.events]
        self.assertEqual(names[0], "restart")
        self.assertEqual(names[1:], ["inspect"] * 6)
        self.host.after_restart = {(install_host.MAIL, install_host.IDENTIFIER): install_host.NEW_MAIL_ID}
        self.events.clear()
        with self.assertRaises(Refused):
            operations.restart()
        self.assertNotIn("health", self.events)

    def test_a_helper_that_rejoined_the_new_mail_server_passes_after_restart(self):
        self.host.after_restart = {(install_host.MAIL, install_host.IDENTIFIER): install_host.NEW_MAIL_ID, (install_host.HELPER, install_host.MODE): "container:" + install_host.NEW_MAIL_ID}
        self.operations().restart()

    def test_only_fixed_single_field_inspects_are_used(self):
        self.operations().snapshot()
        inspects = [call for call in self.host.all_calls if call[0] == "docker"]
        self.assertEqual(len(inspects), 6)
        for call in inspects:
            self.assertEqual(len(call), 5)
            self.assertEqual(call[1:3], ("inspect", "--format"))
            self.assertIn(call[3], install_host.IDENTITY_TEMPLATES)
            self.assertIn(call[4], {install_host.MAIL, install_host.HELPER})


def seed_inbound(root):
    for folder, mode in (("etc/quarterdeck", 0o700), ("etc/quarterdeck/secrets", 0o700), ("etc/quarterdeck/secrets/wake-intake", 0o700), ("etc/quarterdeck/secrets/wake-mail", 0o750)):
        path = Path(root) / folder
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(mode)
    for name, mode in (("wake-intake", 0o600), ("wake-mail", 0o440)):
        path = Path(root) / "etc/quarterdeck/secrets" / name / "inbound"
        path.write_bytes(b"placeholder-key-bytes")
        path.chmod(mode)


class CheckG9(SafeTest):
    UNITS = ("qd-wake-intake.service", "qd-wake-verify.service", "qd-wake-verify.socket", "qd-wake-broker.service", "qd-wake-broker.socket", "qd-wake-sender@bot-a.service", "qd-wake-sender@bot-a.socket")

    def setUp(self):
        super().setUp()
        guard = patch("runner.operations.time.sleep", return_value=None)
        guard.start()
        self.addCleanup(guard.stop)
        self.host = install_host.Host()
        self.api = install_host.Api()
        self.config = install_host.config(self)
        self.path = self.directory / "config.json"
        self.path.write_text(json.dumps(self.config))
        self.root = self.directory / "host"
        self.root.mkdir()
        seed_inbound(self.root)

    def check(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch("runner.__main__.Management", return_value=self.api), patch.object(common, "MAIL_GID", os.getgid(), create=True):
            try:
                status = entry.main(["--config", str(self.path), "--check"], root=self.root, command=self.host, owner=os.getuid())
            except SystemExit as stop:
                status = stop.code
        return status, output.getvalue()

    def expected(self, ours, enabled, state, firewall):
        lines = ["QD_WAKE_CHECK identity=ok", "QD_WAKE_CHECK keys=ok", "QD_WAKE_CHECK ready=yes", f"QD_WAKE_CHECK webhook ours={ours} enabled={enabled} others=1"]
        lines += [f"QD_WAKE_CHECK unit={name} state={state}" for name in self.UNITS]
        lines.append(f"QD_WAKE_CHECK firewall inet_qd_wake={firewall}")
        return "\n".join(lines) + "\n"

    def test_before_the_switch_on_the_check_reports_nothing_of_ours(self):
        self.assertEqual(self.check(), (0, self.expected("no", "no", "inactive", "absent")))

    def test_after_the_switch_on_the_check_reports_ours_enabled_and_every_unit_active(self):
        operations = LocalOperations(self.config, self.api, root=self.root, command=self.host, sleep=lambda seconds: None)
        desired = Operations().desired
        desired["url"] = self.config["intake_url"]
        self.assertTrue(SwitchOn(operations, desired).run())
        self.assertEqual(self.check(), (0, self.expected("yes", "yes", "active", "loaded")))

    def test_the_check_changes_nothing(self):
        before = sorted(str(path) for path in self.root.rglob("*"))
        self.check()
        self.assertEqual(sorted(str(path) for path in self.root.rglob("*")), before)
        self.assertEqual(self.api.calls, [])
        for call in self.host.all_calls:
            with self.subTest(call=call[:3]):
                self.assertIn(call[:2], {("docker", "inspect"), ("systemctl", "is-active"), ("nft", "list")})
        self.assertNotIn(tuple(self.host.restart), self.host.all_calls)

    def test_a_mismatched_helper_stops_the_management_lines_and_exits_nonzero(self):
        self.host.docker[(install_host.HELPER, install_host.USER)] = "0:0"
        status, text = self.check()
        self.assertEqual(status, 1)
        self.assertTrue(text.startswith("QD_WAKE_CHECK identity=mismatch\n"))
        self.assertNotIn("ready=", text)
        self.assertNotIn("webhook", text)
        self.assertNotIn("objects", self.api.events)
        self.assertIn("QD_WAKE_CHECK firewall inet_qd_wake=absent\n", text)

    def test_a_mixed_key_pair_is_reported_and_fails_the_check(self):
        mail = self.root / "etc/quarterdeck/secrets/wake-mail/inbound"
        mail.chmod(0o600)
        mail.write_bytes(b"placeholder-other-bytes")
        mail.chmod(0o440)
        status, text = self.check()
        self.assertEqual(status, 1)
        self.assertIn("QD_WAKE_CHECK keys=mismatch\n", text)
        self.assertNotIn("placeholder-other-bytes", text)

    def test_the_check_prints_no_ids_or_urls(self):
        text = self.check()[1]
        for value in ("old", "new", "http", self.config["intake_url"], install_host.MAIL_ID, install_host.HELPER_IMAGE):
            self.assertNotIn(value, text)


class FinalCheckG10(SafeTest):
    def operations(self, bots):
        self.host = install_host.Host()
        config = install_host.config(self, bots=bots)
        return LocalOperations(config, fixtures.Api(), root=self.directory, command=self.host, sleep=lambda seconds: None)

    def test_the_final_check_includes_every_bot_sender_socket_and_service(self):
        operations = self.operations(["bot-a", "bot-b"])
        operations.install_disabled()
        self.assertTrue(operations.network())
        active = [call for call in self.host.calls if call[:2] == ("systemctl", "is-active")]
        for bot in ("bot-a", "bot-b"):
            for kind in ("service", "socket"):
                self.assertIn(f"qd-wake-sender@{bot}.{kind}", active[-1][2:])

    def test_a_stopped_sender_fails_the_final_check(self):
        operations = self.operations(["bot-a", "bot-b"])
        operations.install_disabled()
        self.host.running.discard("qd-wake-sender@bot-b.service")
        with self.assertRaises(Refused):
            operations.network()


class RebootG11(SafeTest):
    def setUp(self):
        super().setUp()
        self.host = install_host.Host()
        self.operations = LocalOperations(install_host.config(self), install_host.Api(), root=self.directory, command=self.host, sleep=lambda seconds: None)
        desired = Operations().desired
        desired["url"] = self.operations.config["intake_url"]
        self.runner = SwitchOn(self.operations, desired)

    def test_the_install_enables_every_unit_and_the_firewall_loader(self):
        self.assertTrue(self.runner.run())
        self.assertEqual(self.host.enabled, set(self.operations.units) | {"qd-wake-firewall.service"})

    def test_the_firewall_loader_is_a_oneshot_ordered_before_the_intake(self):
        self.assertTrue(self.runner.run())
        text = (self.directory / "etc/systemd/system/qd-wake-firewall.service").read_text()
        lines = text.splitlines()
        self.assertIn("Type=oneshot", lines)
        self.assertIn("RemainAfterExit=yes", lines)
        self.assertIn("ExecStart=/usr/sbin/nft -f /etc/quarterdeck/wake/qd-wake.nft", lines)
        self.assertIn("WantedBy=multi-user.target", lines)
        before = [line for line in lines if line.startswith("Before=")]
        self.assertEqual(len(before), 1)
        self.assertIn("qd-wake-intake.service", before[0].split("=", 1)[1].split())
        self.assertEqual(oct((self.directory / "etc/systemd/system/qd-wake-firewall.service").stat().st_mode & 0o7777), "0o600")

    def test_the_undo_disables_and_stops_them(self):
        self.assertTrue(self.runner.run())
        self.assertTrue(self.runner.rollback())
        self.assertEqual(self.host.enabled, set())
        self.assertEqual(self.host.running, set())

    def test_a_failed_enable_is_undone_clean(self):
        self.assertTrue(self.runner.run())
        enable = [number for number, call in enumerate(self.host.calls, 1) if call[:2] == ("systemctl", "enable")]
        self.assertEqual(len(enable), 1)
        host = install_host.Host()
        host.fail_index = enable[0]
        operations = LocalOperations(install_host.config(self), install_host.Api(), root=self.directory / "again", command=host, sleep=lambda seconds: None)
        desired = Operations().desired
        desired["url"] = operations.config["intake_url"]
        runner = SwitchOn(operations, desired)
        self.assertFalse(runner.run())
        self.assertTrue(runner.rollback_ok)
        self.assertEqual((host.enabled, host.running), (set(), set()))


if __name__ == "__main__":
    import unittest

    unittest.main()
