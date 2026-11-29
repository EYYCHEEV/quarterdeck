from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT.parent / "qd-check-6x-wake-20261104/mutants.py"
EXPECTED_TESTS = 117


def main():
    source = HARNESS.read_text()
    old_root = 'ROOT = Path(__file__).parent / "frozen"'
    old_count = "result.testsRun != 86"
    if source.count(old_root) != 1 or source.count(old_count) != 1:
        raise RuntimeError("checker adapter anchors changed")
    source = source.replace(old_root, "ROOT = Path(" + repr(str(ROOT)) + ")", 1)
    source = source.replace(old_count, f"result.testsRun != {EXPECTED_TESTS}", 1)
    source = source.replace('"intake.service"', '"verify.service"').replace('"intake/service.py"', '"verify/service.py"').replace("sys.modules['intake.service']", "sys.modules['verify.service']")
    namespace = {"__name__": "__main__", "__file__": str(Path(__file__).resolve())}
    exec(compile(source, str(HARNESS), "exec"), namespace)


if __name__ == "__main__":
    raise SystemExit(main())
