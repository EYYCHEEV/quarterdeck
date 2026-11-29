
import ast
import contextlib
import io
import sys
import tokenize
from pathlib import Path
from unittest.mock import patch

from runner.__main__ import main
from support import SafeTest

ROOT = Path(__file__).parents[1]
LOCAL = {"common", "outbox", "verify", "durable", "notice", "deployment", "intake", "sender", "broker", "runner", "install", "wake_key"}


class SourceContract(SafeTest):
    def test_python_sources_parse_on_python312_and_have_no_comments(self):
        for path in sorted(ROOT.rglob("*.py")):
            with self.subTest(path=str(path.relative_to(ROOT))):
                raw = path.read_bytes()
                ast.parse(raw, feature_version=(3, 12))
                comments = [token for token in tokenize.tokenize(io.BytesIO(raw).readline) if token.type == tokenize.COMMENT]
                self.assertEqual(comments, [])

    def test_runtime_imports_are_standard_library_or_owned_modules(self):
        for path in sorted(ROOT.rglob("*.py")):
            if "tests" in path.parts:
                continue
            tree = ast.parse(path.read_text())
            for item in ast.walk(tree):
                if isinstance(item, ast.Import):
                    names = [value.name.split(".")[0] for value in item.names]
                elif isinstance(item, ast.ImportFrom) and item.module:
                    names = [item.module.split(".")[0]]
                else:
                    continue
                for name in names:
                    self.assertIn(name, sys.stdlib_module_names | LOCAL)

    def test_switch_entrypoint_never_executes_without_explicit_execution_flag(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch("runner.__main__.Management", side_effect=AssertionError("must not contact helper")):
            status = main(["--config", "/standin/never-opened"])
        self.assertEqual(status, 2)
        self.assertEqual(output.getvalue(), "QD_WAKE_FAIL bot=all class=4xx\n")

    def test_switch_entrypoint_errors_are_fixed_not_tracebacks(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            status = main(["--config", str(self.directory / "missing"), "--execute"])
        self.assertEqual(status, 3)
        self.assertEqual(output.getvalue(), "QD_WAKE_FAIL bot=all class=4xx\n")
