import ast
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXTRA = ("runner/errors.py", "tests/test_management_response.py", "tests/test_management_deadlines.py", "tests/management_child.py", "tests/mutation_fix1.py")
PIN = "5eb6ddc769633577f630a8a2a686d3ccdcbdecc2aa7e600a16d7c67f69f1aed5"


class EqualBudgets(ast.NodeTransformer):
    def __init__(self):
        self.changed = 0

    def visit_Assign(self, node):
        if any(isinstance(target, ast.Name) and target.id in {"SOCKET_TIMEOUT", "HELPER_TIMEOUT", "HOST_TIMEOUT"} for target in node.targets):
            node.value = ast.Constant(value=20)
            self.changed += 1
        return node


class RemoveDecodedWalk(ast.NodeTransformer):
    def __init__(self):
        self.changed = 0

    def visit_FunctionDef(self, node):
        if node.name == "checked_json":
            for statement in node.body:
                if isinstance(statement, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "pending" for target in statement.targets):
                    statement.value = ast.List(elts=[], ctx=ast.Load())
                    self.changed += 1
        return node


def main():
    names = {line.split("  ", 1)[1] for line in (ROOT / "SHA256SUMS").read_text().splitlines()}
    names.update(EXTRA)
    reader = (ROOT.parent / "helper/management_transport.py").read_bytes()
    if hashlib.sha256(reader).hexdigest() != PIN:
        raise RuntimeError("helper code pin mismatch")
    mutants = (("equal-budgets", EqualBudgets, 3, "test_management_deadlines.py", "test_budget_constants_have_required_order_and_margins", 1), ("decoded-walk-removed", RemoveDecodedWalk, 1, "test_management_response.py", None, 7))
    for name, transformer, count, pattern, selected, cases in mutants:
        with tempfile.TemporaryDirectory(prefix="wake-fix1-mutant-") as directory:
            root = Path(directory)
            target = root / "golive/wake"
            target.mkdir(parents=True)
            for relative in sorted(names):
                path = Path(relative)
                if path.is_absolute() or ".." in path.parts or (ROOT / path).is_symlink():
                    raise RuntimeError("unsafe fixture payload")
                destination = target / path
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / path, destination)
            helper = root / "golive/helper/management_transport.py"
            helper.parent.mkdir(parents=True)
            helper.write_bytes(reader)
            path = target / "runner/helper_request.py"
            change = transformer()
            tree = change.visit(ast.parse(path.read_text()))
            if change.changed != count:
                raise RuntimeError("mutation target mismatch")
            path.write_text(ast.unparse(ast.fix_missing_locations(tree)) + "\n")
            command = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-p", pattern]
            if selected is not None:
                command.extend(["-k", selected])
            result = subprocess.run(command, cwd=target, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90, check=False, env={"PATH": os.defpath, "LC_ALL": "C", "TMPDIR": str(root), "PYTHONDONTWRITEBYTECODE": "1"})
            output = result.stdout + result.stderr
            ran = re.search(rb"Ran (\d+) tests?", output)
            failed = re.search(rb"FAILED \(failures=(\d+)\)", output)
            if result.returncode != 1 or ran is None or int(ran[1]) != cases or failed is None or int(failed[1]) < 1:
                print(f"MUTANT_INVALID_OR_SURVIVED name={name} exit={result.returncode}")
                return 1
            print(f"MUTANT_KILLED name={name} methods={cases} failure_events={int(failed[1])}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
