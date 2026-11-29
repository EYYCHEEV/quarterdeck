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
PIN = "5eb6ddc769633577f630a8a2a686d3ccdcbdecc2aa7e600a16d7c67f69f1aed5"


class RestoreExactRefusalBypass(ast.NodeTransformer):
    def __init__(self):
        self.changed = 0

    def visit_Assign(self, node):
        if any(isinstance(target, ast.Name) and target.id == "ordinary" for target in node.targets):
            node.value = ast.parse("result.returncode == 1 and (pre_dispatch or exact_refusal)", mode="eval").body
            self.changed += 1
        return node


def main():
    names = {line.split("  ", 1)[1] for line in (ROOT / "SHA256SUMS").read_text().splitlines()}
    names.update(("tests/test_management_exact_refusal.py", "tests/mutation_fix2.py"))
    reader = (ROOT.parent / "helper/management_transport.py").read_bytes()
    if hashlib.sha256(reader).hexdigest() != PIN:
        raise RuntimeError("helper code pin mismatch")
    with tempfile.TemporaryDirectory(prefix="wake-fix2-mutant-") as directory:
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
        path = target / "runner/operations.py"
        change = RestoreExactRefusalBypass()
        tree = change.visit(ast.parse(path.read_text()))
        if change.changed != 1:
            raise RuntimeError("mutation target mismatch")
        path.write_text(ast.unparse(ast.fix_missing_locations(tree)) + "\n")
        command = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-p", "test_management_exact_refusal.py", "-k", "test_mutating_socket_refusal_waits_and_stops_on_late_commit"]
        result = subprocess.run(command, cwd=target, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90, check=False, env={"PATH": os.defpath, "LC_ALL": "C", "TMPDIR": str(root), "PYTHONDONTWRITEBYTECODE": "1"})
        output = result.stdout + result.stderr
        if result.returncode != 1 or re.search(rb"Ran 1 test\b", output) is None or b"FAILED (failures=1)" not in output:
            print(f"MUTANT_INVALID_OR_SURVIVED name=exact-exit1-bypass exit={result.returncode}")
            return 1
        print("MUTANT_KILLED name=exact-exit1-bypass methods=1 assertion_failures=1 errors=0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
