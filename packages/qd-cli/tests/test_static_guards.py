import os
import pathlib
import random
import shutil
import string
import subprocess
import sys
import tempfile
import unittest

sys.path[:0] = [str(pathlib.Path(__file__).resolve().parent), str(pathlib.Path(__file__).resolve().parents[1])]

import support

REQUIRE_ENV = "QD_REQUIRE_STATIC_TOOLS"
TOOLS = ("git", "uvx", "gitleaks")
COPIED = (
    "pyproject.toml",
    "tools/ci/no-comments",
    "tools/ci/check_static.py",
    "tools/ci/gitleaks.toml",
    "packages/qd-cli/qd_cli",
    "packages/qd-cli/bin",
    "apps/server/api/contracts-v1",
)
FAST_FLAGS = ("--no-comments", "--lint", "--format", "--types", "--dead-code", "--secrets", "--contracts")
HASH = chr(35)
PLANTED = "packages/qd-cli/qd_cli/planted.py"
CONTRACTS = "apps/server/api/contracts-v1"


def planted_token() -> str:
    alphabet = string.ascii_letters + string.digits
    seeded = random.Random(20261210)
    return "ghp_" + "".join(seeded.choice(alphabet) for _ in range(36))


class StaticGuardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        missing = [tool for tool in TOOLS if shutil.which(tool) is None]
        if missing and os.environ.get(REQUIRE_ENV) == "1":
            raise AssertionError(f"the static guard tests need these tools on PATH: {missing}")
        if missing:
            raise unittest.SkipTest(f"these tools are not on PATH: {missing}")

    def setUp(self) -> None:
        self.copy = pathlib.Path(tempfile.mkdtemp(prefix="qd-static-")) / "checkout"
        self.addCleanup(shutil.rmtree, self.copy.parent, True)
        for name in COPIED:
            source = support.REPO_ROOT / name
            target = self.copy / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                shutil.copy2(source, target)
        self.env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        self.git("init", "--quiet")
        self.track()

    def git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.copy, env=self.env, check=True, capture_output=True)

    def track(self) -> None:
        self.git("add", "--all")

    def plant(self, name: str, text: str, append: bool = False) -> None:
        path = self.copy / name
        path.write_text((path.read_text(encoding="utf-8") if append else "") + text, encoding="utf-8")
        self.track()

    def check(self, *flags: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, "-B", str(self.copy / "tools" / "ci" / "check_static.py"), *flags]
        return subprocess.run(command, capture_output=True, text=True, env=env or self.env, check=False)

    def assert_caught(self, flag: str, *expected: str) -> None:
        done = self.check(f"--{flag}")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn(f"check_static: {flag}: FAIL", done.stdout)
        self.assertIn("check_static: 0 passed, 1 failed", done.stdout)
        for text in expected:
            self.assertIn(text, done.stdout)

    def test_the_clean_copy_passes_every_fast_check(self) -> None:
        done = self.check(*FAST_FLAGS)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("check_static: 7 passed, 0 failed", done.stdout)

    def test_a_planted_comment_is_caught(self) -> None:
        self.plant("packages/qd-cli/qd_cli/status.py", f"{HASH} planted comment\n", append=True)
        self.assert_caught("no-comments", "packages/qd-cli/qd_cli/status.py", "comment")

    def test_a_planted_docstring_and_an_inline_ignore_are_caught(self) -> None:
        body = f'def planted() -> int:\n    """Planted docstring."""\n    return 1  {HASH} type: ignore\n'
        self.plant(PLANTED, body)
        self.assert_caught("no-comments", f"{PLANTED}:2 docstring", f"{PLANTED}:3 comment")

    def test_a_planted_lint_error_is_caught(self) -> None:
        self.plant(PLANTED, "import os\n")
        self.assert_caught("lint", "F401", "planted.py")

    def test_a_planted_format_error_is_caught(self) -> None:
        self.plant(PLANTED, "PLANTED = {  'a':1 }\n")
        self.assert_caught("format", "planted.py")

    def test_a_planted_strict_type_error_is_caught(self) -> None:
        self.plant(PLANTED, "def planted(value: int) -> str:\n    return value\n")
        self.assert_caught("types", "planted.py:2", "error")

    def test_a_planted_untyped_function_is_caught(self) -> None:
        self.plant(PLANTED, "def planted(value):\n    return value\n")
        self.assert_caught("types", "planted.py:1", "no-untyped-def")

    def test_planted_dead_code_is_caught(self) -> None:
        self.plant(PLANTED, "def planted() -> int:\n    return 1\n    raise RuntimeError\n")
        self.assert_caught("dead-code", "planted.py:3", "unreachable code")

    def test_a_planted_unused_private_function_is_caught(self) -> None:
        self.plant(PLANTED, "def _planted_unused() -> None:\n    pass\n")
        self.assert_caught("dead-code", "planted.py:1", "unused function '_planted_unused'")

    def test_a_planted_secret_token_is_caught_and_redacted(self) -> None:
        token = planted_token()
        self.plant("packages/qd-cli/qd_cli/planted_settings.py", f'ACCESS = "{token}"\n')
        done = self.check("--secrets")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("check_static: secrets: FAIL", done.stdout)
        self.assertIn("planted_settings.py", done.stdout)
        self.assertNotIn(token, done.stdout)

    def test_an_inline_allow_marker_does_not_hide_a_planted_secret(self) -> None:
        token = planted_token()
        self.plant("packages/qd-cli/qd_cli/planted_settings.py", f'ACCESS = "{token}"  {HASH} gitleaks:allow\n')
        done = self.check("--secrets")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("check_static: secrets: FAIL", done.stdout)
        self.assertIn("planted_settings.py", done.stdout)
        self.assertNotIn(token, done.stdout)

    def test_an_ignore_file_does_not_hide_a_planted_secret(self) -> None:
        name = "packages/qd-cli/qd_cli/planted_settings.py"
        self.plant(name, f'ACCESS = "{planted_token()}"\n')
        self.plant(".gitleaksignore", f"{name}:github-pat:1\n")
        self.assert_caught("secrets", ".gitleaksignore")
        (self.copy / ".gitleaksignore").unlink()
        self.assert_caught("secrets", "planted_settings.py")

    def test_a_tampered_contract_is_caught(self) -> None:
        path = self.copy / CONTRACTS / "seat-notice-1.json"
        path.write_bytes(path.read_bytes().replace(b'"urgent":true', b'"urgent":false'))
        self.assert_caught("contracts", "seat-notice-1.json")

    def test_a_tampered_checksum_line_is_caught(self) -> None:
        sums = self.copy / CONTRACTS / "SHA256SUMS"
        lines = sums.read_text(encoding="utf-8").splitlines()
        target = next(index for index, line in enumerate(lines) if line.endswith("  seat-dir-1.json"))
        lines[target] = "0" * 64 + "  seat-dir-1.json"
        sums.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assert_caught("contracts", "seat-dir-1.json")

    def test_a_contract_added_without_a_hash_is_caught(self) -> None:
        (self.copy / CONTRACTS / "extra-1.json").write_text("{}\n", encoding="utf-8")
        self.assert_caught("contracts", "extra-1.json")

    def test_a_missing_contract_is_caught(self) -> None:
        (self.copy / CONTRACTS / "fleet-1.json").unlink()
        self.assert_caught("contracts", "fleet-1.json")

    def test_missing_checksums_fail_closed(self) -> None:
        (self.copy / CONTRACTS / "SHA256SUMS").unlink()
        self.assert_caught("contracts", "SHA256SUMS")

    def test_a_missing_tool_fails_closed(self) -> None:
        done = self.check("--lint", "--secrets", env={**self.env, "PATH": str(self.copy)})
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("check_static: lint: FAIL (exit 127)", done.stdout)
        self.assertIn("check_static: secrets: FAIL (exit 127)", done.stdout)
        self.assertIn("check_static: 0 passed, 2 failed", done.stdout)

    def test_every_named_check_runs_even_after_a_failure(self) -> None:
        self.plant(PLANTED, "import os\n")
        done = self.check("--lint", "--contracts")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("check_static: lint: FAIL", done.stdout)
        self.assertIn("check_static: contracts: ok", done.stdout)
        self.assertIn("check_static: 1 passed, 1 failed", done.stdout)

    def test_the_tlc_check_fails_closed_without_a_runner(self) -> None:
        env = {**self.env, "QD_TLC_RUNNER": str(self.copy / "no-such-runner")}
        done = self.check("--tlc", env=env)
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("check_static: tlc: FAIL (exit 127)", done.stdout)
        skipped = self.check("--contracts", "--all", env=env)
        self.assertNotIn("tlc", skipped.stdout)

    def test_the_tlc_check_needs_a_clean_model_and_a_violated_broken_model(self) -> None:
        runner = self.copy / "fake-tlc"
        script = (
            f"{HASH}!/bin/sh\n"
            'case "$1" in\n'
            '  *Broken.tla) echo "$BROKEN_LINE"; exit "$BROKEN_CODE" ;;\n'
            '  *) echo "Model checking completed. No error has been found."; exit 0 ;;\n'
            "esac\n"
        )
        runner.write_text(script, encoding="utf-8")
        runner.chmod(0o755)
        base = {**self.env, "QD_TLC_RUNNER": str(runner)}
        caught = {
            **base,
            "BROKEN_LINE": "Error: Invariant OwedClearedOnlyWithDurableReply is violated.",
            "BROKEN_CODE": "12",
        }
        self.assertEqual(self.check("--tlc", env=caught).returncode, 0)
        for line, code in (("Model checking completed. No error has been found.", "0"), ("Parse error", "150")):
            missed = self.check("--tlc", env={**base, "BROKEN_LINE": line, "BROKEN_CODE": code})
            self.assertEqual(missed.returncode, 1, missed.stdout)
            self.assertIn("the broken model must fail on its planted invariant violation", missed.stdout)


if __name__ == "__main__":
    unittest.main()
