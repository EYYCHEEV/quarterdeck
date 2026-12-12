import contextlib
import io
import json
import os
import pathlib
import plistlib
import shlex
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

TESTS = pathlib.Path(__file__).resolve().parent
PACKAGE_ROOT = TESTS.parent
sys.path[:0] = [str(TESTS), str(PACKAGE_ROOT)]

from qd_cli import cli

MACHINE = "machine-a"
SERVER = "https://qd.example.test"
LAUNCHER = PACKAGE_ROOT / "bin" / "qd"
UNIT = "qd-uplink.service"
LABEL = "ai.stronk.qd-uplink"
PLATFORMS = ("linux", "darwin")

Json = dict[str, object]


def systemd_words(unit: str) -> list[str]:
    [start] = [line.removeprefix("ExecStart=") for line in unit.splitlines() if line.startswith("ExecStart=")]
    return [word.replace("$$", "$").replace("%%", "%") for word in shlex.split(start)]


def plist_of(text: object) -> Json:
    assert isinstance(text, str)
    return dict(plistlib.loads(text.encode("utf-8")))


class UplinkInstallTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="qd-install-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state_dir = self.tmp / "state"
        self.token_file = self.tmp / "machine.token"
        self.env = {"HOME": str(self.tmp), "PATH": os.environ.get("PATH", "")}
        self.unit_path = self.tmp / ".config" / "systemd" / "user" / UNIT
        self.plist_path = self.tmp / "Library" / "LaunchAgents" / f"{LABEL}.plist"

    def install(self, platform: str, *extra: str, **changes: str) -> tuple[int, str, str]:
        options = {
            "--server": SERVER,
            "--machine-uid": MACHINE,
            "--token-file": str(self.token_file),
            "--state-dir": str(self.state_dir),
            **changes,
        }
        argv = ["uplink", "install", *(part for pair in options.items() for part in pair if pair[1]), *extra]
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, self.env, clear=True),
            mock.patch.object(sys, "platform", platform),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def installed(self, platform: str, *extra: str, **changes: str) -> Json:
        code, out, err = self.install(platform, *extra, **changes)
        self.assertEqual((code, err), (0, ""))
        return dict(json.loads(out))

    def command(self, *fleets: str, state_dir: pathlib.Path | None = None) -> list[str]:
        state = state_dir or self.state_dir
        return [
            sys.executable,
            "-B",
            str(LAUNCHER),
            "uplink",
            "run",
            "--state-dir",
            str(state),
            "--server",
            SERVER,
            "--token-file",
            str(self.token_file),
            "--keys-dir",
            str(state / "keys"),
            "--machine-uid",
            MACHINE,
            *(part for fleet in fleets for part in ("--fleet", fleet)),
        ]

    def test_linux_gets_a_private_systemd_unit_that_runs_this_uplink(self) -> None:
        self.env["SFLEET_HOME"] = str(self.tmp / "sfleet")
        report = self.installed("linux", "--fleet", "main", "--fleet", "side")
        self.assertEqual((report["manager"], report["path"], report["written"]), ("systemd", str(self.unit_path), True))
        self.assertEqual(report["enable"], ["systemctl", "--user", "enable", "--now", UNIT])
        self.assertEqual(self.unit_path.read_text(encoding="utf-8"), report["text"])
        self.assertEqual(stat.S_IMODE(self.unit_path.stat().st_mode), 0o600)
        self.assertEqual(os.listdir(self.unit_path.parent), [UNIT])
        unit = str(report["text"])
        words = systemd_words(unit)
        self.assertEqual(words, self.command("main", "side"))
        self.assertTrue(LAUNCHER.is_file())
        self.assertIs(cli.build_parser().parse_args(words[3:]).handler, cli.cmd_uplink_run)
        lines = unit.splitlines()
        self.assertIn(f'Environment="SFLEET_HOME={self.tmp / "sfleet"}"', lines)
        self.assertEqual((lines[0], lines[-1]), ("[Unit]", "WantedBy=default.target"))
        self.assertLess(lines.index("[Service]"), lines.index("Restart=always"))
        self.assertLess(lines.index("Restart=always"), lines.index("[Install]"))

    def test_macos_gets_a_private_launchd_plist_that_runs_this_uplink(self) -> None:
        self.env["SFLEET_HOME"] = str(self.tmp / "sfleet")
        report = self.installed("darwin", "--fleet", "main")
        self.assertEqual(
            (report["manager"], report["path"], report["written"]), ("launchd", str(self.plist_path), True)
        )
        self.assertEqual(report["enable"], ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(self.plist_path)])
        self.assertEqual(self.plist_path.read_text(encoding="utf-8"), report["text"])
        self.assertEqual(stat.S_IMODE(self.plist_path.stat().st_mode), 0o600)
        self.assertEqual(os.listdir(self.plist_path.parent), [f"{LABEL}.plist"])
        self.assertEqual(
            plist_of(report["text"]),
            {
                "EnvironmentVariables": {"SFLEET_HOME": str(self.tmp / "sfleet")},
                "KeepAlive": True,
                "Label": LABEL,
                "ProcessType": "Background",
                "ProgramArguments": self.command("main"),
                "RunAtLoad": True,
                "Umask": 0o077,
            },
        )

    def test_a_path_with_spaces_quotes_dollars_percents_and_markup_survives_both_formats(self) -> None:
        awkward = self.tmp / 'up "link" $HOME %h \\n & <dir>'
        unit = str(self.installed("linux", "--dry-run", **{"--state-dir": str(awkward)})["text"])
        self.assertEqual(systemd_words(unit), self.command(state_dir=awkward))
        self.assertIn(f'"--state-dir" "{self.tmp}/up \\"link\\" $$HOME %%h \\\\n & <dir>" "--server"', unit)
        plist = self.installed("darwin", "--dry-run", **{"--state-dir": str(awkward)})["text"]
        self.assertEqual(plist_of(plist)["ProgramArguments"], self.command(state_dir=awkward))
        self.assertNotIn("<dir>", str(plist))

    def test_a_relative_or_home_relative_path_is_written_whole(self) -> None:
        with contextlib.chdir(self.tmp):
            unit = self.installed("linux", "--dry-run", **{"--state-dir": "state", "--token-file": "~/machine.token"})
        self.assertEqual(systemd_words(str(unit["text"])), self.command())

    def test_a_value_that_could_start_a_new_line_in_the_file_is_refused(self) -> None:
        for platform in PLATFORMS:
            refusals = {
                "a state folder": ({"--state-dir": str(self.tmp / "two\nlines")}, {}),
                "a keys folder": ({"--keys-dir": str(self.tmp / "keys\rExecStartPre=x")}, {}),
                "the fleet home": ({}, {"SFLEET_HOME": str(self.tmp / "sfleet\nEnvironment=X=1")}),
            }
            for label, (changes, env) in refusals.items():
                with self.subTest(platform=platform, value=label), mock.patch.dict(self.env, env):
                    code, out, err = self.install(platform, **changes)
                    self.assertEqual((code, out, err.count("\n")), (2, "", 1), err)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_a_dry_run_prints_the_file_a_real_install_writes_and_touches_nothing(self) -> None:
        for platform, path in zip(PLATFORMS, (self.unit_path, self.plist_path), strict=True):
            with self.subTest(platform=platform):
                dry = self.installed(platform, "--dry-run")
                self.assertEqual((dry["written"], dry["path"], os.listdir(self.tmp)), (False, str(path), []))
                real = self.installed(platform)
                self.assertEqual(real, {**dry, "written": True})
                self.assertEqual(path.read_text(encoding="utf-8"), dry["text"])
                shutil.rmtree(self.tmp / path.relative_to(self.tmp).parts[0])

    def test_an_output_folder_takes_the_file_and_an_older_looser_file_is_replaced_private(self) -> None:
        for platform, name in zip(PLATFORMS, (UNIT, f"{LABEL}.plist"), strict=True):
            with self.subTest(platform=platform):
                out_dir = self.tmp / f"out-{platform}"
                out_dir.mkdir()
                older = out_dir / name
                older.write_text("older\n", encoding="utf-8")
                older.chmod(0o644)
                with contextlib.chdir(self.tmp):
                    report = self.installed(platform, "--output-dir", out_dir.name)
                self.assertEqual((report["path"], list(report["enable"])[-1]), (str(older), str(older)))
                self.assertEqual(older.read_text(encoding="utf-8"), report["text"])
                self.assertEqual(stat.S_IMODE(older.stat().st_mode), 0o600)
                self.assertEqual(os.listdir(out_dir), [name])
        self.assertEqual(sorted(os.listdir(self.tmp)), ["out-darwin", "out-linux"])

    def test_install_refuses_what_run_would_refuse_and_a_system_it_has_no_file_for(self) -> None:
        refusals = {
            "no server": ("linux", {"--server": ""}, ()),
            "a remote plain http server": ("linux", {"--server": "http://example.test"}, ()),
            "no token file": ("darwin", {"--token-file": ""}, ()),
            "an unsafe machine": ("darwin", {"--machine-uid": "machine host"}, ()),
            "an unsafe fleet": ("linux", {}, ("--fleet", "Main Fleet")),
            "another system": ("win32", {}, ()),
        }
        for label, (platform, changes, extra) in refusals.items():
            with self.subTest(refusal=label):
                code, out, err = self.install(platform, *extra, **changes)
                self.assertEqual((code, out, err.count("\n")), (2, "", 1), err)
        self.assertEqual(os.listdir(self.tmp), [])


if __name__ == "__main__":
    unittest.main()
