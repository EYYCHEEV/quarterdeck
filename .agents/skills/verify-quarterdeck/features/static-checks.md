# Contracts and static checks

`tools/ci/check_static.py` is the one command a contributor runs before a commit. It fails closed: a missing tool, a comment, a lint or format or type finding, dead code, a secret-shaped string, or a contract file that does not match `SHA256SUMS` all exit non-zero.

## Sub-features

- `--no-comments`, `--lint`, `--format`, `--types`, `--dead-code`, `--secrets`, `--contracts`, `--omp`, `--tlc`, and `--all`.
- `qd contracts verify [--dir DIR]`: checksums and golden vectors of the eight files in `apps/server/api/contracts-v1`.
- `.githooks/pre-commit`, turned on by `tools/ci/install-hooks.sh`. It checks an export of the staged index, not the working tree.

## How to get to it (user POV)

A contributor runs `python3 -B tools/ci/check_static.py --all` from the repository root, or commits with the hook installed. CI runs the same line in its `repo-static` lane.

## Driving it with the `qd` command

```sh
python3 -B tools/ci/check_static.py --no-comments --lint --format --types --dead-code --secrets --contracts
qd contracts verify
sha256sum apps/server/api/contracts-v1/seat-dir-1.json apps/server/api/contracts-v1/seat-notice-1.json
```

Proof of a clean tree: a last line that starts `check_static: 7 passed, 0 failed, 0 skipped` and then names each check, and `contracts: 0 problem(s) in 8 contract files`. With `--all` on a machine with no TLC runner the same line says `1 skipped` and names `tlc`, after a `check_static: tlc: SKIP (<reason>)` line; `--tlc` named on its own fails there. Proof that a check bites: copy `pyproject.toml`, `tools/ci`, `packages/qd-cli`, `omp-quarterdeck/lock-holder.py` and `apps/server/api/contracts-v1` to a temp folder, run `git init` and `git add --all` there, plant one bad example, and run that copy's `tools/ci/check_static.py` with the matching flag. It must print `check_static: <flag>: FAIL` and exit `1`. `packages/qd-cli/tests/test_static_guards.py` holds a working example of each plant.

## Gotchas

- `--no-comments` reads only files git tracks. A new file is not checked until `git add`. In TypeScript and JavaScript it also finds a comment after code on the same line.
- `uvx` downloads `ruff`, `mypy` and `vulture` on first use and needs the network once.
- `--dead-code` runs vulture at confidence 60, so an unused function, class, constant or attribute fails, not only an unused import.
- `--secrets` scans the whole folder, tracked or not. A stray credential file in the checkout fails it; move the file out. A `gitleaks:allow` marker hides nothing, and a `.gitleaksignore` file fails the check.
- The two shared samples `seat-notice-1.json` and `seat-dir-1.json` must stay byte for byte equal to the copies in the `sfleet` repository. Changing one is a contract bump in both repositories.
