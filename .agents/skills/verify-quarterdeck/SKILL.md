---
name: verify-quarterdeck
description: "Prove a Quarterdeck change from a clean checkout by driving the real `qd` seat command, its hooks, its waiter and the repository checks the way a seat runtime and a contributor do. Use after any change under packages/qd-cli, omp-quarterdeck, formal, apps/server/api/contracts-v1 or tools/ci, or when asked to verify Quarterdeck."
---

# Verify Quarterdeck

Quarterdeck has several surfaces. This skill drives the one a seat runtime touches: the `qd` command in `packages/qd-cli`, its Plane A seat directory, and the checks that guard it. The web apps (`apps/web`, `apps/quarterdeck`) and the server (`apps/server`) have their own checks in [AGENTS.md](../../../AGENTS.md); run those for changes there.

Everything below runs from the repository root of a clone. Nothing here touches a live server, a live seat under `~/.quarterdeck`, or an existing Herdr pane.

## Launch

`qd` is a short-lived command with no server and no build step. "Launch" means: put the source on the path and give each drive its own scratch seat.

```sh
export PATH="$PWD/packages/qd-cli/bin:$PATH"
export QD_SEAT=bot-a
export QD_SEAT_DIR="$(mktemp -d)/seat"
export QD_OWNER_PID=$$
qd seat init
```

Ready means `qd seat init` printed one JSON line with `"gen":0` and the scratch directory holds `spool/` and `outbox/` at mode `0700`. `QD_OWNER_PID` names the process that plays the seat runtime; the waiter exits silently when that process is gone, so keep the shell that set it open. Teardown is `rm -rf` of the scratch directory after stopping any waiter you started.

## Doctor

One read-only check tells you whether this checkout is worth driving:

```sh
python3 --version && uvx --version && gitleaks version && bun --version && PATH="$PWD/packages/qd-cli/bin:$PATH" qd --version && PATH="$PWD/packages/qd-cli/bin:$PATH" qd contracts verify
```

It needs Python 3.11 or newer, prints `qd 0.1.0` and ends with `contracts: 0 problem(s) in 8 contract files`. If `uvx`, `gitleaks` or `bun` is missing, the static checks fail closed; install the tool, do not skip the check. `/data/poweruser/tools/tla/run-tlc` must exist for the TLC runs; set `QD_TLC_RUNNER` if your TLC wrapper lives elsewhere.

## Drive

Run the whole seat journey with the shipped helper. It uses only real `qd` commands in a scratch seat and removes the seat afterwards:

```sh
.agents/skills/verify-quarterdeck/seat-journey.sh "$PWD/../qd-verify-evidence"
```

The argument is the evidence folder; leave it out and the helper makes one under the system temp folder and prints its path. The last line is `seat-journey: PASS, evidence <dir>` and the exit code is `0`, or `FAIL` and `1` with one `FAIL` line per missing fact.

What it drives, in order, so you can repeat any step by hand:

1. `qd seat init`, then `qd seat hook SessionStart` with `{}` on standard input.
2. `qd seat enqueue --kind captain_chat --id m-1 --text ...` and `qd seat enqueue --kind fleet_notice --id n-1 --text ... --urgent`: the local bridge that publishes into `spool/`.
3. `qd seat hook PreInvocation` with `{"invocationNum":0,"transcriptPath":"<file>"}`. The reply holds `injectSteps`; the helper appends each injected text to the transcript file as a `SYSTEM_MESSAGE` line, the way `agy` does.
4. `qd seat hook PostInvocation`, `qd reply <text>`, `qd seat hook Stop` with `{"terminationReason":"NO_TOOL_CALL","continuationActive":false,...}`.
5. `qd seat arm --poll-s 0.1` in the background, a second `qd seat arm` (must print `ALREADY_ARMED`), one more chat message (the first waiter must exit printing only `qd: 1 new (1 urgent)`).
6. A fresh waiter, `kill -9` on it, `qd seat status` (must say `"waiter":"down"`), a new waiter, `qd seat status` (must say `"waiter":"up"`).

Then run the checks that match what you changed. Each must exit `0`:

```sh
python3 -B tools/ci/check_static.py --all
python3 -B -m unittest discover -s packages/qd-cli/tests -p 'test_*.py' -v
uvx --with hypothesis==6.170.36 python3 -B -m unittest packages/qd-cli/tests/test_properties.py -v
python3 -B -m unittest discover -s tools/ci -p 'test_*.py' -v
(cd omp-quarterdeck && bun test)
/data/poweruser/tools/tla/run-tlc formal/SpoolWaiterReceipts.tla -config SpoolWaiterReceipts.cfg -metadir /tmp/qd-tlc
```

This one must exit non-zero and print `Invariant OwedClearedOnlyWithDurableReply is violated`:

```sh
/data/poweruser/tools/tla/run-tlc formal/SpoolWaiterReceiptsBroken.tla -config SpoolWaiterReceiptsBroken.cfg -metadir /tmp/qd-tlc
```

To prove a static check still bites, plant a bad example in a throwaway copy, never in the checkout. `packages/qd-cli/tests/test_static_guards.py` does this for a comment, a lint error, a format error, a type error, dead code, a secret-shaped token and a tampered contract; read it for the pattern.

For real agent runtimes there is `packages/qd-cli/tests/live_herdr_smoke.py`. Run `python3 -B packages/qd-cli/tests/live_herdr_smoke.py --check` first. Its live mode starts real `agy` and `stronk-omp` panes in a scratch Herdr session and costs model calls; run it only when the change touches the hooks, the waiter or the wake extension, and never against a session you did not create.

## Evidence

A proof is the exact command, its exit code, and the files the helper wrote. Keep these:

- The evidence folder from `seat-journey.sh`: every hook reply, every status snapshot, the waiter output, and `journal.txt`.
- The last line of each check, for example `check_static: 9 passed, 0 failed, 0 skipped; passed: ...`, `Ran N tests`, `OK`, the `bun test` pass count, and TLC's `Model checking completed. No error has been found.` A `check_static: tlc: SKIP (...)` line means the model was not checked on that machine; say so.
- `git rev-parse HEAD` and `sha256sum apps/server/api/contracts-v1/*.json`.

Proof standards for this repository:

- Drive the real command. Do not call `qd_cli` functions from a script and call that a proof of the command.
- Capture the action and the resulting state: a hook reply alone is not proof; the journal line and the outbox file it caused are.
- `Read` is proven by a `read <gen> <id>` journal line that comes after a `read` receipt file in `outbox/`, never by the waiter's wake line.
- A cleared debt is proven by `qd owed` plus the `answer <gen> <id> <client_id>` line plus the reply file or its flushed copy.
- The waiter's standard output must match `qd: N new (U urgent)` or `ALREADY_ARMED` exactly. Any message text there is a failure.
- The fake home store in the unit tests stands in for a server that does not exist yet in this component. Say so; do not present it as a live home store.

## Cleanup

Stop only what you started: `kill <pid>` on waiters whose process id you recorded, then `rm -rf` on your scratch seat. Never `pkill qd`, never remove `~/.quarterdeck`, never close a Herdr pane you did not open. `seat-journey.sh` cleans its own scratch seat on exit and leaves the evidence folder in place. `check_static.py` leaves `.mypy_cache`, `.ruff_cache` and `.hypothesis` in the checkout; all three are ignored by git.

## Helpers

- `.agents/skills/verify-quarterdeck/seat-journey.sh [evidence-dir]`: the journey above. Executable, Bash, no arguments needed.
- `python3 -B tools/ci/check_static.py [--all | --no-comments --lint --format --types --dead-code --secrets --contracts --omp --tlc]`: the static checks.
- `python3 -B packages/qd-cli/tests/live_herdr_smoke.py --check`: the offline doctor for the live harness.

## Feature map

[features/README.md](features/README.md) lists each user-facing feature with how to reach it, how to drive it and what end state proves it.
