import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from support import SafeTest

PROCESS_RUN = subprocess.run
PROCESS_POPEN = subprocess.Popen
ROOT = Path(__file__).parents[1]

STANDIN = '''import contextlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
sys.path.insert(0, str(Path(sys.path[0]) / "tests"))
import wake_key
import wake_key_push
from test_key_entry import URL, KEY_VALUE
root = Path(sys.argv.pop(1))
args = sys.argv[1:]
if not args or args.pop(0) not in {"quarterdeck", "stronk-pages"}:
    raise SystemExit(64)
if args and args[0] == "--pointers":
    pointers = Path(args[1]).read_text().splitlines()
    if pointers != ["QD_WAKE_URL=op://placeholder/wake/url", "QD_WAKE_KEY=op://placeholder/wake/key"]:
        raise SystemExit(65)
    args = args[2:]
if not args or args.pop(0) != "--":
    raise SystemExit(65)
os.environ["QD_WAKE_URL"] = URL
os.environ["QD_WAKE_KEY"] = KEY_VALUE
wake_key.ROOT_UID = os.getuid()
def forbidden(*args, **kwargs):
    raise AssertionError("external process forbidden")
def transport(argv, **options):
    for value in (URL, KEY_VALUE):
        if value in repr(argv) or value in repr(options["env"]):
            raise AssertionError("credential escaped transport boundary")
    if argv != ["tailscale", "ssh", "standin-target", "sudo", "-n", "python3", "-B", "-I", "/usr/local/lib/qd-wake/wake_key.py", "set", "bot-a"]:
        raise AssertionError("wrong standin transport")
    if options["stdout"] != subprocess.DEVNULL or options["stderr"] != subprocess.DEVNULL:
        raise AssertionError("remote output was not discarded")
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        result = wake_key.main(["set", "bot-a"], stdin=io.BytesIO(options["input"]), root=root)
    return subprocess.CompletedProcess(argv, result)
subprocess.run = transport
subprocess.Popen = forbidden
os.system = forbidden
if args == ["wake_key_push.py", "bot-a", "--host", "standin-target"]:
    result = wake_key_push.main(args[1:])
elif args == ["status"]:
    result = wake_key.main(["status"], root=root)
elif args == ["fail"]:
    result = 23
else:
    result = 65
raise SystemExit(result)
'''


class WrapperIntegration(SafeTest):
    def launch(self, arguments, script=None):
        command = [sys.executable, "-B", "-I", str(script or self.wrapper)]
        if script is None:
            command.extend([str(ROOT), str(self.directory / "server")])
        command.extend(arguments)
        with patch.object(subprocess, "Popen", PROCESS_POPEN):
            return PROCESS_RUN(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={"PATH": os.defpath, "LC_ALL": "C", "TMPDIR": os.environ["TMPDIR"]}, timeout=10, check=False)

    def test_standin_wrapper_with_optional_pointers_runs_set_then_status(self):
        from test_key_entry import URL, KEY_VALUE
        self.wrapper = self.directory / "op-run-pass"
        self.wrapper.write_text(STANDIN)
        pointers = self.directory / "pointers"
        pointers.write_text("QD_WAKE_URL=op://placeholder/wake/url\nQD_WAKE_KEY=op://placeholder/wake/key\n")
        result = self.launch(["quarterdeck", "--pointers", str(pointers), "--", "wake_key_push.py", "bot-a", "--host", "standin-target"])
        self.assertEqual(result.returncode, 0, "standin wrapper set failed")
        self.assertEqual(result.stdout, b"QD_WAKE_KEY_SET bot=bot-a host=wake.example.invalid\n")
        self.assertEqual(result.stderr, b"")
        status = self.launch(["stronk-pages", "--", "status"])
        self.assertEqual(status.returncode, 0)
        self.assertIn(b"bot=bot-a present=yes", status.stdout)
        self.assertIn(b"host=wake.example.invalid", status.stdout)
        self.assertEqual(status.stderr, b"")
        for raw in (self.wrapper.read_bytes(), pointers.read_bytes(), result.stdout, result.stderr, status.stdout, status.stderr):
            for value in (URL, KEY_VALUE):
                self.assertFalse(value.encode() in raw, "credential escaped wrapper/client surface")
        client_files = [path for path in self.directory.iterdir() if path.is_file()]
        self.assertEqual(set(client_files), {self.wrapper, pointers})
        self.assertEqual(self.launch(["quarterdeck", "--", "fail"]).returncode, 23)
        self.assertEqual(self.launch(["other", "--", "status"]).returncode, 64)
        self.assertEqual(self.launch(["quarterdeck", "status"]).returncode, 65)

    def test_isolated_cli_imports_work_and_missing_values_have_fixed_output(self):
        if os.getuid() == 0:
            self.skipTest("needs a non-root user: the key tool must refuse a non-root caller, and root bypasses that check")
        client = self.launch(["bot-a", "--host", "standin-target"], ROOT / "wake_key_push.py")
        self.assertEqual((client.returncode, client.stdout, client.stderr), (1, b"class=credentials\n", b""))
        server = self.launch(["status"], ROOT / "wake_key.py")
        self.assertEqual((server.returncode, server.stdout, server.stderr), (1, b"class=permissions\n", b""))
