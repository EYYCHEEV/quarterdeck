import argparse
import os
import pathlib
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
RUFF = ("uvx", "ruff==0.17.6")
MYPY = ("uvx", "mypy==2.4.1")
VULTURE = ("uvx", "vulture==2.16")
SCRIPTS = ("tools/ci/check_static.py", "tools/ci/no-comments", "omp-quarterdeck/lock-holder.py")
QD_LOCAL = "apps/server/qd-local"
QD_LOCAL_PROGRAM = "apps/server/qd-local/qd-local"
LINT_TARGETS = ("packages/qd-cli", QD_LOCAL, *SCRIPTS)
TYPE_TARGETS = ("packages/qd-cli/qd_cli", QD_LOCAL, *SCRIPTS)
CONTRACTS_DIR = "apps/server/api/contracts-v1"
TLC_RUNNER_ENV = "QD_TLC_RUNNER"
TLC_RUNNER = "/data/poweruser/tools/tla/run-tlc"
TLC_SPEC = "formal/SpoolWaiterReceipts"
TLC_BROKEN_SPEC = "formal/SpoolWaiterReceiptsBroken"
TLC_METADIR = "/tmp/qd-tlc"
TLC_CLEAN = "Model checking completed. No error has been found."
TLC_VIOLATED = "Invariant OwedClearedOnlyWithDurableReply is violated."
TOOL_MISSING = 127
IGNORE_FILE = ".gitleaksignore"
NO_IGNORE_FILE = "no-gitleaksignore"


@dataclass(frozen=True)
class Outcome:
    code: int
    output: str


@dataclass(frozen=True)
class Check:
    flag: str
    title: str
    run: Callable[[pathlib.Path], Outcome]


def clean_environment(extra: dict[str, str]) -> dict[str, str]:
    kept = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    kept.pop("NO_COMMENTS_ROOT", None)
    return {**kept, **extra}


def run(root: pathlib.Path, command: Sequence[str], folder: str = ".", **extra: str) -> Outcome:
    try:
        done = subprocess.run(
            list(command),
            cwd=root / folder,
            env=clean_environment(extra),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
            text=True,
            errors="replace",
        )
    except OSError as error:
        return Outcome(TOOL_MISSING, f"could not start {command[0]}: {error.strerror}")
    return Outcome(done.returncode, done.stdout)


def no_comments(root: pathlib.Path) -> Outcome:
    return run(root, (sys.executable, "-B", "tools/ci/no-comments"))


def lint(root: pathlib.Path) -> Outcome:
    return run(root, (*RUFF, "check", *LINT_TARGETS))


def formatting(root: pathlib.Path) -> Outcome:
    return run(root, (*RUFF, "format", "--check", *LINT_TARGETS))


def types(root: pathlib.Path) -> Outcome:
    checked = run(root, (*MYPY, "--config-file", "pyproject.toml", *TYPE_TARGETS))
    if checked.code != 0:
        return checked
    return run(root, (*MYPY, "--config-file", "pyproject.toml", QD_LOCAL_PROGRAM))


def dead_code(root: pathlib.Path) -> Outcome:
    return run(root, (*VULTURE, *TYPE_TARGETS, QD_LOCAL_PROGRAM, "--min-confidence", "60"))


def secrets(root: pathlib.Path) -> Outcome:
    if (root / IGNORE_FILE).exists() or (root / IGNORE_FILE).is_symlink():
        return Outcome(1, f"{IGNORE_FILE}: gitleaks always reads this file, so this repository keeps none; remove it")
    command = ("gitleaks", "detect", "--source", ".", "--no-git", "--config", "tools/ci/gitleaks.toml")
    with tempfile.TemporaryDirectory(prefix="qd-gitleaks-") as empty:
        strict = ("--ignore-gitleaks-allow", "--gitleaks-ignore-path", str(pathlib.Path(empty) / NO_IGNORE_FILE))
        return run(root, (*command, *strict, "--redact", "--exit-code", "1", "--no-banner", "--verbose"))


def contracts(root: pathlib.Path) -> Outcome:
    command = (sys.executable, "-B", "-m", "qd_cli", "contracts", "verify", "--dir", CONTRACTS_DIR)
    return run(root, command, PYTHONPATH="packages/qd-cli")


def omp(root: pathlib.Path) -> Outcome:
    return run(root, ("bun", "test"), folder="omp-quarterdeck")


def tlc_runner() -> str:
    return os.environ.get(TLC_RUNNER_ENV) or TLC_RUNNER


def tlc_model(root: pathlib.Path, spec: str) -> Outcome:
    config = f"{pathlib.PurePosixPath(spec).name}.cfg"
    return run(root, (tlc_runner(), f"{spec}.tla", "-config", config, "-metadir", TLC_METADIR))


def tlc(root: pathlib.Path) -> Outcome:
    clean = tlc_model(root, TLC_SPEC)
    if clean.code != 0 or TLC_CLEAN not in clean.output:
        return Outcome(clean.code or 1, clean.output + "\nthe model must pass with no error")
    broken = tlc_model(root, TLC_BROKEN_SPEC)
    if broken.code == 0 or TLC_VIOLATED not in broken.output:
        return Outcome(1, broken.output + "\nthe broken model must fail on its planted invariant violation")
    return Outcome(0, "the model passes and the broken model fails on its planted invariant violation")


CHECKS = (
    Check("no-comments", "no comments or docstrings", no_comments),
    Check("lint", "ruff lint", lint),
    Check("format", "ruff format", formatting),
    Check("types", "mypy strict", types),
    Check("dead-code", "vulture dead code", dead_code),
    Check("secrets", "gitleaks secret scan", secrets),
    Check("contracts", "contract checksums and golden vectors", contracts),
    Check("omp", "omp-quarterdeck tests", omp),
    Check("tlc", "TLC model and broken model", tlc),
)


def selected(args: argparse.Namespace) -> tuple[list[Check], dict[str, str]]:
    named = [check for check in CHECKS if getattr(args, check.flag.replace("-", "_"))]
    if named and not args.all:
        return named, {}
    runner = tlc_runner()
    if args.tlc or pathlib.Path(runner).exists():
        return list(CHECKS), {}
    reason = f"the TLC runner {runner} does not exist; set {TLC_RUNNER_ENV} to one, or name --tlc to fail without it"
    return [check for check in CHECKS if check.flag != "tlc"], {"tlc": reason}


def listed(flags: Sequence[str]) -> str:
    return " ".join(flags) or "none"


def parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the repository static checks; any failure exits non-zero.")
    parser.add_argument("--all", action="store_true", help="run every check; the default when no check is named")
    parser.add_argument("--root", type=pathlib.Path, default=REPO_ROOT, help="the checkout to check")
    for check in CHECKS:
        parser.add_argument(f"--{check.flag}", action="store_true", help=check.title)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse(argv)
    root = args.root.resolve()
    checks, skipped = selected(args)
    for flag, reason in skipped.items():
        print(f"check_static: {flag}: SKIP ({reason})", flush=True)
    passed = []
    failed = []
    for check in checks:
        outcome = check.run(root)
        verdict = "ok" if outcome.code == 0 else f"FAIL (exit {outcome.code})"
        print(f"check_static: {check.flag}: {verdict}", flush=True)
        if outcome.code == 0:
            passed.append(check.flag)
        else:
            failed.append(check.flag)
            print(outcome.output.rstrip(), flush=True)
    counts = f"{len(passed)} passed, {len(failed)} failed, {len(skipped)} skipped"
    groups = f"passed: {listed(passed)}; failed: {listed(failed)}; skipped: {listed(list(skipped))}"
    print(f"check_static: {counts}; {groups}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
