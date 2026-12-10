# qd-cli

`qd` is the seat-side command of Quarterdeck. It delivers Captain chat messages and fleet notices to one agent seat through files on the local disk, wakes an idle agent with a background waiter, and records what was read and what was answered. It never types into a terminal.

It is pure Python, 3.11 or newer, standard library only. There is nothing to install: put `packages/qd-cli/bin` on the `PATH`.

## The seat directory

One directory per seat, `~/.quarterdeck/seats/<seat_id>/` by default, mode `0700`, files `0600`. The layout is the contract in `apps/server/api/contracts-v1/seat-dir-1.json`:

| Entry | What it holds |
|---|---|
| `spool/` | Incoming messages, one JSON file each, published by rename |
| `outbox/` | Receipts and replies waiting for the home store |
| `journal` | Append-only record: `turn_open`, `offer`, `inv_ok`, `inv_failed`, `fence`, `read`, `done`, `answer`, `turn_close` |
| `gen` | The generation number; it goes up on every runtime start, resume, owner rebind and fence |
| `owner` | The runtime process that owns the seat: pid, start time, runtime name |
| `waiter.lock` | Held with `flock` by the one waiter; holds its pid, start time and `gen` |
| `beat` | Touched by the waiter every 5 s |
| `grace` | Present during a planned restart |
| `arm_failed` | Present when the agent was asked to start the waiter and did not |

## Choosing the seat

Every command takes `--seat <id>` and `--seat-dir <path>`. Without them it reads:

| Variable | Meaning |
|---|---|
| `QD_SEAT` | The seat id |
| `QD_SEAT_DIR` | The seat directory itself |
| `QD_SEATS_DIR` | The folder that holds seat directories; default `~/.quarterdeck/seats` |
| `QD_HOME_DIR` | A folder that stands in for the home store: `to-seat/` and `from-seat/` |
| `QD_OWNER_PID`, `QD_OWNER_START` | The runtime process, when the hook cannot find it by walking up from its own process |

## Commands

| Command | What it does |
|---|---|
| `qd seat init` | Creates the seat directory |
| `qd seat arm` | The waiter. Prints `qd: N new (U urgent)` and exits when something waits. Prints `ALREADY_ARMED` when a waiter for this `gen` holds the lock. Exits `75` when it cannot take the lock in 1.5 s. At startup, when the process in `owner` is gone, it takes the live runtime it runs under as the new owner and bumps `gen`; with no live runtime it prints `OWNER_STALE` on standard error and exits `2` |
| `qd seat hook <Event>` | Runs one hook: `SessionStart`, `PreInvocation`, `PostInvocation` or `Stop`. Reads the payload on standard input and prints the reply as JSON |
| `qd seat status` | Prints seat health as JSON: `up`, `down`, `unconfirmed` or `restarting` |
| `qd seat enqueue` | Publishes one message into `spool/`; the local bridge for `sfleet` and for tests |
| `qd seat grace` | Starts a planned restart window and bumps `gen`; `--clear` ends it |
| `qd reply [--to id1,id2] <text>` | Saves a reply. `answers[]` holds the ids in `--to`, or the one unanswered Captain message offered in this turn |
| `qd read <ids>` | Marks messages read by hand, for runtimes without hooks, and sends the `read` receipts to the home store at once when one is set (`"flushed"` in the output) |
| `qd owed` | Lists Captain messages that still have no reply |
| `qd contracts verify` | Checks the contract files against `SHA256SUMS` and their golden vectors |

The waiter's standard output is only ever one of the two lines above. Message text reaches the agent through the `PreInvocation` hook, one JSON line per message, marked as data.

A message is marked `read` or `done` only on proof that its invocation ended normally: the offer marker in a transcript row whose `status` is `DONE` or `COMPLETED`, plus the `inv_ok` line that `PostInvocation` or a normal `Stop` writes. Anything less is fenced (`fence <gen> <msg_id>`, then `gen` goes up) and offered again. After three fences a message gets one final offer, and is then left alone until the runtime restarts.

A hook waits at most 60 ms for another `qd` process that holds the seat. Past that it prints `{}`, writes `qd: hook <Event> failed: SeatBusyError` on standard error and leaves the work to the next hook. A `Stop` that gives up this way first leaves a `.stop-<gen>-<turn>.json` file in the seat folder. The next hook, or the waiter's next check, ends the turn from that file and removes it, so a message the turn did not confirm is still offered again and still wakes the agent. The waiter talks to the home store on its own thread, so a home store that hangs delays neither the local wake nor `beat`.

## Hooks for agy

`agent-hooks/agy/hooks.json` is the hook pack. Merge it into the workspace's `.agents/hooks.json`, start `agy` with `QD_SEAT` set, and make sure `qd` is on the `PATH` that `agy` gives its hooks. The hooks do local file work only and make no network call.

`omp-quarterdeck` reads and writes the same seat directory from inside `stronk-omp`; see `omp-quarterdeck/INSTALL.md`.

## Tests

From the repository root:

```sh
python3 -B -m unittest discover -s packages/qd-cli/tests -p 'test_*.py'
uvx --with hypothesis==6.170.36 python3 -B -m unittest packages/qd-cli/tests/test_properties.py
python3 -B packages/qd-cli/tests/live_herdr_smoke.py --check
```

The first runs the unit tests and the fault suite (300 seeded trials per attack). The second runs the property tests, 120 examples each unless `QD_HYPOTHESIS_MAX_EXAMPLES` gives another whole number of 1 or more; without `hypothesis` they are skipped, and `QD_REQUIRE_HYPOTHESIS=1` turns that skip into a failure. The third is the offline self-test of the live harness. Its live mode, `--runtime agy` or `--runtime stronk-omp`, starts real agents in a scratch Herdr session and costs model calls. `--trials N` (a whole number of 1 or more, default 1) repeats the live run `N` times per runtime, each in a scratch Herdr session of its own, and prints one `trial_result` line per trial and one `runtime_summary` line per runtime. The harness never types into a pane, so the composer draft it expects is the empty one; it compares the whole draft, every line, byte for byte, at each capture. For `stronk-omp` it reads the composer text through a read-only probe extension (`omp-quarterdeck/test/draft-probe.ts`), and for `agy` it reads the text from the pane capture. Every capture is kept as evidence.

`bin/qd` never writes bytecode, so running it leaves no `__pycache__` in the checkout.

The TLA+ model of this protocol is in `formal/`, with a table from each model action to the function here that implements it.
