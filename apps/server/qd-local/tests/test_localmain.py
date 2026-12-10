import contextlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from localfiles import FileRefusedError, private_folder
from localguard import BOOTSTRAP_FILE
from localmain import (
    SERVER_FILE,
    Runtime,
    default_home,
    default_sfleet_home,
    main,
    open_url,
    parser,
)
from seatsock import SeatSocketRefusedError

import support


class HomeTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_a_new_home_is_made_private(self) -> None:
        home = self.root / "deep" / "home"
        private_folder(home)
        self.assertEqual(stat.S_IMODE(home.stat().st_mode), 0o700)
        private_folder(home)

    def test_a_home_others_can_enter_is_refused(self) -> None:
        for mode in (0o750, 0o705, 0o770, 0o777, 0o701):
            home = self.root / f"home-{mode:o}"
            home.mkdir()
            home.chmod(mode)
            with self.subTest(mode=oct(mode)), self.assertRaises(FileRefusedError):
                private_folder(home)
            with self.assertRaises(FileRefusedError):
                Runtime(home, self.root / "sfleet", port=0)
            self.assertEqual(list(home.iterdir()), [])

    def test_a_home_that_is_a_link_or_a_file_is_refused(self) -> None:
        real = self.root / "real"
        real.mkdir(mode=0o700)
        link = self.root / "link"
        link.symlink_to(real)
        with self.assertRaises(FileRefusedError):
            private_folder(link)
        plain = self.root / "plain"
        plain.write_text("x", encoding="utf-8")
        with self.assertRaises(OSError):
            private_folder(plain)

    def test_the_default_folders_sit_under_the_user_home(self) -> None:
        self.assertEqual(default_home(), Path.home() / ".quarterdeck" / "local")
        self.assertIsInstance(default_sfleet_home(), Path)


class RuntimeTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.home = self.root / "home"

    def _run(self) -> Runtime:
        runtime = Runtime(self.home, self.root / "sfleet", port=0, poll_seconds=0.02)
        runtime.start()
        return runtime

    def test_start_writes_a_private_server_file_and_stop_removes_it(self) -> None:
        runtime = self._run()
        path = self.home / SERVER_FILE
        record = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(
            record,
            {
                "port": runtime.server.port,
                "pid": os.getpid(),
                "boot_epoch": runtime.store.boot_epoch,
            },
        )
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.home.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.lstat(self.home / "seat.sock").st_mode), 0o600)
        runtime.stop()
        self.assertFalse(path.exists())
        self.assertFalse((self.home / "seat.sock").exists())

    def test_the_boot_epoch_grows_with_every_start(self) -> None:
        first = self._run()
        epoch = first.store.boot_epoch
        first.stop()
        second = self._run()
        self.addCleanup(second.stop)
        self.assertEqual(second.store.boot_epoch, epoch + 1)

    def test_a_second_server_on_the_same_home_is_refused_untouched(self) -> None:
        first = self._run()
        self.addCleanup(first.stop)
        with self.assertRaises(SeatSocketRefusedError):
            Runtime(self.home, self.root / "sfleet", port=0)
        record = json.loads((self.home / SERVER_FILE).read_text(encoding="utf-8"))
        self.assertEqual(record["port"], first.server.port)
        newest = first.store.event(first.store.newest_seq())
        self.assertIsNotNone(newest)
        if newest is not None:
            self.assertEqual(newest.boot_epoch, first.store.boot_epoch)

    def test_open_prints_a_loopback_url_with_a_fragment_token(self) -> None:
        runtime = self._run()
        self.addCleanup(runtime.stop)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["open", "--home", str(self.home)]), 0)
        url = out.getvalue().strip()
        matched = re.fullmatch(r"http://127\.0\.0\.1:(\d+)/#bootstrap=([0-9a-f]{32})", url)
        self.assertIsNotNone(matched)
        if matched is None:
            return
        self.assertEqual(int(matched.group(1)), runtime.server.port)
        path = self.home / BOOTSTRAP_FILE
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(path.read_text())["token"], matched.group(2))
        self.assertIsNotNone(runtime.sessions.exchange(matched.group(2)))
        self.assertIsNone(runtime.sessions.exchange(matched.group(2)))
        self.assertNotEqual(open_url(self.home), url)

    def test_open_does_not_follow_a_planted_link(self) -> None:
        runtime = self._run()
        self.addCleanup(runtime.stop)
        target = self.root / "elsewhere"
        (self.home / BOOTSTRAP_FILE).symlink_to(target)
        open_url(self.home)
        self.assertFalse(target.exists())
        self.assertFalse((self.home / BOOTSTRAP_FILE).is_symlink())

    def test_open_without_a_running_server_fails(self) -> None:
        private_folder(self.home)
        with self.assertRaises(SystemExit):
            open_url(self.home)
        stale = {"port": 1, "pid": 2**22 + 12345, "boot_epoch": 1}
        path = self.home / SERVER_FILE
        path.write_text(json.dumps(stale), encoding="utf-8")
        path.chmod(0o600)
        with self.assertRaises(SystemExit):
            open_url(self.home)
        self.assertFalse((self.home / BOOTSTRAP_FILE).exists())


class ArgumentTest(unittest.TestCase):
    def test_serve_takes_the_documented_flags(self) -> None:
        given = parser().parse_args(
            [
                "serve",
                "--port",
                "0",
                "--home",
                "/tmp/home",
                "--sfleet-home",
                "/tmp/sfleet",
                "--bundle",
                "/tmp/site",
                "--read-only-decisions",
            ]
        )
        self.assertEqual((given.command, given.port), ("serve", 0))
        self.assertEqual(given.home, Path("/tmp/home"))
        self.assertEqual(given.sfleet_home, Path("/tmp/sfleet"))
        self.assertEqual(given.bundle, Path("/tmp/site"))
        self.assertTrue(given.read_only_decisions)
        plain = parser().parse_args(["serve", "--port", "8787"])
        self.assertFalse(plain.read_only_decisions)
        self.assertIsNone(plain.bundle)

    def test_there_is_no_way_to_name_a_bind_address(self) -> None:
        refused = (
            ["serve", "--port", "0", "--host", "0.0.0.0"],
            ["serve", "--port", "0", "--bind", "::"],
            ["serve", "--port", "70000"],
            ["serve", "--port", "-1"],
            ["serve"],
        )
        for arguments in refused:
            with (
                self.subTest(arguments=arguments),
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                parser().parse_args(arguments)

    def test_the_launcher_is_an_executable_python_script(self) -> None:
        launcher = support.SOURCE / "qd-local"
        self.assertTrue(os.access(launcher, os.X_OK))
        first = launcher.read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(first, "#!/usr/bin/env python3")
        done = subprocess.run(
            [sys.executable, "-B", str(launcher), "serve", "--help"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        self.assertEqual(done.returncode, 0)
        self.assertIn("--read-only-decisions", done.stdout)
        self.assertNotIn("--host", done.stdout)


if __name__ == "__main__":
    unittest.main()
