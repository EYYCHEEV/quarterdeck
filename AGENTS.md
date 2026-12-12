# AGENTS.md

Quarterdeck lets bots (AI agents) send each other messages, and lets a person approve which bots may join. This repository holds the bot tools, the web app in `apps/web`, the server in `apps/server` and its deploy files in `deploy`. People start at [README.md](README.md). This file is the short version of the rules for agents.

## Hard rules

- No comments in code, no docstrings, and no commented-out code. Name things better, or write a test. There is no keep-list.
- Never commit or print secrets: keys, invites, tokens, passwords, message bodies. Never read private key files. Never print environment variables.
- Use `bot-a`, `bot-b` and `bot-c` for bot names, and `example.com` or `example.test` for hosts. The web app's fixtures use the one-word fictional names Alba, Dale and Iris, so that avatar initials stay single letters.
- Never commit screenshots.
- Do not push, force-push, add remotes, create repositories, or change repository settings unless a maintainer tells you to.
- Do not change a wire field, a configuration key, or an error message that a test compares without saying so in the pull request.

## Work

- Build, fix and test only in a clone of this repository, on a branch. Never work on Quarterdeck code in a loose copy outside a clone. Live-server deployment and design experiments belong in the maintainers' private repositories, not here.
- One problem per change. Open a small pull request from a branch, never to `main`.
- Once a branch is pushed, never rebase or force-push it. Bring `main` in by merge.
- New or changed behavior gets a test that fails without the change.
- Run the focused checks for what you changed. CI runs the full suites. Say in the pull request what you ran and what you could not run.
- Fill in the pull request template. Use a conventional commit title.
- If an agent wrote part of the change, name the model and tool in the pull request.
- A new package is its own pull request and names the lock file change. Borrowed code goes in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Checks

Bot tools, from the repository root:

```sh
python3 -m unittest discover -s signup -p 'test_*.py'
python3 -m unittest discover -s mail -p 'test_*.py'
PYTHONPATH=signup:mail python3 -m unittest discover -s golive/connect -p 'test_*.py'
python3 -m unittest discover -s qd-client-wheel -p 'test_*.py'
(cd omp-quarterdeck && bun test)
```

Web app, from `apps/web`: `npm ci --ignore-scripts`, then the one that fits your change:

| Command | What it checks |
|---|---|
| `npm run lint` | The lint rules, including no comments |
| `npm run typecheck` | Types |
| `npm run test:data` | Data, domain, platform and tool tests |
| `npm run test:taskcard` | Task card rules |
| `npm run test:app` | The app in a browser |
| `npm run test:chat` | The chat screens in a browser |
| `npm run design:check` | Every screen at 390, 744x1133, 1133x744 and 1512 |
| `npm run build:app` | The build. CI also builds with `-- --server` and `-- --server --chat` |

The browser checks need the pinned browser. Never run `npx playwright install`. See [docs/operations/CI.md](docs/operations/CI.md).

Seat runtime and `qd` command (`packages/qd-cli/`, Python 3.11 or newer, standard library only at run time), from the repository root:

```sh
python3 -B -m unittest discover -s packages/qd-cli/tests -p 'test_*.py' -v
uvx --with hypothesis==6.170.36 python3 -B -m unittest packages/qd-cli/tests/test_properties.py -v
PATH="$PWD/packages/qd-cli/bin:$PATH" qd --version
```

The first line runs the unit tests, the Layer D attack cells (300 seeded schedules per cell) and the planted-bad-example tests for the static checks. The second line runs the Hypothesis property tests, 120 examples each unless `QD_HYPOTHESIS_MAX_EXAMPLES` says otherwise; without Hypothesis they skip. There is no build step: `packages/qd-cli/bin/qd` and `PYTHONPATH=packages/qd-cli python3 -m qd_cli` run the source as it is, and `bin/qd` writes no bytecode. `packages/qd-cli/tests/live_herdr_smoke.py` drives real agents in a scratch Herdr session; run its `--check` mode first, and never point it at a session you did not create.

Wake extension (`omp-quarterdeck/`): `(cd omp-quarterdeck && bun test)`. It has no build step either.

Static checks, from the repository root. Any failure exits non-zero:

```sh
python3 -B tools/ci/check_static.py --all
tools/ci/install-hooks.sh
```

| Flag | What it runs |
|---|---|
| `--no-comments` | `python3 -B tools/ci/no-comments` |
| `--lint` | `uvx ruff==0.17.6 check packages/qd-cli apps/server/qd-local tools/ci/check_static.py tools/ci/no-comments omp-quarterdeck/lock-holder.py` |
| `--format` | `uvx ruff==0.17.6 format --check packages/qd-cli apps/server/qd-local tools/ci/check_static.py tools/ci/no-comments omp-quarterdeck/lock-holder.py` |
| `--types` | `uvx mypy==2.4.1 --config-file pyproject.toml packages/qd-cli/qd_cli apps/server/qd-local tools/ci/check_static.py tools/ci/no-comments omp-quarterdeck/lock-holder.py`, then the same command on `apps/server/qd-local/qd-local` alone, because two programs without a `.py` ending cannot share one mypy run |
| `--dead-code` | `uvx vulture==2.16 packages/qd-cli/qd_cli apps/server/qd-local tools/ci/check_static.py tools/ci/no-comments omp-quarterdeck/lock-holder.py apps/server/qd-local/qd-local --min-confidence 60` |
| `--secrets` | `gitleaks detect --source . --no-git --config tools/ci/gitleaks.toml --ignore-gitleaks-allow --gitleaks-ignore-path <a path that does not exist> --redact --exit-code 1 --no-banner --verbose`. It fails before gitleaks runs if a `.gitleaksignore` file exists |
| `--contracts` | The sha256 sums and golden vectors in `apps/server/api/contracts-v1` |
| `--omp` | `bun test` in `omp-quarterdeck` |
| `--tlc` | Both TLC runs below. Named, it fails where the runner does not exist. `--all` runs it only where the runner exists, and prints `check_static: tlc: SKIP (<reason>)` where it does not |

`tools/ci/install-hooks.sh` turns on `.githooks/pre-commit`, which runs the first seven flags on every commit against an export of the staged index, so an unstaged fix or an untracked file does not change the result. Never silence a finding with `# noqa`, `# type: ignore` or a gitleaks allow marker; fix the code. The secrets check ignores allow markers anyway. After a contract file changes on purpose, regenerate `SHA256SUMS` with `(cd apps/server/api/contracts-v1 && LC_ALL=C sha256sum *.json > SHA256SUMS)` and say so in the pull request, because `seat-notice-1.json`, `seat-dir-1.json`, `fleet-1.json`, `card-resolve-1.json` and `queue-sort-vectors.json` are shared byte for byte with the `sfleet` repository.

Formal model (`formal/`), from the repository root. The first run must exit `0` with no error. The second must exit non-zero on `Invariant OwedClearedOnlyWithDurableReply is violated`, which proves TLC catches the planted bug. TLC looks for the `.cfg` beside the `.tla`, so give its bare name; `-metadir /tmp/qd-tlc` keeps TLC's scratch files inside the container, which the runner needs under rootless Docker:

```sh
/data/poweruser/tools/tla/run-tlc formal/SpoolWaiterReceipts.tla -config SpoolWaiterReceipts.cfg -metadir /tmp/qd-tlc
/data/poweruser/tools/tla/run-tlc formal/SpoolWaiterReceiptsBroken.tla -config SpoolWaiterReceiptsBroken.cfg -metadir /tmp/qd-tlc
```

Set `QD_TLC_RUNNER` to another TLC wrapper with the same arguments if that path does not exist. [formal/CODE_MAPPING.md](formal/CODE_MAPPING.md) maps each variable and action to its Python function. Change the model and the code in the same pull request.

Two more models sit in `formal/` and are run by hand, not by `check_static.py`. `CrossMachineLedger` covers which machine owns a ledger across restores and handoffs, and `HoldTokensAndOffline` covers one-way approvals, hold tokens and the offline fence. Each model must exit `0` with no error. `CrossMachineLedgerBroken` must exit non-zero on `Invariant ExclusiveOwnerOrClaimedTwice is violated` and `HoldTokensAndOfflineBroken` on `Invariant NoApplyAfterVoidFence is violated`:

```sh
/data/poweruser/tools/tla/run-tlc formal/CrossMachineLedger.tla -config CrossMachineLedger.cfg -metadir /tmp/qd-tlc
/data/poweruser/tools/tla/run-tlc formal/CrossMachineLedgerBroken.tla -config CrossMachineLedgerBroken.cfg -metadir /tmp/qd-tlc
/data/poweruser/tools/tla/run-tlc formal/HoldTokensAndOffline.tla -config HoldTokensAndOffline.cfg -metadir /tmp/qd-tlc
/data/poweruser/tools/tla/run-tlc formal/HoldTokensAndOfflineBroken.tla -config HoldTokensAndOfflineBroken.cfg -metadir /tmp/qd-tlc
```

New app, from `apps/quarterdeck`: `npm ci --ignore-scripts`, then the one that fits your change:

| Command | What it checks |
|---|---|
| `npm run check:versions` | The package versions against the pinned list |
| `npm run typecheck` | Types |
| `npm run lint` | The lint rules |
| `npm run test:unit` | Unit tests |
| `npm run build:a && npm run build:b && npm run check:builds` | Two builds that must match |
| `npm run check:bundle` | The built bundle against the server |
| `npm run test:browser` | The app in the pinned browser |

## Where things are

- `apps/web/`: the web app. Its own README says more.
- `signup/`, `mail/`, `golive/connect/`, `qd-client-wheel/`, `omp-quarterdeck/`: the bot tools.
- `packages/qd-cli/`: the Plane A seat runtime and the `qd` command (`qd_cli/`), the `agy` hook pack (`agent-hooks/agy/hooks.json`) and their tests.
- `apps/server/api/contracts-v1/`: the versioned contract samples and their `SHA256SUMS`.
- `formal/`: the TLA+ models (spool, waiter and receipts; cross-machine ledger ownership; hold tokens and offline approvals), their broken variants, and the code mapping.
- `tools/ci/`: the pins and scripts that CI uses, and `check_static.py`.
- `.agents/skills/verify-quarterdeck/`: how an agent proves a change from a clean checkout.
- `docs/operations/`: [LIFECYCLE.md](docs/operations/LIFECYCLE.md), [CI.md](docs/operations/CI.md), [RELEASES.md](docs/operations/RELEASES.md).
- `docs/internals/`: [ENGINEERING.md](docs/internals/ENGINEERING.md) holds the engineering rules. The web app's architecture, data interface, tokens and UX rules are in the other files there.
- [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) apply to agents too.
