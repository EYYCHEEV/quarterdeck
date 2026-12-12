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

More folders appear beside these the first time a seat talks to a home store that can refuse a send (the local seat socket or the hosted store). They are not part of `seat-dir/1`, and nothing but `qd` reads them:

| Entry | What it holds |
|---|---|
| `queue/` | Replies with quotes or attachments, cards and mail acknowledgements that wait for the home store, plus the attachment bytes as `<sha256>.blob` |
| `refused/` | Items the home store refused for good. A refused reply answers nothing: the Captain message stays owed |
| `unsent/` | Hosted store only: one empty marker per mail copy the mail server took into Sent and then refused to deliver. A marked copy never counts as delivered; the next send moves it out of Sent and mails the reply again |

A reply in `queue/` writes its `reply` and `answer` journal lines only when the home store accepts it. A reply saved with no such home store goes to `outbox/` and is journaled at once, as before. The local home store refuses a client id it already holds for a different reply (`key_conflict`), and a reply whose `answers` names anything but a Captain message of the seat's own thread; both move to `refused/`. A token the local home store does not take (`forbidden`) is a setup fault, not a refusal: the item stays queued and the pass ends as if the store did not answer.

## Choosing the seat

Every command takes `--seat <id>` and `--seat-dir <path>`. Without them it reads:

| Variable | Meaning |
|---|---|
| `QD_SEAT` | The seat id |
| `QD_SEAT_DIR` | The seat directory itself |
| `QD_SEATS_DIR` | The folder that holds seat directories; default `~/.quarterdeck/seats` |
| `QD_HOME_DIR` | A folder that stands in for the home store: `to-seat/` and `from-seat/` |
| `QD_OWNER_PID`, `QD_OWNER_START` | The runtime process, when the hook cannot find it by walking up from its own process |
| `QD_HOME_SOCK`, `QD_BOT_TOKEN_FILE` | The local home store's `seat.sock` and the private file (mode 0600) with the seat's token. The store answers that token once, when the seat is first registered on the socket, and `qd` sends it with every request. `QD_HOME_SOCK` without `QD_BOT_TOKEN_FILE` is refused with exit `2` |
| `QD_HOME_URL`, `QD_BOT_TOKEN_FILE` | The hosted home store's origin and the private file with the seat's token |
| `QD_JMAP_SESSION_URL`, `QD_JMAP_KEY_FILE`, `QD_CAPTAIN` | The hosted mail session, the private file with its key, and the Captain's account name or address. All three are needed with `QD_HOME_URL`; there is no default Captain |
| `QD_PUSH_TIER` | The wake tier for `qd inbox`: `A`, `B` or `C` |

The home store is picked in this order: `--home-dir` or `QD_HOME_DIR`, then `QD_HOME_URL`, then `QD_HOME_SOCK`, then none. With none, everything stays on disk until a later command or the waiter can send it.

## Commands

| Command | What it does |
|---|---|
| `qd seat init` | Creates the seat directory |
| `qd seat arm` | The waiter. Prints `qd: N new (U urgent)` and exits when something waits. Prints `ALREADY_ARMED` when a waiter for this `gen` holds the lock. Exits `75` when it cannot take the lock in 1.5 s. At startup, when the process in `owner` is gone, it takes the live runtime it runs under as the new owner and bumps `gen`; with no live runtime it prints `OWNER_STALE` on standard error and exits `2` |
| `qd seat hook <Event>` | Runs one hook: `SessionStart`, `PreInvocation`, `PostInvocation` or `Stop`. Reads the payload on standard input and prints the reply as JSON |
| `qd seat status` | Prints seat health as JSON: `up`, `down`, `unconfirmed` or `restarting`. While the waiter is `down` it also names the command that brings it back, in `recovery`: `qd seat arm --seat <seat id>`; otherwise `recovery` is `null` |
| `qd seat enqueue` | Publishes one message into `spool/`; the local bridge for `sfleet` and for tests |
| `qd seat grace` | Starts a planned restart window and bumps `gen`; `--clear` ends it |
| `qd seat flush` | Sends what waits in `queue/` to the local seat socket or the hosted store and leaves `outbox/` alone. It takes the same turn lock as every other delivery pass, so an item goes out once. Exits `1` while something still waits or the home store does not answer |
| `qd seat sync` | One pass against the home store: pulls new Captain messages into `spool/` and queues a `delivered` receipt for each one it adds, then sends what waits in `outbox/` and `queue/` under the same turn lock. Prints `pulled`, the ids it `spooled` and the send result as JSON. Exits `1` when the home store did not answer; an item the home store keeps for later is counted in `outbox.pending` and does not fail the pass. The `stronk-omp` wake extension runs it about once a second |
| `qd reply [--to id1,id2] <text>` | Saves a reply. `answers[]` holds the ids in `--to`, or the one unanswered Captain message offered in this turn. `--client-id` names the reply for a safe resend: 1 to 80 letters, digits or `-`, starting with a letter or digit, which is what the journal and both home stores all take. A reply holds at most 200000 characters and answers at most 64 messages. `--body-file` reads the words from a file and `--mermaid` refuses a broken or unsafe mermaid block. With the local seat socket or the hosted store it also takes `--quote <id>`, `--quote-text`, `--attach <path>` (up to 8) and `--require-target` |
| `qd read <ids>` | Marks messages read by hand, for runtimes without hooks, and sends the `read` receipts to the home store at once when one is set (`"flushed"` in the output) |
| `qd owed` | Lists Captain messages that still have no reply |
| `qd inbox [--tier A\|B\|C]` | Lists what still waits and sends what is queued. Tiers `B` and `C` also pull new Captain messages and queue their `delivered` receipts. A message the Captain forwarded carries `forwardedFrom` (`{seatId, messageId, from, at, textSha256}`), unchanged from the home store; the `PreInvocation` hook shows it too |
| `qd ack <mail-id>` | Marks one bot-to-bot mail handled in the hosted store |
| `qd card --title … --option … --option … --pick A …` | Asks the Captain a lettered question as a `card/1` card with the id `<seat>-<n>`. `--lane` names the lane the card is filed under inside its project; without it the lane is the seat id |
| `qd uplink run` | Sends each fleet's `fleet-1.json` to the hosted store and passes the Captain's signed answers to that fleet's `sfleet` socket. Each fleet's answers run in the order they arrived on that fleet's own thread, so a fleet whose socket hangs delays no other fleet. `QD_UPLINK_SERVER`, `QD_UPLINK_TOKEN_FILE`, `QD_MACHINE_UID`, `QD_UPLINK_STATE_DIR` and `SFLEET_HOME` stand in for its flags |
| `qd uplink status` | Prints the running uplink's last status; exits `1` when none runs |
| `qd uplink install` | Writes the per-user service file that keeps `qd uplink run` going, with mode `0600`: `~/.config/systemd/user/qd-uplink.service` on Linux, `~/Library/LaunchAgents/ai.stronk.qd-uplink.plist` on macOS. It takes the flags of `qd uplink run` and writes them out as whole paths. `--output-dir` names another folder and `--dry-run` prints the file and writes nothing. It never starts the service; `enable` in its output is the command that does |
| `qd contracts verify` | Checks the contract files against `SHA256SUMS` and their golden vectors |

A command exits `2` with one `qd: …` line when the words, the names or the home store refuse it. The home store's answer decides what happens to a queued item: a refusal of the item itself (HTTP 400 or 422, or the local codes `bad_request`, `quote`, `attachment`, `picture_refused`) moves it to `refused/`; `404`, `409`, `413` and the local `not_addressed`, `short_body`, `too_large` keep it for the next try; anything else, such as `401`, `403`, `429`, `5xx` or no answer, stops the send with everything kept.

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
uvx --with hypothesis==6.170.36 python3 -B -m unittest packages/qd-cli/tests/test_properties.py packages/qd-cli/tests/test_comp2_properties.py
python3 -B packages/qd-cli/tests/live_herdr_smoke.py --check
```

The first runs the unit tests and the fault suite (300 seeded trials per attack). The second runs the property tests, 120 examples each unless `QD_HYPOTHESIS_MAX_EXAMPLES` gives another whole number of 1 or more; without `hypothesis` they are skipped, and `QD_REQUIRE_HYPOTHESIS=1` turns that skip into a failure. The third is the offline self-test of the live harness. Its live mode, `--runtime agy` or `--runtime stronk-omp`, starts real agents in a scratch Herdr session and costs model calls. `--trials N` (a whole number of 1 or more, default 1) repeats the live run `N` times per runtime, each in a scratch Herdr session of its own, and prints one `trial_result` line per trial and one `runtime_summary` line per runtime. The harness never types into a pane, so the composer draft it expects is the empty one; it compares the whole draft, every line, byte for byte, at each capture. For `stronk-omp` it reads the composer text through a read-only probe extension (`omp-quarterdeck/test/draft-probe.ts`), and for `agy` it reads the text from the pane capture. Every capture is kept as evidence.

`bin/qd` never writes bytecode, so running it leaves no `__pycache__` in the checkout.

The TLA+ model of this protocol is in `formal/`, with a table from each model action to the function here that implements it.
