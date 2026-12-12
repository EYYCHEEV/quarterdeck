import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import random
import re
import shutil
import string
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest
import zipfile
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
HASH = chr(35)


def load_module(name):
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(HERE / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


class TempRepo:
    def __enter__(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.directory.name)
        git(self.root, "init", "-q")
        return self

    def __exit__(self, *exc):
        self.directory.cleanup()

    def add(self, name, content, mode="w"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if mode == "wb":
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        git(self.root, "add", name)
        return path

    def link(self, name, target):
        path = self.root / name
        os.symlink(target, path)
        git(self.root, "add", name)


class NoCommentsTest(unittest.TestCase):
    def run_check(self, repo):
        env = {**os.environ, "NO_COMMENTS_ROOT": str(repo.root)}
        return subprocess.run([sys.executable, str(HERE / "no-comments")], capture_output=True, text=True, env=env)

    def test_clean_files_pass(self):
        with TempRepo() as repo:
            repo.add("a.py", "x = 1\n")
            repo.add("b.yml", "key: \"value " + HASH + " kept in quotes\"\n")
            repo.add("c.sh", HASH + "!/bin/sh\necho \"$" + HASH + "\"\n")
            repo.add("d.css", "a { content: \"/* kept */\"; }\n")
            result = self.run_check(repo)
            self.assertEqual(result.returncode, 0, result.stdout)

    def test_python_comment_and_docstring_fail(self):
        with TempRepo() as repo:
            repo.add("a.py", "x = 1  " + HASH + " why\n")
            repo.add("b.py", "def f():\n    \"\"\"words\"\"\"\n    return 1\n")
            result = self.run_check(repo)
            self.assertEqual(result.returncode, 1)
            self.assertIn("a.py:1 comment", result.stdout)
            self.assertIn("b.py:2 docstring", result.stdout)
            self.assertNotIn("why", result.stdout)

    def test_yaml_shell_style_html_and_typescript_comments_fail(self):
        with TempRepo() as repo:
            repo.add("a.yml", HASH + " note\nkey: value\n")
            repo.add("b.yml", "key: value " + HASH + " note\n")
            repo.add("c.sh", HASH + "!/bin/sh\n" + HASH + " note\n")
            repo.add("d.css", "a { color: red; } /* note */\n")
            repo.add("e.html", "<p>x</p><!-- note -->\n")
            repo.add("f.ts", "const a = 1;\n// note\n")
            result = self.run_check(repo)
            self.assertEqual(result.returncode, 1)
            for expected in ("a.yml:1", "b.yml:1", "c.sh:2", "d.css:1", "e.html:1", "f.ts:2"):
                self.assertIn(expected, result.stdout)

    def test_a_script_with_a_python_shebang_is_checked_as_python(self):
        with TempRepo() as repo:
            repo.add("tool", HASH + "!/usr/bin/env python3\nx = 1  " + HASH + " note\n")
            result = self.run_check(repo)
            self.assertEqual(result.returncode, 1)
            self.assertIn("tool:2 comment", result.stdout)

    def test_python_comments_before_a_tokenizer_error_are_still_reported(self):
        with TempRepo() as repo:
            repo.add("a.py", "x = 1  " + HASH + " note\ny = (\n")
            result = self.run_check(repo)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertEqual(result.stdout.splitlines()[:-1], ["a.py:1 comment", "a.py:1 unparsable"])

    def test_module_and_commonjs_typescript_comments_fail(self):
        with TempRepo() as repo:
            repo.add("a.mts", "const a = 1;\n// note\n")
            repo.add("b.cts", "const b = 1;\n/* note */\n")
            result = self.run_check(repo)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn("a.mts:2 comment", result.stdout)
            self.assertIn("b.cts:2 comment", result.stdout)

    def test_trailing_and_inline_typescript_comments_fail(self):
        with TempRepo() as repo:
            repo.add("a.ts", "export const x = 1; // note\n")
            repo.add("b.mjs", "const y = /* note */ 1;\n")
            repo.add("c.ts", "const z = [\n  1, // note\n  2,\n];\n")
            result = self.run_check(repo)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertEqual(result.stdout.splitlines()[:-1], ["a.ts:1 comment", "b.mjs:1 comment", "c.ts:2 comment"])

    def test_a_typescript_block_comment_over_several_lines_reports_its_first_line_once(self):
        with TempRepo() as repo:
            repo.add("a.ts", "const a = 1;\nconst b = 2; /* one\n * two\n three */\nconst c = 3;\n")
            result = self.run_check(repo)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertEqual(result.stdout.splitlines()[:-1], ["a.ts:2 comment"])

    def test_comment_marks_inside_typescript_strings_templates_and_regular_expressions_pass(self):
        lines = [
            'const a = "http://example.com/*x*/" + \'it\\\'s // kept\';',
            "const b = `",
            "// kept",
            " * kept ${a + \"// kept\" + `/* ${a} */` + { k: \"}\" }.k} /* kept */",
            "`;",
            "const c = /\\/\\*/.test(a) || /[/]/.test(b) || /[\"'`]\\/\\//g.test(a);",
            "const d = a.length / 2 / b.length;",
            "const e = a.split(\"/\").length / 2; // note",
        ]
        with TempRepo() as repo:
            repo.add("a.ts", "\n".join(lines) + "\n")
            result = self.run_check(repo)
            self.assertEqual(result.stdout.splitlines()[:-1], ["a.ts:8 comment"])

    def test_a_typescript_non_null_assertion_before_a_division_does_not_hide_a_comment(self):
        with TempRepo() as repo:
            repo.add("a.ts", "const half = width! / 2 // note\n")
            repo.add("b.ts", "const half = width! / 2; const q = items[0]! / call()! / 3;\n")
            repo.add("c.ts", "const ok = !/a\\/\\/b/.test(x);\n")
            repo.add("d.ts", "const ok = !/a/.test(x) // note\n")
            result = self.run_check(repo)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertEqual(result.stdout.splitlines()[:-1], ["a.ts:1 comment", "d.ts:1 comment"])

    def test_a_typescript_exclamation_mark_is_postfix_only_directly_after_a_value_on_the_same_line(self):
        lines = [
            "const a = names[\"n\"]! / 2 // note",
            "const b = `x`! / 2 // note",
            "const c = \"s\"! / 2 // note",
            "const d = width!! / 2 // note",
            "let ready!: boolean;",
            "const e = width",
            "!/x\\/\\/y/.test(e);",
            "if (ready) { } !/q\\/\\/r/.test(e);",
            "const f = width !== /z\\/\\/z/.test(e);",
            "const g = ready && !/k\\/\\/k/.test(e) || typeof !/m\\/\\/m/.test(e);",
        ]
        with TempRepo() as repo:
            repo.add("a.ts", "\n".join(lines) + "\n")
            result = self.run_check(repo)
            self.assertEqual(result.stdout.splitlines()[:-1], [f"a.ts:{line} comment" for line in (1, 2, 3, 4)])

    def test_jsx_text_is_not_a_comment_and_a_comment_in_a_jsx_expression_or_tag_is(self):
        lines = [
            "export const a = (",
            "  <a href=\"http://example.com\" title='/* kept */'>",
            "    http://example.com isn't // kept",
            "    {/* note */}",
            "    <br /> {\"// kept\"} <b /* note */ />",
            "  </a>",
            ");",
            "export const b = a ? <>http://example.com</> : <i>/* kept */</i>;",
            "export const c = <T,>(x: T) => x; // note",
            "export type D = <T>(x: T, y: (z: T) => void) => T; // note",
            "export const e = <Pick<string> value=\"// kept\" />; // note",
        ]
        with TempRepo() as repo:
            repo.add("a.tsx", "\n".join(lines) + "\n")
            result = self.run_check(repo)
            expected = ["a.tsx:4 comment", "a.tsx:5 comment", "a.tsx:9 comment", "a.tsx:10 comment", "a.tsx:11 comment"]
            self.assertEqual(result.stdout.splitlines()[:-1], expected)

    def test_typescript_that_never_closes_a_template_is_reported_as_unparsable(self):
        with TempRepo() as repo:
            repo.add("a.ts", "function f() {\n  const b = `never closed // kept\n}\n")
            result = self.run_check(repo)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertEqual(result.stdout.splitlines()[:-1], ["a.ts:2 unparsable"])

    def test_a_first_line_hash_in_typescript_fails_except_in_the_qd_stand_in(self):
        with TempRepo() as repo:
            repo.add("a.ts", HASH + "!/usr/bin/env bun\nconst a = 1;\n")
            repo.add("test/standin-qd.ts", HASH + "!/usr/bin/env bun\nconst a = 1; // note\n")
            result = self.run_check(repo)
            self.assertEqual(result.stdout.splitlines()[:-1], ["a.ts:1 comment", "test/standin-qd.ts:2 comment"])

    def test_the_workflow_runs_the_comment_check_on_every_pull_request_and_never_behind_a_gate(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("\non:\n  pull_request:\n  push:\n", text)
        job = re.search(r"^  no-comments:\n(.*?)^  [A-Za-z0-9_-]+:\n", text, re.DOTALL | re.MULTILINE)
        self.assertIsNotNone(job)
        lines = job.group(1).splitlines()
        self.assertEqual([line for line in lines if line.lstrip().startswith(("if:", "- if:", "needs:", "continue-on-error:"))], [])
        self.assertIn("        run: python3 tools/ci/no-comments", lines)
        self.assertIn("      - no-comments\n", text)
        self.assertIn("      COMMENTS_RESULT: ${{ needs.no-comments.result }}\n", text)
        self.assertRegex(text, r'\n          for result in [^\n]*"\$COMMENTS_RESULT"[^\n]*; do\n            test "\$result" = success \|\| exit 1\n')


class FileKindsTest(unittest.TestCase):
    def run_check(self, repo):
        env = {**os.environ, "FILE_KINDS_ROOT": str(repo.root)}
        return subprocess.run([sys.executable, str(HERE / "file-kinds")], capture_output=True, text=True, env=env)

    def test_text_files_and_listed_binaries_pass(self):
        with TempRepo() as repo:
            blob = b"\x89PNG\x00data"
            repo.add("a.txt", "hello\n")
            repo.add("pic.png", blob, "wb")
            repo.add("tools/ci/binaries.txt", hashlib.sha256(blob).hexdigest() + "  pic.png\n")
            result = self.run_check(repo)
            self.assertEqual(result.returncode, 0, result.stdout)

    def test_symlink_unlisted_binary_changed_binary_and_stale_entry_fail(self):
        with TempRepo() as repo:
            repo.add("a.txt", "hello\n")
            repo.link("link", "a.txt")
            repo.add("loose.bin", b"\x00\x01", "wb")
            repo.add("changed.bin", b"\x00\x02", "wb")
            lines = [hashlib.sha256(b"other").hexdigest() + "  changed.bin", hashlib.sha256(b"x").hexdigest() + "  gone.bin"]
            repo.add("tools/ci/binaries.txt", "\n".join(lines) + "\n")
            result = self.run_check(repo)
            self.assertEqual(result.returncode, 1)
            for expected in ("link special-or-symlink", "loose.bin binary-not-listed", "changed.bin binary-hash-differs", "gone.bin binaries-list-entry-without-binary"):
                self.assertIn(expected, result.stdout)


def tar_bytes(files, links=None, mode="w"):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode=mode) as bundle:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            bundle.addfile(info, io.BytesIO(data))
        for name, target in (links or {}).items():
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            bundle.addfile(info)
    return buffer.getvalue()


def tar_gz(files):
    return tar_bytes(files, mode="w:gz")


def zip_bytes(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, data in files.items():
            bundle.writestr(name, data)
    return buffer.getvalue()


def with_last_byte_flipped(data):
    return data[:-1] + bytes([data[-1] ^ 0xFF])


def pin_for(archive, **extra):
    script = b"#!/bin/sh\necho v1.2.3\n"
    pin = {
        "version": "1.2.3",
        "url": "https://example.test/tool.tar.gz",
        "format": "tar.gz",
        "bytes": len(archive),
        "sha256": hashlib.sha256(archive).hexdigest(),
        "extract_dir": ".",
        "binary": "tool/bin/tool",
        "binary_sha256": hashlib.sha256(script).hexdigest(),
        "version_args": ["--version"],
        "version_output": "v1.2.3",
    }
    pin.update(extra)
    return pin


class FetchPinnedTest(unittest.TestCase):
    def setUp(self):
        self.module = load_module("fetch-pinned")
        self.script = b"#!/bin/sh\necho v1.2.3\n"
        self.archive = tar_gz({"tool/bin/tool": self.script})
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patcher = mock.patch.dict(os.environ, {"RUNNER_TEMP": self.temp.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def serve(self, *payloads):
        queue = list(payloads)

        def opener(url):
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return io.BytesIO(item)

        return mock.patch.object(self.module, "open_url", opener)

    def run_main(self, pin):
        pins = pathlib.Path(self.temp.name) / "pins.json"
        pins.write_text(json.dumps({"tool": pin}), encoding="utf-8")
        with mock.patch.object(self.module, "PINS_FILE", pins):
            return self.module.main(["fetch-pinned", "tool"])

    def failure(self, pin):
        shown = io.StringIO()
        with contextlib.redirect_stderr(shown):
            self.assertEqual(self.run_main(pin), 1)
        return shown.getvalue()

    def zstd(self, data):
        zstd = self.module.zstd_module()
        if zstd is not None:
            return zstd.compress(data)
        if shutil.which("zstd") is None:
            self.skipTest("zstd is not installed")
        return subprocess.run(["zstd", "-c"], input=data, capture_output=True, check=True).stdout

    def conda(self, files, links=None, payloads=("pkg-tool-1.2.3-0.tar.zst",)):
        packed = self.zstd(tar_bytes(files, links))
        members = {"metadata.json": b"{}", "info-tool-1.2.3-0.tar.zst": self.zstd(tar_bytes({}))}
        members.update(dict.fromkeys(payloads, packed))
        return zip_bytes(members)

    def test_a_matching_download_is_unpacked_and_verified(self):
        with self.serve(self.archive):
            self.assertEqual(self.run_main(pin_for(self.archive)), 0)
        self.assertTrue((pathlib.Path(self.temp.name) / "pinned" / "tool" / "bin" / "tool").is_file())

    def test_one_failed_attempt_is_retried_once(self):
        with self.serve(OSError("reset"), self.archive):
            self.assertEqual(self.run_main(pin_for(self.archive)), 0)

    def test_two_failed_attempts_fail_the_job(self):
        with self.serve(OSError("reset"), OSError("reset")):
            self.assertEqual(self.run_main(pin_for(self.archive)), 1)

    def test_a_wrong_archive_hash_fails_and_never_falls_back(self):
        other = with_last_byte_flipped(self.archive)
        self.assertEqual(len(other), len(self.archive))
        with self.serve(other, other), mock.patch.object(self.module, "extract") as extract:
            self.assertIn("tool: archive sha256 differs from the pin", self.failure(pin_for(self.archive)))
        extract.assert_not_called()
        self.assertFalse((pathlib.Path(self.temp.name) / "pinned" / "tool" / "bin" / "tool").exists())

    def test_a_wrong_size_fails(self):
        with self.serve(self.archive, self.archive):
            self.assertEqual(self.run_main(pin_for(self.archive, bytes=len(self.archive) + 1)), 1)

    def test_a_wrong_binary_hash_fails(self):
        with self.serve(self.archive):
            self.assertEqual(self.run_main(pin_for(self.archive, binary_sha256="0" * 64)), 1)

    def test_a_wrong_version_output_fails(self):
        with self.serve(self.archive):
            self.assertEqual(self.run_main(pin_for(self.archive, version_output="v9.9.9")), 1)

    def test_a_member_that_leaves_the_target_folder_fails(self):
        evil = tar_gz({"../escape": b"x"})
        with self.serve(evil):
            self.assertEqual(self.run_main(pin_for(evil)), 1)
        self.assertFalse((pathlib.Path(self.temp.name) / "escape").exists())

    def test_a_zip_member_that_leaves_the_target_folder_fails(self):
        evil = zip_bytes({"../escape": b"x"})
        with self.serve(evil):
            self.assertEqual(self.run_main(pin_for(evil, format="zip")), 1)

    def test_a_conda_archive_is_unpacked_and_verified(self):
        archive = self.conda({"tool/bin/tool": self.script}, {"tool/bin/same": "tool"})
        with self.serve(archive):
            self.assertEqual(self.run_main(pin_for(archive, format="conda")), 0)
        folder = pathlib.Path(self.temp.name) / "pinned" / "tool" / "bin"
        self.assertEqual((folder / "tool").read_bytes(), self.script)
        self.assertEqual(os.readlink(folder / "same"), "tool")

    def test_a_conda_archive_with_a_wrong_hash_fails_before_extraction(self):
        archive = self.conda({"tool/bin/tool": self.script})
        tampered = with_last_byte_flipped(archive)
        self.assertEqual(len(tampered), len(archive))
        with self.serve(tampered, tampered), mock.patch.object(self.module, "extract") as extract:
            self.assertIn("tool: archive sha256 differs from the pin", self.failure(pin_for(archive, format="conda")))
        extract.assert_not_called()
        self.assertFalse((pathlib.Path(self.temp.name) / "pinned" / "tool").exists())

    def test_a_conda_archive_is_unpacked_by_the_zstd_program_where_python_has_no_zstd(self):
        if shutil.which("zstd") is None:
            self.skipTest("zstd is not installed")
        archive = self.conda({"tool/bin/tool": self.script})
        with self.serve(archive), mock.patch.object(self.module, "zstd_module", return_value=None):
            self.assertEqual(self.run_main(pin_for(archive, format="conda")), 0)
        self.assertEqual((pathlib.Path(self.temp.name) / "pinned" / "tool" / "bin" / "tool").read_bytes(), self.script)

    def test_a_conda_archive_fails_where_there_is_no_zstd_at_all(self):
        archive = self.conda({"tool/bin/tool": self.script})
        with (
            self.serve(archive),
            mock.patch.object(self.module, "zstd_module", return_value=None),
            mock.patch.object(self.module.shutil, "which", return_value=None),
        ):
            self.assertIn("tool: zstd is required to unpack conda archives", self.failure(pin_for(archive, format="conda")))
        self.assertFalse((pathlib.Path(self.temp.name) / "pinned" / "tool").exists())

    def test_a_conda_payload_that_is_not_zstd_fails_in_python_and_in_the_zstd_program(self):
        archive = zip_bytes({"pkg-tool-1.2.3-0.tar.zst": b"not zstd"})
        python = self.module.zstd_module()
        unpackers = {} if python is None else {"python": python}
        if shutil.which("zstd") is not None:
            unpackers["program"] = None
        for unpacker, module in unpackers.items():
            with self.subTest(unpacker), self.serve(archive), mock.patch.object(self.module, "zstd_module", return_value=module):
                self.assertIn("tool: zstd could not unpack the conda archive", self.failure(pin_for(archive, format="conda")))

    def test_a_conda_archive_without_exactly_one_package_payload_fails(self):
        none = zip_bytes({"metadata.json": b"{}", "info-tool-1.2.3-0.tar.zst": b""})
        two = self.conda({"tool/bin/tool": self.script}, payloads=("pkg-tool-1.2.3-0.tar.zst", "pkg-tool-1.2.3-1.tar.zst"))
        for name, archive in (("none", none), ("two", two)):
            with self.subTest(name), self.serve(archive):
                self.assertIn("tool: conda archive does not hold exactly one pkg-*.tar.zst", self.failure(pin_for(archive, format="conda")))
        self.assertFalse((pathlib.Path(self.temp.name) / "pinned" / "tool").exists())

    def test_a_conda_payload_name_that_leaves_its_folder_fails(self):
        archive = self.conda({"tool/bin/tool": self.script}, payloads=("pkg-/../../escape.tar.zst",))
        with self.serve(archive):
            self.assertIn("tool: archive member leaves the target folder", self.failure(pin_for(archive, format="conda")))
        self.assertFalse((pathlib.Path(self.temp.name) / "pinned" / "tool").exists())

    def test_a_conda_member_that_leaves_the_target_folder_fails(self):
        archive = self.conda({"../escape": b"x"})
        with self.serve(archive):
            self.assertIn("tool: archive member leaves the target folder", self.failure(pin_for(archive, format="conda")))
        self.assertFalse((pathlib.Path(self.temp.name) / "escape").exists())

    def test_a_conda_symlink_that_leaves_the_target_folder_fails(self):
        archive = self.conda({"tool/bin/tool": self.script}, {"tool/out": "../../outside"})
        with self.serve(archive):
            self.assertIn("tool: archive link leaves the target folder", self.failure(pin_for(archive, format="conda")))
        self.assertFalse(os.path.lexists(pathlib.Path(self.temp.name) / "pinned" / "tool"))

    def test_an_unknown_name_is_a_usage_error(self):
        self.assertEqual(self.module.main(["fetch-pinned", "nothing-like-this"]), 2)

    def test_the_committed_pins_name_every_check(self):
        pins = json.loads((HERE / "pins.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(pins), ["chrome-headless-shell", "gitleaks", "node", "openssl", "uv"])
        for name, pin in pins.items():
            self.assertEqual(len(pin["sha256"]), 64, name)
            self.assertTrue(pin["url"].startswith("https://"), name)


REPO = HERE.parent.parent
COMMIT_HOOK = REPO / ".githooks" / "pre-commit"
HOOK_INSTALLER = HERE / "install-hooks.sh"
STATIC_COMMAND = "python3 -B tools/ci/check_static.py --no-comments --lint --format --types --dead-code --secrets --contracts"
STATIC_FLAGS = STATIC_COMMAND.split()[3:]
STATIC_TOOLS = ("git", "uvx", "gitleaks")
REQUIRE_STATIC_TOOLS = "QD_REQUIRE_STATIC_TOOLS"
HOOK_CHECKOUT = (
    "pyproject.toml",
    "tools/ci/no-comments",
    "tools/ci/check_static.py",
    "tools/ci/gitleaks.toml",
    "packages/qd-cli/qd_cli",
    "packages/qd-cli/bin",
    "omp-quarterdeck/lock-holder.py",
    "apps/server/api/contracts-v1",
    "apps/server/qd-local",
    ".githooks/pre-commit",
)
CHECKER = "tools/ci/check_static.py"
TRACKED = "packages/qd-cli/qd_cli/status.py"
UNTRACKED = "packages/qd-cli/qd_cli/untracked.py"
CLEAN = "clean.txt"
STAGED_CHECKER = "import json\nimport sys\n\nprint(json.dumps(sys.argv[1:]))\nsys.exit(3)\n"


def planted_token():
    alphabet = string.ascii_letters + string.digits
    seeded = random.Random(20261210)
    return "ghp_" + "".join(seeded.choice(alphabet) for _ in range(36))


def bad_python():
    return f'import os\n\nTOKEN = "{planted_token()}"\n'


class CommitHookTest(unittest.TestCase):
    def repo(self):
        repo = TempRepo()
        repo.__enter__()
        self.addCleanup(repo.__exit__)
        for source, name in ((COMMIT_HOOK, ".githooks/pre-commit"), (HOOK_INSTALLER, "tools/ci/install-hooks.sh")):
            target = repo.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(source, target)
        (repo.root / "docs/deep").mkdir(parents=True)
        return repo.root

    def run_script(self, root, name, cwd):
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        return subprocess.run([str(root / name)], cwd=cwd, env=env, capture_output=True, text=True, timeout=30)

    def test_both_scripts_can_be_started_as_programs(self):
        for path in (COMMIT_HOOK, HOOK_INSTALLER):
            self.assertTrue(os.access(path, os.X_OK), path.name)

    def test_the_installer_points_its_own_repository_at_the_hook_folder_each_time_it_runs(self):
        root = self.repo()
        outside = root.parent
        for cwd in (root / "docs/deep", outside, root):
            result = self.run_script(root, "tools/ci/install-hooks.sh", cwd)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, ".githooks\n", ""))
        stored = subprocess.run(["git", "config", "--local", "--get-all", "core.hooksPath"], cwd=root, capture_output=True, text=True)
        self.assertEqual(stored.stdout, ".githooks\n")


class StagedCommitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        missing = [tool for tool in STATIC_TOOLS if shutil.which(tool) is None]
        if missing and os.environ.get(REQUIRE_STATIC_TOOLS) == "1":
            raise AssertionError(f"the commit hook tests need these tools on PATH: {missing}")
        if missing:
            raise unittest.SkipTest(f"these tools are not on PATH: {missing}")

    def setUp(self):
        base = pathlib.Path(tempfile.mkdtemp(prefix="qd-hook-"))
        self.addCleanup(shutil.rmtree, base, True)
        self.root = base / "checkout"
        self.scratch = base / "scratch"
        self.scratch.mkdir()
        for name in HOOK_CHECKOUT:
            source = REPO / name
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                shutil.copy2(source, target)
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        for role in ("AUTHOR", "COMMITTER"):
            self.env.update({f"GIT_{role}_NAME": "bot-a", f"GIT_{role}_EMAIL": "bot-a@example.com"})
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", TMPDIR=str(self.scratch))
        self.git("init", "-q")
        self.git("add", "--all")
        self.git("commit", "-q", "--no-verify", "-m", "base")
        self.git("config", "core.hooksPath", ".githooks")

    def git(self, *args):
        done = subprocess.run(["git", *args], cwd=self.root, env=self.env, check=True, capture_output=True, text=True)
        return done.stdout

    def commit(self, *args, cwd=None):
        command = ["git", "commit", *args]
        return subprocess.run(command, cwd=cwd or self.root, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=300)

    def write(self, name, text):
        (self.root / name).write_text(text, encoding="utf-8")

    def spoil(self, name):
        original = (self.root / name).read_text(encoding="utf-8")
        self.write(name, original + bad_python())
        return original

    def commits(self):
        return int(self.git("rev-list", "--count", "HEAD"))

    def last_commit_files(self):
        return self.git("show", "--name-only", "--format=", "HEAD").split()

    def left_in_scratch(self):
        return sorted(path.name for path in self.scratch.iterdir())

    def test_a_staged_bad_file_blocks_the_commit_even_after_its_working_copy_is_fixed(self):
        original = self.spoil(TRACKED)
        self.git("add", TRACKED)
        self.write(TRACKED, original)
        done = self.commit("-m", "bad staged file")
        self.assertNotEqual(done.returncode, 0, done.stdout)
        for expected in ("check_static: lint: FAIL", "F401", "status.py", "check_static: secrets: FAIL"):
            self.assertIn(expected, done.stdout)
        self.assertEqual(self.commits(), 1)
        self.assertEqual(self.left_in_scratch(), [])

    def test_an_untracked_file_with_a_secret_and_a_lint_error_does_not_block_a_clean_commit_from_a_subfolder(self):
        self.write(UNTRACKED, bad_python())
        self.write(CLEAN, "clean\n")
        self.git("add", CLEAN)
        done = self.commit("-m", "clean staged file", cwd=self.root / "packages" / "qd-cli")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("check_static: 7 passed, 0 failed", done.stdout)
        self.assertEqual((self.commits(), self.last_commit_files()), (2, [CLEAN]))
        self.assertEqual(self.left_in_scratch(), [])

    def test_commit_all_and_commit_by_path_are_judged_by_what_they_would_commit(self):
        self.spoil(TRACKED)
        blocked = self.commit("-a", "-m", "bad tracked change")
        self.assertNotEqual(blocked.returncode, 0, blocked.stdout)
        self.assertIn("check_static: lint: FAIL", blocked.stdout)
        self.assertEqual(self.commits(), 1)
        self.git("add", TRACKED)
        self.write(CLEAN, "clean\n")
        self.git("add", CLEAN)
        passed = self.commit("-m", "clean path only", CLEAN)
        self.assertEqual(passed.returncode, 0, passed.stdout)
        self.assertEqual((self.commits(), self.last_commit_files()), (2, [CLEAN]))
        self.assertEqual(self.left_in_scratch(), [])

    def test_the_staged_checker_gets_all_seven_checks_from_a_subfolder_and_its_exit_status_is_passed_on(self):
        self.write(CHECKER, STAGED_CHECKER)
        self.git("add", CHECKER)
        shutil.copy2(REPO / CHECKER, self.root / CHECKER)
        hook = str(self.root / ".githooks" / "pre-commit")
        done = subprocess.run([hook], cwd=self.root / "apps" / "server" / "api", env=self.env, capture_output=True, text=True, timeout=300)
        self.assertEqual((done.returncode, done.stderr), (3, ""))
        self.assertEqual(json.loads(done.stdout), STATIC_FLAGS)
        self.assertEqual(self.left_in_scratch(), [])


WORKFLOW = HERE.parent.parent / ".github" / "workflows" / "ci.yml"
UPLOAD_ACTION = "actions/upload-artifact@"
PICTURE_ONLY_REFUSAL = "! -name '*.png'"


def workflow_steps(text):
    steps = []
    job = None
    step = None
    in_jobs = False
    for line in text.split("\n"):
        if line == "jobs:":
            in_jobs = True
            continue
        if not in_jobs:
            continue
        job_line = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if job_line:
            job = job_line.group(1)
            step = None
            continue
        if line.startswith("      - "):
            step = {"job": job, "lines": []}
            steps.append(step)
        if step is not None:
            step["lines"].append(line)
    return steps


def step_value(step, key):
    pattern = re.compile(r"^( *)(- )?" + re.escape(key) + r":[ ]*(.*)$")
    lines = step["lines"]
    for index, line in enumerate(lines):
        match = pattern.match(line)
        if not match:
            continue
        value = match.group(3).strip()
        if value not in ("|", ">"):
            return value
        indent = len(match.group(1)) + (2 if match.group(2) else 0)
        block = []
        for follow in lines[index + 1:]:
            if follow.strip() and len(follow) - len(follow.lstrip(" ")) <= indent:
                break
            block.append(follow.strip())
        return "\n".join(part for part in block if part)
    return None


class MoveB2Test(unittest.TestCase):
    def test_server_uses_the_same_pinned_node_steps_before_the_lane(self):
        steps = workflow_steps(WORKFLOW.read_text(encoding="utf-8"))
        server = [step for step in steps if step["job"] == "server"]
        self.assertEqual([step_value(step, "name") for step in server], [
            "Checkout",
            "Fetch the pinned Node",
            "Put the pinned Node first on the path",
            "Server suites, one process each",
        ])
        web = [step for step in steps if step["job"] == "web-static"]
        for index in (1, 2):
            self.assertEqual(server[index]["lines"], web[index]["lines"])
        self.assertEqual(step_value(server[1], "run"), "python3 tools/ci/fetch-pinned node")
        self.assertEqual(step_value(server[2], "run"), 'echo "$RUNNER_TEMP/pinned/node-v22.21.0-linux-x64/bin" >> "$GITHUB_PATH"')
        self.assertEqual(step_value(server[3], "run"), "python3 deploy/server_lane.py")

    def test_missing_node_exits_with_one_line_before_running_any_suite(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            suite = root / "app" / "captain-app"
            suite.mkdir(parents=True)
            marker = root / "suite-ran"
            (suite / "test_probe.py").write_text(
                "from pathlib import Path\n"
                + "Path(" + repr(str(marker)) + ").write_text('ran')\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                [sys.executable, "-B", str(HERE.parent.parent / "deploy" / "server_lane.py"), "--tree", str(root), "captain-app"],
                env={"PATH": str(root / "no-programs"), "HOME": str(root), "PYTHONDONTWRITEBYTECODE": "1"},
                capture_output=True, text=True, timeout=10,
            )
            self.assertFalse(marker.exists(), "a suite ran without node")
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stderr, "")
            self.assertEqual(result.stdout, "missing node: captain-app test_chat_bubbles, test_chat_chime, test_chat_page, test_chat_windowing require it\n")

    def test_scan_exceptions_cover_only_the_five_exact_digest_fields(self):
        path = HERE / "gitleaks.toml"
        self.assertTrue(path.is_file())
        config = tomllib.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(set(config), {"extend", "allowlists"})
        self.assertEqual(config["extend"], {"useDefault": True})
        expected = {
            r"^deploy/captain-app/package-manifest\.json$": ("auth_bridge.py", "captain_auth.py"),
            r"^deploy/qd-web/package-manifest\.json$": ("auth_bridge.py", "chat_api.py"),
            r"^deploy/containers/test_layout\.py$": ("first_start/password_file.py",),
        }
        self.assertEqual(len(config["allowlists"]), 3)
        seen = set()
        for block in config["allowlists"]:
            self.assertEqual(set(block), {"description", "targetRules", "condition", "paths", "regexTarget", "regexes"})
            self.assertIsInstance(block["description"], str)
            self.assertTrue(block["description"].strip())
            self.assertEqual(block["targetRules"], ["generic-api-key"])
            self.assertEqual(block["condition"], "AND")
            self.assertEqual(block["regexTarget"], "line")
            self.assertEqual(len(block["paths"]), 1)
            path_pattern = block["paths"][0]
            self.assertIn(path_pattern, expected)
            self.assertNotIn(path_pattern, seen)
            seen.add(path_pattern)
            fields = expected[path_pattern]
            self.assertEqual(block["regexes"], [
                r'^\n?    "' + re.escape(field) + '": "[0-9a-f]{64}",?$'
                for field in fields
            ])
            for field, pattern in zip(fields, block["regexes"]):
                line = '    "' + field + '": "' + "a" * 64 + '"'
                for ending in ("", ","):
                    self.assertIsNotNone(re.fullmatch(pattern, line + ending))
                for value in ("a" * 63, "a" * 65, "A" * 64, "g" * 64):
                    self.assertIsNone(re.fullmatch(pattern, '    "' + field + '": "' + value + '",'))
                for changed in (" " + line, line + " ", line.replace(field, "other_password.py")):
                    self.assertIsNone(re.fullmatch(pattern, changed))
        self.assertEqual(seen, set(expected))

    def test_five_real_fields_match_gitleaks_line_shapes_and_fail_closed(self):
        config = tomllib.loads((HERE / "gitleaks.toml").read_text(encoding="utf-8"))
        fields = {
            "deploy/captain-app/package-manifest.json": ("auth_bridge.py", "captain_auth.py"),
            "deploy/qd-web/package-manifest.json": ("auth_bridge.py", "chat_api.py"),
            "deploy/containers/test_layout.py": ("first_start/password_file.py",),
        }
        for filename, names in fields.items():
            block = next(block for block in config["allowlists"] if re.fullmatch(block["paths"][0], filename))
            lines = (HERE.parent.parent / filename).read_bytes().decode("utf-8").split("\n")
            self.assertEqual(len(block["regexes"]), len(names))
            for name, pattern in zip(names, block["regexes"]):
                line = next(line for line in lines if line.startswith('    "' + name + '": "'))
                value = line.split('"')[3]
                for shape, target in (("bare", line), ("mid-fragment", "\n" + line)):
                    with self.subTest(file=filename, field=name, shape=shape):
                        self.assertTrue(re.fullmatch(pattern, target) is not None)
                invalid = {
                    "two leading newlines": "\n\n" + line,
                    "space before newline": " \n" + line,
                    "tab before newline": "\t\n" + line,
                    "trailing newline": line + "\n",
                    "trailing carriage return": line + "\r",
                    "63-character value": line.replace(value, value[:-1], 1),
                    "65-character value": line.replace(value, value + "0", 1),
                    "uppercase hex value": line.replace(value, value.upper(), 1),
                    "five spaces without newline": " " + line,
                }
                for shape, target in invalid.items():
                    with self.subTest(file=filename, field=name, shape=shape):
                        self.assertTrue(re.fullmatch(pattern, target) is None)

    def test_both_public_scan_commands_load_the_explicit_configuration(self):
        steps = workflow_steps(WORKFLOW.read_text(encoding="utf-8"))
        commands = [
            line.strip()
            for step in steps if step["job"] == "leaks"
            for line in step["lines"] if line.strip().startswith('"$gitleaks" ')
        ]
        self.assertEqual(len(commands), 2)
        self.assertTrue(commands[0].startswith('"$gitleaks" dir '))
        self.assertTrue(commands[1].startswith('"$gitleaks" git '))
        for command in commands:
            self.assertEqual(command.count("--config tools/ci/gitleaks.toml"), 1)

    def test_both_public_scan_commands_reject_inline_markers_and_pass_a_missing_ignore_path(self):
        steps = workflow_steps(WORKFLOW.read_text(encoding="utf-8"))
        commands = [
            line.strip()
            for step in steps if step["job"] == "leaks"
            for line in step["lines"] if line.strip().startswith('"$gitleaks" ')
        ]
        self.assertEqual(len(commands), 2)
        for command in commands:
            self.assertEqual(command.split().count("--ignore-gitleaks-allow"), 1)
            self.assertEqual(command.count('--gitleaks-ignore-path "$RUNNER_TEMP/no-gitleaksignore"'), 1)

    def test_root_ignore_refusal_is_exact_and_precedes_scanning(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        steps = [step for step in workflow_steps(text) if step["job"] == "leaks"]
        self.assertFalse(any(step_value(step, "name") == "Refuse a gitleaks ignore file" for step in steps))
        scans = [step for step in steps if step_value(step, "name") == "Scan the checkout and the new commits"]
        self.assertEqual(len(scans), 1)
        scan = scans[0]
        self.assertEqual(scan["lines"][2:6], [
            "          if [ -e .gitleaksignore ] || [ -L .gitleaksignore ]; then",
            '            echo "::error file=.gitleaksignore::gitleaks always reads this file, so this repository keeps none. Remove it."',
            "            exit 1",
            "          fi",
        ])
        self.assertEqual(
            [step for step in steps if any(line.strip().startswith('"$gitleaks" ') for line in step["lines"])],
            [scan],
        )
        restored = without_ignore_refusal(text)
        with self.assertRaisesRegex(ValueError, "exactly one"):
            without_ignore_refusal(restored)
        with self.assertRaisesRegex(ValueError, "exactly one"):
            without_ignore_refusal(text + "\n".join(scan["lines"][:6]) + "\n")

    def test_root_ignore_refusal_handles_files_links_and_directories(self):
        scans = [
            step for step in workflow_steps(WORKFLOW.read_text(encoding="utf-8"))
            if step["job"] == "leaks" and step_value(step, "name") == "Scan the checkout and the new commits"
        ]
        self.assertEqual(len(scans), 1)
        run_text = "\n".join(line[10:] for line in scans[0]["lines"][2:6])
        self.assertTrue(run_text.startswith("if [ -e .gitleaksignore ]"))
        for kind, expected in (("absent", 0), ("file", 1), ("symlink", 1), ("dangling", 1), ("directory", 1)):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                root = pathlib.Path(directory)
                ignore = root / ".gitleaksignore"
                if kind == "file":
                    ignore.touch()
                elif kind == "symlink":
                    target = root / "target"
                    target.touch()
                    ignore.symlink_to(target)
                elif kind == "dangling":
                    ignore.symlink_to(root / "missing")
                elif kind == "directory":
                    ignore.mkdir()
                result = subprocess.run(["bash", "-c", run_text], cwd=root, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, expected)
                self.assertEqual(result.stderr, "")

    def test_scan_refuses_an_ignore_file_created_after_an_earlier_guard(self):
        scans = [
            step for step in workflow_steps(WORKFLOW.read_text(encoding="utf-8"))
            if step["job"] == "leaks" and step_value(step, "name") == "Scan the checkout and the new commits"
        ]
        self.assertEqual(len(scans), 1)
        run_text = "\n".join(line[10:] for line in scans[0]["lines"][2:]) + "\n"
        for present in (True, False):
            with self.subTest(ignore_present=present), tempfile.TemporaryDirectory() as directory:
                root = pathlib.Path(directory)
                checkout = root / "checkout"
                checkout.mkdir()
                runner_temp = root / "runner"
                scanner = runner_temp / "pinned" / "gitleaks" / "gitleaks"
                scanner.parent.mkdir(parents=True)
                scanner.write_text(HASH + '!/bin/bash\n: > "$SCAN_MARKER"\n', encoding="utf-8")
                scanner.chmod(0o755)
                marker = root / "scanner-ran"
                if present:
                    (checkout / ".gitleaksignore").touch()
                environment = dict(os.environ, RUNNER_TEMP=str(runner_temp), EVENT="pull_request", BASE="base", HEAD="head", SCAN_MARKER=str(marker))
                result = subprocess.run(["bash", "-c", run_text], cwd=checkout, env=environment, capture_output=True, text=True, timeout=10)
                if present:
                    self.assertFalse(marker.exists())
                    self.assertEqual(result.returncode, 1)
                else:
                    self.assertTrue(marker.exists())


class HistoricalScanReconstructionTest(unittest.TestCase):
    OPTIONS = (
        "--config tools/ci/gitleaks.toml",
        "--ignore-gitleaks-allow",
        "--gitleaks-ignore-path",
    )

    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")
        self.digest = hashlib.sha256(without_scan_config(self.text).encode()).digest()
        self.commands = [
            line for line in self.text.splitlines(keepends=True)
            if line.startswith('          "$gitleaks" ')
        ]
        self.assertEqual(len(self.commands), 2)

    def assert_not_erased(self, changed):
        try:
            result = without_scan_config(changed)
        except ValueError:
            return
        self.assertTrue(
            hashlib.sha256(result.encode()).digest() != self.digest,
            "historical reconstruction erased a guarded workflow mutation",
        )

    def test_fetch_main_option_injection_is_not_erased(self):
        line = "      - name: Fetch main for the design comparison"
        self.assertEqual(self.text.count(line), 1)
        self.assert_not_erased(self.text.replace(line, line + " " + self.OPTIONS[0], 1))

    def test_refusal_step_option_injection_is_not_erased(self):
        line = "        id: refuse"
        self.assertEqual(self.text.count(line), 1)
        self.assert_not_erased(self.text.replace(line, line + " " + self.OPTIONS[0], 1))

    def test_png_upload_condition_option_injection_is_not_erased(self):
        line = "        if: failure() && steps.refuse.outcome == 'success'"
        self.assertEqual(self.text.count(line), 1)
        self.assert_not_erased(self.text.replace(line, line + " " + self.OPTIONS[0], 1))

    def test_moved_config_in_each_scan_command_is_not_erased(self):
        for command in self.commands:
            with self.subTest(mode=command.split()[1]):
                moved = command.replace(" " + self.OPTIONS[0], "", 1).replace(
                    '"$gitleaks" ', '"$gitleaks" ' + self.OPTIONS[0] + " ", 1,
                )
                self.assert_not_erased(self.text.replace(command, moved, 1))

    def test_each_non_option_byte_in_both_commands_stays_guarded(self):
        for command in self.commands:
            masked = command
            for option in self.OPTIONS:
                masked = masked.replace(option, "\0" * len(option), 1)
            for index, character in enumerate(masked):
                if character == "\0":
                    continue
                with self.subTest(mode=command.split()[1], byte=index):
                    changed = command[:index] + ("Y" if character == "X" else "X") + command[index + 1:]
                    self.assert_not_erased(self.text.replace(command, changed, 1))

    def test_each_scan_command_requires_exactly_one_full_line(self):
        for command in self.commands:
            for count in (0, 2):
                with self.subTest(mode=command.split()[1], count=count):
                    changed = self.text.replace(command, command * count, 1)
                    with self.assertRaisesRegex(ValueError, "exactly one"):
                        without_scan_config(changed)

    def test_leftover_option_text_is_rejected_anywhere(self):
        for option in self.OPTIONS:
            with self.subTest(option=option):
                with self.assertRaisesRegex(ValueError, "unexpected scan option"):
                    without_scan_config(self.text + option + "\n")


def upload_problems(text):
    problems = []
    refusals = set()
    uploads = 0
    for step in workflow_steps(text):
        job = step["job"]
        step_id = step_value(step, "id")
        if step_id and PICTURE_ONLY_REFUSAL in (step_value(step, "run") or ""):
            refusals.add((job, step_id))
        if not (step_value(step, "uses") or "").startswith(UPLOAD_ACTION):
            continue
        uploads += 1
        guard = re.search(r"steps\.([A-Za-z0-9_-]+)\.outcome == 'success'", step_value(step, "if") or "")
        if not guard or (job, guard.group(1)) not in refusals:
            problems.append(job + ": an upload can run without a successful refusal step before it")
        paths = [part for part in (step_value(step, "path") or "").split("\n") if part]
        if not paths or any(not part.endswith(".png") for part in paths):
            problems.append(job + ": an upload path is not limited to pictures")
    if not uploads:
        problems.append("no upload step was found, so nothing was checked")
    return problems


def workflow_sample(refusal_id, condition, path):
    lines = ["jobs:", "  web-design:", "    steps:", "      - name: Refuse any failure file that is not a picture"]
    if refusal_id:
        lines.append("        id: " + refusal_id)
    lines += [
        "        if: failure()",
        "        run: |",
        "          test -z \"$(find out -type f ! -name '*.png' -print -quit)\"",
        "",
        "      - name: Keep the failure pictures",
        "        if: " + condition,
        "        uses: " + UPLOAD_ACTION + "0" * 40,
        "        with:",
        "          name: failed",
        "          path: " + path,
    ]
    return "\n".join(lines) + "\n"


class WorkflowUploadTest(unittest.TestCase):
    GOOD_IF = "failure() && steps.refuse.outcome == 'success'"
    GOOD_PATH = "apps/web/design-check/failed/**/*.png"

    def test_the_committed_workflow_uploads_only_pictures_and_only_after_the_refusal_step_passed(self):
        self.assertEqual(upload_problems(WORKFLOW.read_text(encoding="utf-8")), [])

    def test_a_guarded_upload_of_pictures_has_no_problem(self):
        self.assertEqual(upload_problems(workflow_sample("refuse", self.GOOD_IF, self.GOOD_PATH)), [])

    def test_an_upload_that_runs_on_any_failure_and_takes_the_whole_folder_is_caught(self):
        problems = upload_problems(workflow_sample(None, "failure()", "apps/web/design-check/failed"))
        self.assertEqual(len(problems), 2)

    def test_a_guard_that_names_no_refusal_step_is_caught(self):
        problems = upload_problems(workflow_sample("refuse", "failure() && steps.other.outcome == 'success'", self.GOOD_PATH))
        self.assertEqual(problems, ["web-design: an upload can run without a successful refusal step before it"])

    def test_a_path_that_is_not_limited_to_pictures_is_caught(self):
        problems = upload_problems(workflow_sample("refuse", self.GOOD_IF, "apps/web/design-check/failed/**"))
        self.assertEqual(problems, ["web-design: an upload path is not limited to pictures"])

    def test_a_second_unguarded_upload_in_another_job_is_caught(self):
        second = "  other:\n    steps:\n      - uses: " + UPLOAD_ACTION + "0" * 40 + "\n        with:\n          path: shot.png\n"
        problems = upload_problems(workflow_sample("refuse", self.GOOD_IF, self.GOOD_PATH) + second)
        self.assertEqual(problems, ["other: an upload can run without a successful refusal step before it"])


class WorkflowRefusalTest(unittest.TestCase):
    PNG = bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000001000000010804000000b51c0c02"
        "0000000b4944415478da6364f80f00010501012718e3660000000049454e44ae426082"
    )

    def setUp(self):
        refusals = [
            step for step in workflow_steps(WORKFLOW.read_text(encoding="utf-8"))
            if step["job"] == "web-design" and step_value(step, "id") == "refuse"
        ]
        self.assertEqual(len(refusals), 1)
        lines = refusals[0]["lines"]
        start = lines.index("        run: |") + 1
        run_lines = []
        for line in lines[start:]:
            if line.strip() and not line.startswith("          "):
                break
            run_lines.append(line[10:])
        self.script = "\n".join(run_lines).rstrip("\n") + "\n"
        self.assertTrue(self.script.strip())
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = pathlib.Path(directory.name)
        self.failed = self.root / "apps/web/design-check/failed"
        self.failed.parent.mkdir(parents=True)

    def run_refusal(self):
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", self.script],
            cwd=self.root, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.stdout, "")
        return result.returncode

    def test_a_symbolic_link_to_an_outside_file_fails(self):
        outside = self.root / "outside.png"
        outside.write_bytes(self.PNG)
        self.failed.mkdir()
        (self.failed / "leak.png").symlink_to(outside)
        self.assertNotEqual(self.run_refusal(), 0)

    def test_a_symbolic_link_to_a_directory_fails(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "picture.png").write_bytes(self.PNG)
        self.failed.mkdir()
        (self.failed / "linked-directory").symlink_to(outside, target_is_directory=True)
        self.assertNotEqual(self.run_refusal(), 0)

    def test_a_symbolic_link_as_the_failure_folder_fails(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "picture.png").write_bytes(self.PNG)
        self.failed.symlink_to(outside, target_is_directory=True)
        self.assertNotEqual(self.run_refusal(), 0)

    def test_a_dangling_symbolic_link_fails(self):
        self.failed.mkdir()
        (self.failed / "broken.png").symlink_to(self.root / "missing")
        self.assertNotEqual(self.run_refusal(), 0)

    def test_a_png_name_without_the_png_signature_fails(self):
        self.failed.mkdir()
        (self.failed / ".png").write_bytes(b"not a picture\n")
        self.assertNotEqual(self.run_refusal(), 0)

    def test_a_non_png_file_fails(self):
        self.failed.mkdir()
        (self.failed / "picture.txt").write_bytes(self.PNG)
        self.assertNotEqual(self.run_refusal(), 0)

    def test_a_special_file_fails(self):
        self.failed.mkdir()
        os.mkfifo(self.failed / "pipe.png")
        self.assertNotEqual(self.run_refusal(), 0)

    def test_a_regular_file_as_the_failure_folder_fails(self):
        self.failed.write_bytes(self.PNG)
        self.assertNotEqual(self.run_refusal(), 0)

    def test_real_png_files_in_nested_folders_pass(self):
        nested = self.failed / "nested folder" / "more.png"
        nested.mkdir(parents=True)
        (self.failed / "picture.png").write_bytes(self.PNG)
        (nested / "picture\nwith spaces.png").write_bytes(self.PNG)
        self.assertEqual(self.run_refusal(), 0)

    def test_an_empty_failure_folder_passes(self):
        self.failed.mkdir()
        self.assertEqual(self.run_refusal(), 0)

    def test_a_missing_failure_folder_passes(self):
        self.assertEqual(self.run_refusal(), 0)


class WorkflowMainFetchTest(unittest.TestCase):
    def test_main_fetch_is_shallow_tagless_and_only_after_web_design_checkout(self):
        steps = workflow_steps(WORKFLOW.read_text(encoding="utf-8"))
        fetches = [step for step in steps if re.search(r"\bgit\b.*\bfetch\b", step_value(step, "run") or "")]
        self.assertEqual(len(fetches), 1)
        fetch = fetches[0]
        self.assertEqual(fetch["job"], "web-design")
        command = step_value(fetch, "run").split()
        self.assertEqual(command[:3], ["git", "-c", "credential.helper="])
        self.assertCountEqual(command[3:], ["fetch", "--no-tags", "--depth=1", "origin", "main:refs/remotes/origin/main"])
        checkout = steps[steps.index(fetch) - 1]
        self.assertEqual(checkout["job"], "web-design")
        self.assertTrue((step_value(checkout, "uses") or "").startswith("actions/checkout@"))
        self.assertEqual(step_value(checkout, "persist-credentials"), "false")


class WorkflowContextsTest(unittest.TestCase):
    def check(self, text):
        with TempRepo() as repo:
            repo.add(".github/workflows/sample.yml", text)
            return subprocess.run(
                [sys.executable, "-B", str(HERE / "workflow-contexts"), str(repo.root)],
                capture_output=True, text=True, timeout=10,
            )

    def workflow(self, job="", step="        run: echo ok\n"):
        return "on: push\njobs:\n  check:\n    runs-on: ubuntu-latest\n" + job + "    steps:\n      - name: Check\n" + step

    def test_runner_in_a_job_env_fails(self):
        result = self.check(self.workflow("    env:\n      BROWSER: ${{ runner.temp }}\n"))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, ".github/workflows/sample.yml:6: context runner not allowed in jobs.*.env\n")

    def test_runner_in_a_step_env_passes(self):
        result = self.check(self.workflow(step="        env:\n          BROWSER: ${{ runner.temp }}\n        run: echo ok\n"))
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_env_in_a_job_if_fails(self):
        result = self.check(self.workflow("    if: env.ENABLED == 'yes'\n"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("context env not allowed in jobs.*.if", result.stdout)

    def test_secrets_in_a_step_if_fails(self):
        result = self.check(self.workflow(step="        if: ${{ secrets.TEST_ONLY != '' }}\n        run: echo ok\n"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("context secrets not allowed in jobs.*.steps.*.if", result.stdout)
        self.assertNotIn("TEST_ONLY", result.stdout)

    def test_hashfiles_in_a_job_env_fails(self):
        result = self.check(self.workflow("    env:\n      DIGEST: ${{ hashFiles('*.txt') }}\n"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("function hashFiles not allowed in jobs.*.env", result.stdout)

    def test_status_functions_outside_if_fail(self):
        for function in ("always", "success", "failure", "cancelled"):
            with self.subTest(function=function):
                result = self.check(self.workflow(step="        env:\n          FLAG: ${{ " + function + "() }}\n        run: echo ok\n"))
                self.assertEqual(result.returncode, 1)
                self.assertIn("function " + function + " not allowed in jobs.*.steps.*.env", result.stdout)

    def test_status_functions_in_if_and_hashfiles_in_a_step_pass(self):
        result = self.check(self.workflow(
            "    if: always() && !cancelled()\n",
            "        if: success() || failure()\n        env:\n          DIGEST: ${{ hashFiles('*.txt') }}\n        run: echo ok\n",
        ))
        self.assertEqual((result.returncode, result.stdout), (0, ""))

    def test_unknown_job_key_fails(self):
        result = self.check(self.workflow("    typo: true\n"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("unknown job key typo", result.stdout)

    def test_unknown_workflow_and_step_keys_fail(self):
        result = self.check("typo: true\n" + self.workflow(step="        typo: true\n        run: echo ok\n"))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(len(result.stdout.splitlines()), 2)
        self.assertIn("unknown workflow key typo", result.stdout)
        self.assertIn("unknown step key typo", result.stdout)

    def test_flow_style_mappings_are_refused(self):
        for job in (
            "    env: {BROWSER: '${{ runner.temp }}'}\n",
            "    env: {BROWSER: safe}\n",
            "    env: &settings {BROWSER: safe}\n",
            "    runs-on: [{group: test}]\n",
        ):
            with self.subTest(job=job):
                result = self.check(self.workflow(job))
                self.assertEqual(result.returncode, 1)
                self.assertIn("unsupported flow-style mapping", result.stdout)

    def test_empty_mappings_flow_lists_and_shell_braces_pass(self):
        result = self.check("permissions: {}\n" + self.workflow(
            "    needs: [build, test]\n",
            "        run: echo ${HOME} '{}'\n",
        ))
        self.assertEqual((result.returncode, result.stdout), (0, ""))

    def test_quoted_and_block_if_expressions_are_checked(self):
        for condition in ("'env.ENABLED'", '"env.ENABLED"', ">\n      env.ENABLED"):
            with self.subTest(condition=condition):
                result = self.check(self.workflow("    if: " + condition + "\n"))
                self.assertEqual(result.returncode, 1)
                self.assertIn("context env not allowed in jobs.*.if", result.stdout)

    def test_all_expressions_and_bare_contexts_are_checked(self):
        result = self.check(self.workflow("    env:\n      A: ${{ runner.temp }} ${{ env.OTHER }}\n      B: ${{ runner['temp'] }}\n      C: ${{ toJSON(runner) }}\n"))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(len(result.stdout.splitlines()), 4)
        self.assertEqual(result.stdout.count("context runner"), 3)
        self.assertEqual(result.stdout.count("context env"), 1)

    def test_quoted_expression_words_and_property_names_are_not_contexts(self):
        result = self.check(self.workflow(
            "    env:\n      A: ${{ format('runner }} env '' failure() hashFiles()', github.runner) }}\n",
            "        run: |\n          echo 'env: ${{ runner.temp }}'\n          echo '${{ github.env }}'\n",
        ))
        self.assertEqual((result.returncode, result.stdout), (0, ""))
        quoted = self.check(self.workflow("    env:\n      A: '${{ format(''runner }} env failure()'', github.ref) }}'\n"))
        self.assertEqual((quoted.returncode, quoted.stdout), (0, ""))

    def test_multiline_expressions_are_checked(self):
        result = self.check(self.workflow("    env:\n      A: >-\n        ${{\n          runner.temp\n        }}\n"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("context runner not allowed in jobs.*.env", result.stdout)

    def test_context_table_workflow_and_job_boundaries(self):
        cases = (
            ("run-name: ${{ inputs.label }}\n", "", 0),
            ("run-name: ${{ runner.name }}\n", "", 1),
            ("concurrency:\n  group: ${{ vars.group }}\n", "", 0),
            ("concurrency:\n  group: ${{ needs.build.result }}\n", "", 1),
            ("env:\n  A: ${{ secrets.TEST_ONLY }}\n", "", 0),
            ("env:\n  A: ${{ env.OTHER }}\n", "", 1),
            ("", "    name: ${{ matrix.name }}\n", 0),
            ("", "    runs-on: ${{ runner.os }}\n", 1),
            ("", "    strategy:\n      matrix:\n        value: ${{ needs.build.outputs.value }}\n", 0),
            ("", "    strategy:\n      matrix:\n        value: ${{ matrix.value }}\n", 1),
            ("", "    timeout-minutes: ${{ vars.timeout }}\n", 0),
            ("", "    concurrency:\n      group: ${{ env.GROUP }}\n", 1),
            ("", "    continue-on-error: ${{ matrix.experimental }}\n", 0),
            ("", "    defaults:\n      run:\n        working-directory: ${{ env.WORK }}\n", 0),
            ("", "    defaults:\n      run:\n        shell: ${{ runner.os }}\n", 1),
            ("", "    environment:\n      url: ${{ steps.deploy.outputs.url }}\n", 0),
            ("", "    environment:\n      name: ${{ steps.deploy.outputs.name }}\n", 1),
            ("", "    outputs:\n      A: ${{ steps.build.outputs.value }}\n", 0),
            ("", "    container:\n      env:\n        A: ${{ runner.os }}\n", 0),
            ("", "    container:\n      credentials:\n        password: ${{ secrets.TEST_ONLY }}\n", 0),
            ("", "    container:\n      image: ${{ env.IMAGE }}\n", 1),
            ("", "    services:\n      db:\n        env:\n          A: ${{ runner.os }}\n", 0),
            ("", "    services:\n      db:\n        credentials:\n          password: ${{ runner.os }}\n", 1),
            ("", "    with:\n      A: ${{ inputs.label }}\n", 0),
            ("", "    with:\n      A: ${{ secrets.TEST_ONLY }}\n", 1),
        )
        for prefix, job, code in cases:
            with self.subTest(prefix=prefix, job=job):
                result = self.check(prefix + self.workflow(job))
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)

    def test_context_table_step_boundaries(self):
        for key in ("env", "with", "run", "name", "working-directory", "timeout-minutes", "continue-on-error"):
            value = "\n          A: ${{ runner.os }}" if key in {"env", "with"} else " ${{ runner.os }}"
            with self.subTest(key=key):
                result = self.check(self.workflow(step="        " + key + ":" + value + "\n"))
                self.assertEqual((result.returncode, result.stdout), (0, ""))

    def test_the_original_ci_has_exactly_the_three_reported_findings(self):
        original = without_ignore_refusal(without_scan_config(without_server_lane(without_app_lanes(without_path_map(without_extension_macos(without_wake_archive_check(without_release_build(without_repo_static(WORKFLOW.read_text(encoding="utf-8"))))))))))
        original = original.replace(
            "      - name: Fetch main for the design comparison\n"
            "        run: git -c credential.helper= fetch --no-tags --depth=1 origin main:refs/remotes/origin/main\n\n",
            "",
        )
        original = ci_with_selftest_env(original)
        point = (
            '      - name: Point QD_CHROME at the pinned browser\n'
            '        run: echo "QD_CHROME=$RUNNER_TEMP/pinned/chrome-headless-shell-linux64/chrome-headless-shell" >> "$GITHUB_ENV"\n\n'
        )
        original = original.replace(point, "")
        browser = "      QD_CHROME: ${{ runner.temp }}/pinned/chrome-headless-shell-linux64/chrome-headless-shell\n"
        for job in ("web-browser", "web-design", "web-design-selftest"):
            start = original.index("  " + job + ":\n")
            env = original.index("    env:\n", start) + len("    env:\n")
            if not original.startswith(browser, env):
                original = original[:env] + browser + original[env:]
        self.assertEqual(hashlib.sha256(original.encode()).hexdigest(), "e87d3d473b475f7f36541b87d086b7b9e6dd3ad8a9f1b24b00cae2b09530012b")
        result = self.check(original)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.splitlines(), [
            ".github/workflows/sample.yml:" + str(line) + ": context runner not allowed in jobs.*.env"
            for line in (258, 301, 362)
        ])

    def test_the_real_workflows_pass_the_cli(self):
        result = subprocess.run(
            [sys.executable, "-B", str(HERE / "workflow-contexts"), str(HERE.parent.parent)],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_release_workflow_passes(self):
        result = self.check(WORKFLOW.with_name("release.yml").read_text(encoding="utf-8"))
        self.assertEqual((result.returncode, result.stdout), (0, ""))


def ci_with_selftest_env(source):
    start = source.index("  web-design-selftest:\n")
    steps = source.index("    steps:\n", start)
    if "    env:\n" not in source[start:steps]:
        source = source[:steps] + "    env:\n" + source[steps:]
    return source


def without_ignore_refusal(text):
    header = "      - name: Scan the checkout and the new commits\n        run: |\n"
    guarded = (
        header
        + "          if [ -e .gitleaksignore ] || [ -L .gitleaksignore ]; then\n"
        '            echo "::error file=.gitleaksignore::gitleaks always reads this file, so this repository keeps none. Remove it."\n'
        "            exit 1\n"
        "          fi\n"
    )
    count = text.count(guarded)
    if count != 1:
        raise ValueError(f"expected exactly one root ignore refusal step; found {count}")
    return text.replace(guarded, header, 1)


def without_scan_config(text):
    lines = text.splitlines(keepends=True)
    for mode, current, prior in (
        (
            "dir",
            '          "$gitleaks" dir --redact --no-banner --config tools/ci/gitleaks.toml --ignore-gitleaks-allow --gitleaks-ignore-path "$RUNNER_TEMP/no-gitleaksignore" --report-format json --report-path "$RUNNER_TEMP/leaks-dir.json" --exit-code 0 .\n',
            '          "$gitleaks" dir --redact --no-banner --report-format json --report-path "$RUNNER_TEMP/leaks-dir.json" --exit-code 0 .\n',
        ),
        (
            "git",
            '          "$gitleaks" git --redact --no-banner --config tools/ci/gitleaks.toml --ignore-gitleaks-allow --gitleaks-ignore-path "$RUNNER_TEMP/no-gitleaksignore" --report-format json --report-path "$RUNNER_TEMP/leaks-git.json" --exit-code 0 --log-opts="$range" .\n',
            '          "$gitleaks" git --redact --no-banner --report-format json --report-path "$RUNNER_TEMP/leaks-git.json" --exit-code 0 --log-opts="$range" .\n',
        ),
    ):
        count = lines.count(current)
        if count != 1:
            raise ValueError(f"expected exactly one {mode} scan command line; found {count}")
        lines[lines.index(current)] = prior
    result = "".join(lines)
    for option in ("--config tools/ci/gitleaks.toml", "--ignore-gitleaks-allow", "--gitleaks-ignore-path"):
        if option in result:
            raise ValueError("unexpected scan option outside the two scan commands: " + option)
    return result


def without_server_lane(text):
    start = text.find("  server:\n")
    if start < 0:
        return text
    text = text[:start] + text[text.index("  extension:\n", start):]
    for old, new in (
        ("      - python\n      - server\n      - extension\n", "      - python\n      - extension\n"),
        ("      SERVER_RESULT: ${{ needs.server.result }}\n", ""),
        ('"$PYTHON_RESULT" "$SERVER_RESULT" "$EXTENSION_RESULT"', '"$PYTHON_RESULT" "$EXTENSION_RESULT"'),
    ):
        text = text.replace(old, new)
    return text


APP_LANE_PIECES = (
    "      app: ${{ steps.app.outputs.app }}\n",
    "\n"
    "      - name: Look for the new app\n"
    "        id: app\n"
    "        run: |\n"
    "          if [ -f apps/quarterdeck/package.json ]; then\n"
    '            echo "app=true" >> "$GITHUB_OUTPUT"\n'
    "          else\n"
    '            echo "app=false" >> "$GITHUB_OUTPUT"\n'
    "          fi\n",
    "      - app-static\n      - app-build\n      - app-browser\n",
    "      APP: ${{ needs.changes.outputs.app }}\n",
    "      APP_STATIC_RESULT: ${{ needs.app-static.result }}\n",
    "      APP_BUILD_RESULT: ${{ needs.app-build.result }}\n",
    "      APP_BROWSER_RESULT: ${{ needs.app-browser.result }}\n",
    '          if [ "$APP" = "true" ]; then\n'
    "            expected=success\n"
    "          else\n"
    "            expected=skipped\n"
    "          fi\n"
    '          for result in "$APP_STATIC_RESULT" "$APP_BUILD_RESULT" "$APP_BROWSER_RESULT"; do\n'
    '            test "$result" = "$expected" || exit 1\n'
    "          done\n",
)


def without_app_lanes(text):
    start = text.find("  app-static:\n")
    if start < 0:
        return text
    text = text[:start] + text[text.index("  pr-title:\n", start):]
    for piece in APP_LANE_PIECES:
        if text.count(piece) != 1:
            raise ValueError("unexpected new app lanes: not found exactly once: " + piece.strip().splitlines()[0])
        text = text.replace(piece, "")
    return text


class AppLanesReconstructionTest(unittest.TestCase):
    def test_a_changed_piece_is_refused_and_never_silently_kept(self):
        text = without_path_map(WORKFLOW.read_text(encoding="utf-8"))
        for piece in APP_LANE_PIECES:
            with self.subTest(piece=piece.strip().splitlines()[0]):
                self.assertEqual(text.count(piece), 1)
                changed = text.replace(piece, piece[:-1] + " \n", 1)
                with self.assertRaisesRegex(ValueError, "unexpected new app lanes"):
                    without_app_lanes(changed)


EXTENSION_MACOS_PIECES = (
    "      - extension-macos\n",
    "      EXTENSION_MACOS_RESULT: ${{ needs.extension-macos.result }}\n",
    ' "$EXTENSION_MACOS_RESULT"',
)


def without_extension_macos(text):
    start = text.find("  extension-macos:\n")
    if start < 0:
        return text
    text = text[:start] + text[text.index("  no-comments:\n", start):]
    for piece in EXTENSION_MACOS_PIECES:
        if text.count(piece) != 1:
            raise ValueError("unexpected macOS lane: not found exactly once: " + piece.strip())
        text = text.replace(piece, "")
    return text


REPO_STATIC_PIECES = (
    "      - repo-static\n",
    "      REPO_STATIC_RESULT: ${{ needs.repo-static.result }}\n",
    ' "$REPO_STATIC_RESULT"',
)


def without_repo_static(text):
    start = text.find("  repo-static:\n")
    if start < 0:
        return text
    text = text[:start] + text[text.index("  web-static:\n", start):]
    for piece in REPO_STATIC_PIECES:
        if text.count(piece) != 1:
            raise ValueError("unexpected repository static lane: not found exactly once: " + piece.strip())
        text = text.replace(piece, "")
    return text


WAKE_ARCHIVE_CHECK_STEP = (
    "\n      - name: Test the extension from its unpacked archive\n"
    "        run: python3 tools/ci/wake_archive_check.py check HEAD\n"
)


def without_wake_archive_check(text):
    if text.count(WAKE_ARCHIVE_CHECK_STEP) > 1:
        raise ValueError("unexpected wake archive check: found more than once")
    return text.replace(WAKE_ARCHIVE_CHECK_STEP, "")


class WakeArchiveCheckReconstructionTest(unittest.TestCase):
    def test_a_doubled_step_is_refused_and_never_silently_kept(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertEqual(text.count(WAKE_ARCHIVE_CHECK_STEP), 1)
        doubled = text.replace(WAKE_ARCHIVE_CHECK_STEP, WAKE_ARCHIVE_CHECK_STEP + WAKE_ARCHIVE_CHECK_STEP, 1)
        with self.assertRaisesRegex(ValueError, "unexpected wake archive check: found more than once"):
            without_wake_archive_check(doubled)

    def test_taking_the_step_out_leaves_no_trace_of_it(self):
        original = without_wake_archive_check(WORKFLOW.read_text(encoding="utf-8"))
        self.assertNotIn("wake_archive_check.py", original)
        self.assertEqual(without_wake_archive_check(original), original)


HOME_PAIR_STEPS = (
    "\n      - name: Build the app for the two real homes\n"
    "        working-directory: apps/quarterdeck\n"
    "        run: npm run build\n"
    "\n      - name: Built app against a real local home and a real hosted home\n"
    "        env:\n"
    "          QD_APP_DIST: apps/quarterdeck/dist\n"
    "          LD_LIBRARY_PATH: ${{ runner.temp }}/pinned/openssl/lib\n"
    "        run: python3 -B -m unittest -v apps/server/qd-web/tests/test_home_pair.py\n"
)
HOME_PAIR_FETCH = (
    "      - name: Fetch the pinned Node, browser and OpenSSL\n"
    "        run: python3 tools/ci/fetch-pinned node chrome-headless-shell openssl\n",
    "      - name: Fetch the pinned Node and browser\n"
    "        run: python3 tools/ci/fetch-pinned node chrome-headless-shell\n",
)


def without_home_pair(text):
    if text.count(HOME_PAIR_STEPS) > 1 or text.count(HOME_PAIR_FETCH[0]) > 1:
        raise ValueError("unexpected home pair steps: found more than once")
    return text.replace(HOME_PAIR_STEPS, "").replace(*HOME_PAIR_FETCH)


class HomePairReconstructionTest(unittest.TestCase):
    def test_doubled_steps_are_refused_and_never_silently_kept(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        for piece in (HOME_PAIR_STEPS, HOME_PAIR_FETCH[0]):
            with self.subTest(piece=piece.strip().splitlines()[0]):
                self.assertEqual(text.count(piece), 1)
                doubled = text.replace(piece, piece + piece, 1)
                with self.assertRaisesRegex(ValueError, "unexpected home pair steps: found more than once"):
                    without_home_pair(doubled)

    def test_taking_the_steps_out_leaves_no_trace_of_them(self):
        original = without_home_pair(WORKFLOW.read_text(encoding="utf-8"))
        self.assertNotIn("test_home_pair.py", original)
        self.assertNotIn("openssl", original[original.index("  app-browser:\n"):original.index("  pr-title:\n")].lower())
        self.assertEqual(without_home_pair(original), original)

    def test_the_pair_runs_in_the_lane_that_has_the_pinned_browser_and_cannot_skip_there(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        lane = text[text.index("  app-browser:\n"):text.index("  pr-title:\n")]
        self.assertIn(HOME_PAIR_STEPS, lane)
        self.assertLess(lane.index("QD_CHROME="), lane.index(HOME_PAIR_STEPS))
        self.assertLess(lane.index('test -x "$QD_CHROME"'), lane.index(HOME_PAIR_STEPS))

    def test_only_the_pair_loads_the_pinned_openssl_that_the_lane_fetched(self):
        pins = json.loads((HERE / "pins.json").read_text(encoding="utf-8"))
        folder = pathlib.PurePosixPath(pins["openssl"]["binary"]).parent.as_posix()
        text = WORKFLOW.read_text(encoding="utf-8")
        lane = text[text.index("  app-browser:\n"):text.index("  pr-title:\n")]
        self.assertLess(lane.index(HOME_PAIR_FETCH[0]), lane.index(HOME_PAIR_STEPS))
        self.assertEqual(lane.count("LD_LIBRARY_PATH"), 1)
        self.assertIn("          LD_LIBRARY_PATH: ${{ runner.temp }}/pinned/" + folder + "\n", HOME_PAIR_STEPS)


RELEASE_BUILD_PIECES = (
    "      release-version: ${{ steps.version.outputs.version }}\n",
    "\n      - name: Read the release version\n"
    "        id: version\n"
    "        run: |\n"
    "          set -eu\n"
    "          version=$(jq -er '.version | strings' omp-quarterdeck/package.json)\n"
    '          [[ $version =~ ^[0-9]{1,9}\\.[0-9]{1,9}\\.[0-9]{1,9}$ ]]\n'
    '          test "$(jq -c .version omp-quarterdeck/package.json)" = "\\"$version\\""\n'
    "          printf 'version=%s\\n' \"$version\" >> \"$GITHUB_OUTPUT\"\n",
    "  release-build:\n"
    "    name: Release build\n"
    "    needs: changes\n"
    "    permissions:\n"
    "      contents: read\n"
    "    uses: ./.github/workflows/release-build.yml\n"
    "    with:\n"
    "      version: ${{ needs.changes.outputs.release-version }}\n"
    "      commit: ${{ github.sha }}\n"
    "      check-only: true\n\n",
    "      - release-build\n",
    "      RELEASE_BUILD_RESULT: ${{ needs.release-build.result }}\n",
    ' "$RELEASE_BUILD_RESULT"',
)


def without_release_build(text):
    if "  release-build:\n" not in text:
        return text
    for piece in RELEASE_BUILD_PIECES:
        if text.count(piece) != 1:
            raise ValueError("unexpected release build lane: not found exactly once: " + piece.strip())
        text = text.replace(piece, "")
    return text


class ReleaseBuildReconstructionTest(unittest.TestCase):
    def test_a_doubled_or_changed_piece_is_refused_and_never_silently_kept(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        for piece in RELEASE_BUILD_PIECES:
            with self.subTest(piece=piece.strip()):
                self.assertEqual(text.count(piece), 1)
                doubled = text.replace(piece, piece + piece, 1)
                with self.assertRaisesRegex(ValueError, "unexpected release build lane"):
                    without_release_build(doubled)
                if piece != RELEASE_BUILD_PIECES[2]:
                    with self.assertRaisesRegex(ValueError, "unexpected release build lane"):
                        without_release_build(text.replace(piece, "", 1))
        changed = text.replace("      check-only: true\n", "      check-only: false\n", 1)
        with self.assertRaisesRegex(ValueError, "unexpected release build lane"):
            without_release_build(changed)

    def test_taking_the_lane_out_leaves_no_trace_of_it(self):
        original = without_release_build(WORKFLOW.read_text(encoding="utf-8"))
        self.assertNotIn("release-build", original)
        self.assertNotIn("release-version", original)
        self.assertNotIn("RELEASE_BUILD", original)
        self.assertEqual(without_release_build(original), original)


class ExtensionMacosReconstructionTest(unittest.TestCase):
    def test_a_changed_or_missing_piece_is_refused_and_never_silently_kept(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        for piece in EXTENSION_MACOS_PIECES:
            with self.subTest(piece=piece.strip()):
                self.assertEqual(text.count(piece), 1)
                for changed in (text.replace(piece, piece + piece, 1), text.replace(piece, "", 1)):
                    with self.assertRaisesRegex(ValueError, "unexpected macOS lane"):
                        without_extension_macos(changed)

    def test_taking_the_lane_out_leaves_no_trace_of_it(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        sum_jobs = [
            step["job"] for step in workflow_steps(text)
            if step_value(step, "name") == "Check the install guide's sum commands"
        ]
        self.assertEqual(sum_jobs, ["extension-macos"])
        original = without_extension_macos(text)
        self.assertNotIn("macos", original.lower())
        self.assertNotIn("test_install_sums.py", original)
        self.assertEqual(without_extension_macos(original), original)


class RepoStaticReconstructionTest(unittest.TestCase):
    def test_a_changed_or_missing_piece_is_refused_and_never_silently_kept(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        for piece in REPO_STATIC_PIECES:
            with self.subTest(piece=piece.strip()):
                self.assertEqual(text.count(piece), 1)
                for changed in (text.replace(piece, piece + piece, 1), text.replace(piece, "", 1)):
                    with self.assertRaisesRegex(ValueError, "unexpected repository static lane"):
                        without_repo_static(changed)

    def test_taking_the_lane_out_leaves_no_trace_of_it(self):
        original = without_repo_static(WORKFLOW.read_text(encoding="utf-8"))
        for trace in ("repo-static", "REPO_STATIC", "check_static.py", "packages/qd-cli", "uvx", "fetch-pinned uv", "QD_REQUIRE_STATIC_TOOLS", "QD_REQUIRE_HYPOTHESIS"):
            self.assertNotIn(trace, original)
        self.assertEqual(without_repo_static(original), original)


PATH_MAP_WEB_JOBS = ("web-static", "web-build", "web-browser", "web-design", "web-design-selftest")
PATH_MAP_APP_JOBS = ("app-static", "app-build", "app-browser")
PATH_MAP_JOBS = PATH_MAP_WEB_JOBS + PATH_MAP_APP_JOBS
PATH_MAP_TRACES = ("ci-changes", "steps.gates", "_GATE")
PATH_MAP_PIECES = (
    (
        "".join("      " + job + ": ${{ steps.gates.outputs." + job + " }}\n" for job in PATH_MAP_JOBS),
        "      web: ${{ steps.web.outputs.web }}\n"
        "      app: ${{ steps.app.outputs.app }}\n",
    ),
    (
        "          fetch-depth: 2\n"
        "          persist-credentials: false\n"
        "\n"
        "      - name: Choose the jobs this change needs\n"
        "        id: gates\n"
        "        env:\n"
        "          EVENT: ${{ github.event_name }}\n"
        "          CI_CHANGES_MODE: enforce\n"
        "        run: python3 tools/ci/ci-changes\n",
        "          persist-credentials: false\n"
        "\n"
        "      - name: Look for the web app\n"
        "        id: web\n"
        "        run: |\n"
        "          if [ -f apps/web/package.json ]; then\n"
        '            echo "web=true" >> "$GITHUB_OUTPUT"\n'
        "          else\n"
        '            echo "web=false" >> "$GITHUB_OUTPUT"\n'
        "          fi\n"
        "\n"
        "      - name: Look for the new app\n"
        "        id: app\n"
        "        run: |\n"
        "          if [ -f apps/quarterdeck/package.json ]; then\n"
        '            echo "app=true" >> "$GITHUB_OUTPUT"\n'
        "          else\n"
        '            echo "app=false" >> "$GITHUB_OUTPUT"\n'
        "          fi\n",
    ),
    *(
        (
            "    if: needs.changes.outputs." + job + " == 'true'\n",
            "    if: needs.changes.outputs." + lane + " == 'true'\n",
        )
        for lane, jobs in (("web", PATH_MAP_WEB_JOBS), ("app", PATH_MAP_APP_JOBS))
        for job in jobs
    ),
    (
        "".join(
            "      " + job.upper().replace("-", "_") + "_GATE: ${{ needs.changes.outputs." + job + " }}\n"
            for job in PATH_MAP_JOBS
        ),
        "      WEB: ${{ needs.changes.outputs.web }}\n"
        "      APP: ${{ needs.changes.outputs.app }}\n",
    ),
    (
        "          pair() {\n"
        '            case "$2" in\n'
        '              true) test "$3" = success && return 0 ;;\n'
        '              false) test "$3" = skipped && return 0 ;;\n'
        "            esac\n"
        "            echo \"qd-check: $1 has the gate '$2' and the result '$3'\"\n"
        "            return 1\n"
        "          }\n"
        + "".join(
            "          pair " + job + ' "$' + job.upper().replace("-", "_") + '_GATE" "$' + job.upper().replace("-", "_") + '_RESULT" || exit 1\n'
            for job in PATH_MAP_JOBS
        ),
        '          if [ "$WEB" = "true" ]; then\n'
        "            expected=success\n"
        "          else\n"
        "            expected=skipped\n"
        "          fi\n"
        '          for result in "$WEB_STATIC_RESULT" "$WEB_BUILD_RESULT" "$WEB_BROWSER_RESULT" "$WEB_DESIGN_RESULT" "$WEB_DESIGN_SELFTEST_RESULT"; do\n'
        '            test "$result" = "$expected" || exit 1\n'
        "          done\n"
        '          if [ "$APP" = "true" ]; then\n'
        "            expected=success\n"
        "          else\n"
        "            expected=skipped\n"
        "          fi\n"
        '          for result in "$APP_STATIC_RESULT" "$APP_BUILD_RESULT" "$APP_BROWSER_RESULT"; do\n'
        '            test "$result" = "$expected" || exit 1\n'
        "          done\n",
    ),
)


def without_path_map(text):
    if not any(trace in text for trace in PATH_MAP_TRACES):
        return text
    for new, old in PATH_MAP_PIECES:
        if text.count(new) != 1:
            raise ValueError("unexpected path map: not found exactly once: " + new.strip().splitlines()[0])
        text = text.replace(new, old)
    for trace in PATH_MAP_TRACES:
        if trace in text:
            raise ValueError("unexpected path map: still there after it was taken out: " + trace)
    return text


class PathMapReconstructionTest(unittest.TestCase):
    def test_a_changed_piece_is_refused_and_never_silently_kept(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        for new, _ in PATH_MAP_PIECES:
            label = new.strip().splitlines()[0]
            self.assertEqual(text.count(new), 1, label)
            changed = text.replace(new, new[:-1] + " \n", 1)
            with self.assertRaisesRegex(ValueError, "unexpected path map", msg=label):
                without_path_map(changed)


class WorkflowNullValuesTest(unittest.TestCase):
    check = WorkflowContextsTest.check
    workflow = WorkflowContextsTest.workflow

    def test_an_empty_job_env_fails(self):
        result = self.check(self.workflow("    env:\n"))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, ".github/workflows/sample.yml:5: null value not allowed in jobs.*.env\n")

    def test_an_empty_step_with_fails(self):
        result = self.check(self.workflow(step="        with:\n        run: echo ok\n"))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, ".github/workflows/sample.yml:7: null value not allowed in jobs.*.steps.*.with\n")

    def test_an_event_without_a_value_passes(self):
        result = self.check(self.workflow().replace("on: push\n", "on:\n  pull_request:\n"))
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_the_r1_workflow_has_exactly_one_null_finding(self):
        original = ci_with_selftest_env(without_ignore_refusal(without_scan_config(without_server_lane(without_app_lanes(without_path_map(without_extension_macos(without_wake_archive_check(without_release_build(without_repo_static(WORKFLOW.read_text(encoding="utf-8")))))))))))
        original = original.replace(
            "      - name: Fetch main for the design comparison\n"
            "        run: git -c credential.helper= fetch --no-tags --depth=1 origin main:refs/remotes/origin/main\n\n",
            "",
        )
        point = (
            '      - name: Point QD_CHROME at the pinned browser\n'
            '        run: echo "QD_CHROME=$RUNNER_TEMP/pinned/chrome-headless-shell-linux64/chrome-headless-shell" >> "$GITHUB_ENV"\n\n'
        )
        fetch = "      - name: Fetch the pinned Node and browser\n        run: python3 tools/ci/fetch-pinned node chrome-headless-shell\n\n"
        browser = "      QD_CHROME: ${{ runner.temp }}/pinned/chrome-headless-shell-linux64/chrome-headless-shell\n"
        original = original.replace(point, "")
        for job in ("web-browser", "web-design", "web-design-selftest"):
            start = original.index("  " + job + ":\n")
            env = original.index("    env:\n", start) + len("    env:\n")
            if not original.startswith(browser, env):
                original = original[:env] + browser + original[env:]
        self.assertEqual(hashlib.sha256(original.encode()).hexdigest(), "e87d3d473b475f7f36541b87d086b7b9e6dd3ad8a9f1b24b00cae2b09530012b")
        r1 = original.replace(browser, "").replace(fetch, fetch + point)
        self.assertEqual(hashlib.sha256(r1.encode()).hexdigest(), "b958268cffb696c6efbaa8413414bfca1593f54a0053874b2a47ba38e3bcf6b5")
        result = self.check(r1)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, ".github/workflows/sample.yml:365: null value not allowed in jobs.*.env\n")

    def test_null_values_are_rejected_at_each_required_container_key(self):
        workflow_keys = ("env", "defaults", "jobs", "permissions")
        job_keys = ("env", "defaults", "outputs", "strategy", "services", "container", "permissions", "steps", "with", "secrets", "needs")
        for key in workflow_keys:
            with self.subTest(level="workflow", key=key):
                result = self.check("on: push\n" + key + ":\n")
                self.assertEqual(result.returncode, 1)
                self.assertIn("null value not allowed in " + key, result.stdout)
        for key in job_keys:
            with self.subTest(level="job", key=key):
                result = self.check("on: push\njobs:\n  check:\n    runs-on: ubuntu-latest\n    " + key + ":\n")
                self.assertEqual(result.returncode, 1)
                self.assertIn("null value not allowed in jobs.*." + key, result.stdout)
        for key in ("env", "with"):
            with self.subTest(level="step", key=key):
                result = self.check(self.workflow(step="        " + key + ":\n        run: echo ok\n"))
                self.assertEqual(result.returncode, 1)
                self.assertIn("null value not allowed in jobs.*.steps.*." + key, result.stdout)

    def test_explicit_null_values_fail_and_present_values_pass(self):
        for value in ("null", "Null", "NULL", "~"):
            with self.subTest(value=value):
                result = self.check(self.workflow("    env: " + value + "\n"))
                self.assertEqual(result.returncode, 1)
                self.assertIn("null value not allowed in jobs.*.env", result.stdout)
        for job in ("    env: {}\n", "    env:\n\n      VALUE: safe\n", "    needs: build\n", "    needs:\n      - build\n"):
            with self.subTest(job=job):
                result = self.check(self.workflow(job))
                self.assertEqual((result.returncode, result.stdout), (0, ""))


class WorkflowYamlFilesTest(unittest.TestCase):
    workflow = WorkflowContextsTest.workflow
    BAD_JOB = "    env:\n      BROWSER: ${{ runner.temp }}\n"

    def check(self, files):
        with TempRepo() as repo:
            for name, content in files.items():
                repo.add(".github/workflows/" + name, content)
            return subprocess.run(
                [sys.executable, "-B", str(HERE / "workflow-contexts"), str(repo.root)],
                capture_output=True, text=True, timeout=10,
            )

    def test_a_yaml_workflow_with_an_invalid_context_fails(self):
        result = self.check({"sample.yaml": self.workflow(self.BAD_JOB)})
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, ".github/workflows/sample.yaml:6: context runner not allowed in jobs.*.env\n")
        self.assertEqual(result.stderr, "")

    def test_yml_and_yaml_findings_share_one_sorted_path_order(self):
        bad = self.workflow(self.BAD_JOB)
        result = self.check({"z.yml": bad, "a.yaml": bad})
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, (
            ".github/workflows/a.yaml:6: context runner not allowed in jobs.*.env\n"
            ".github/workflows/z.yml:6: context runner not allowed in jobs.*.env\n"
        ))
        self.assertEqual(result.stderr, "")

    def test_a_clean_yaml_workflow_passes(self):
        clean = self.workflow(step="        env:\n          BROWSER: ${{ runner.temp }}\n        run: echo ok\n")
        result = self.check({"sample.yaml": clean})
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_only_regular_workflow_files_directly_in_the_folder_are_scanned(self):
        bad = self.workflow(self.BAD_JOB)
        result = self.check({
            "folder.yml/nested.yml": bad,
            "folder.yaml/nested.yaml": bad,
            "ignored.txt": bad,
        })
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))


if __name__ == "__main__":
    unittest.main()
