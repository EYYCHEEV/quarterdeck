# V2 verification: agent fuzzer, minimizer and the 11 user stories

This folder checks the Quarterdeck V2 contract from the outside.
It holds a fixed-seed adversarial fuzzer, a minimizer that turns a failure into a small regression test, and the 11 Captain user stories as runnable checks.
The core is plain Python 3.11 standard library. Only the optional browser path needs Node and Playwright.

## Quick start

Run everything against the built-in reference contract, from the repository root:

```sh
python3 -B -m unittest discover -s tests/v2_verification -p 'test_*.py' -v
```

Run the fuzzer or the stories alone, from `tests/v2_verification`:

```sh
python3 -B agent_fuzzer.py
python3 -B user_stories.py --mode local
```

`agent_fuzzer.py` exits 0 when no case fails and 1 when any case fails.
`user_stories.py` prints one JSON receipt per story and exits 0 only when all chosen stories pass.

## What is here

| File | What it does |
|---|---|
| `verification_contract.py` | Shared types, constants, digests and header checks. `SystemUnderTest` is the interface every target implements: `reset`, `apply`, `observe`, `close`. |
| `fuzz_corpus.json` | Seed `20261210` and 54 seed cases in five classes: spoofed actor, flood and race, stale replay, malformed input, prompt injection. Ids that differ per stack are written as tokens such as `$ledger:main`, `$machine:side`, `$card:main:a43` and `$session:main`, which the oracle fills from what it observes. `$wake:bot-a` is the wake line for everything that seat was sent and has not taken yet, counted from the steps the target accepted. |
| `agent_fuzzer.py` | Loads the corpus, makes 500 seeded mutations, runs every case, minimizes each failure and writes a regression test. |
| `oracle.py` | The judge. It replays each step, decides whether the step should have been refused, and checks the invariants after every step. |
| `reference_target.py` | An in-process model of the contract. It can plant three known bugs so that the fuzzer can prove it catches them. |
| `user_stories.py` | Stories 1 to 11, their required checks, receipts and evidence files. |
| `wire_target.py`, `wire_map.json` | Drives a real stack in the Stage 4A home-v2 dialect: HTTP routes, the Captain cookie and CSRF word, bot bearer tokens, and a control plane for the steps no remote client can perform. |
| `reference_server.py`, `reference_pages.py`, `reference_app.mjs`, `reference_qd.py` | Serve the reference model over real transports on `localhost`, with a small client app on the same routes as the real one, so the wire and browser paths are tested without a deployment. |
| `browser_surface.py`, `browser_probe.mjs`, `ui_contract.json` | The browser path: a Playwright probe that performs the `ui` steps on real screens. |
| `real_target.py`, `real_local.py`, `real_hosted.py`, `real_fleet.py` | Launch the real Stage 4A stack from this checkout: real `qd-local` or the real hosted `qd-web`, the built app and a real sfleet. See "Running the real Stage 4A stack". |
| `regressions/` | Minimized reproducers the fuzzer wrote. Each is a JSON file and a test that replays it. |

## Targets

Both tools take a target. The default is the reference contract.

| Target | Meaning |
|---|---|
| `reference` | The in-process model with no bugs. |
| `reference:<bug,...>` | The model with planted bugs: `accept_unsigned_card_resolve`, `leak_hold_token`, `html_proof_scripts`. |
| `wire:<config.json>` | A real deployment described by a wire config file. |
| `real:local`, `real:hosted` | The real Stage 4A stack, started and reset by the suite. Add `:chromium` or `:webkit` to perform the `ui` steps in that browser. |

The fuzzer reads `--target` or the `V2_TARGET` environment variable. The regression tests read `V2_TARGET` too, so the same reproducers run against any target:

```sh
V2_TARGET=wire:/path/outside/the/repo/wire-config.json python3 -B -m unittest discover -s tests/v2_verification -p 'test_regression_*.py'
```

## Invariants

The oracle reports a finding as `invariant:rule`. The invariants are:

`no_crash`, `no_server_error`, `no_silent_accept`, `no_secret_leak`, `html_inert`, `render_inert`, `wake_count_only`, `digest_consistent`, `ledger_honesty`, `no_duplicate_delivery`, `single_waiter`, `no_lost_message`, `receipts_monotonic`, `receipts_honest`, `owed_honest`, `no_duplicate_apply`, `one_way_guard`, `send_rate` and `expectation`.

`no_silent_accept` is the main one. For every step the oracle works out, from public state alone, whether the request is forged, stale, malformed or outside the caller's realm. If it is, the target must refuse it, and no decision, message or pending command may appear because of it.

`send_rate` holds a home to its send limit. A hosted home takes 10 chat sends a minute from one session and answers 429 `rate` after that; a local home has no limit. `exceeded` means more than 10 sends were accepted inside 60 seconds. `premature` means a send was answered 429 before the limit was reached. The oracle reads the clock before and after a step, not during it, so it reports only what those two readings prove.

## Minimizer and regressions

When a case fails, the minimizer shrinks it with delta debugging and then shrinks each remaining request field by field.
A candidate is kept only if it still fails with the same signature on the target and is clean on the reference contract. This keeps a reproducer from passing for the wrong reason, and means it passes once the bug is fixed.
The result is written to `regressions/<slug>.json` and `regressions/test_regression_<slug>.py`. The slug is the signature plus a digest of the steps, so the same failure always gets the same file name.
A failure that depends on timing may not fail again. The minimizer then tries the next smallest failing cases, five at most, and a signature that never fails again is listed under `not_reproduced` in the summary with no reproducer. `--report <file>` writes every failing case before minimizing starts.

An `expect` block is checked only while every step of the case so far was performed. After one `unsupported` step the case has lost its premise, so later expectations are not findings. The invariants are still checked on every step.

Each reproducer names where it was found in `found_on`. Those with `reference:<bug>` come from the three planted bugs. Those with `real:local`, `real:hosted` or both, joined by a comma, are product findings from a run on the real stack. On the real stack each failing corpus case gets its own reproducer for each signature, because two cases can break the same rule in different ways. A real run adds its name to a reproducer that is already there and leaves a planted one as it is. To write the planted ones again, run this in `tests/v2_verification` for each bug. Each run exits 1 because it finds the bug:

```sh
python3 -B agent_fuzzer.py --target reference:accept_unsigned_card_resolve
python3 -B agent_fuzzer.py --target reference:leak_hold_token
python3 -B agent_fuzzer.py --target reference:html_proof_scripts
```

`test_fuzzer_selfcheck.py` regenerates the planted ones into a temporary folder and compares them byte for byte with the committed files.
`test_real_target.py` replays each product finding on the stack it was found on. A finding that is still open must reproduce, so the test fails on the day it stops. When its defect is fixed, add `fixed` to its `found_on` and keep the stack names, for example `fixed,real:local`: it stays as a regression test, and from then on the test fails if it comes back on that stack.
The regression tests replay every reproducer on whichever target `V2_TARGET` names, so a finding from one real stack is also tried on the other, and every one holds on both. Two reproducers were widened by hand for that and renamed for their new steps. `expectation_seat_reply_c148a6cb` takes 400 or 413 for an oversized seat reply, as its corpus step does: qd-local answers 400 `bad_request`, because over `seat.sock` the word `too_large` tells the seat to try again later. `expectation_seat_reply_c62eeb2c` takes 401 or 403 for a reply with no credential: the hosted home answers 401 `credential` and the local home 403.

## User stories

```sh
python3 -B user_stories.py --mode local
python3 -B user_stories.py --mode local --story 9 --evidence-dir /tmp/story-evidence
python3 -B user_stories.py --mode hosted --config /path/outside/the/repo/wire-config.json
python3 -B user_stories.py --mode hosted --base-url https://example.test --credentials-file /path/outside/the/repo/credentials.json --socket /run/fleet/s.sock --qd qd
python3 -B user_stories.py --real --mode local --browser chromium
python3 -B user_stories.py --real --mode hosted --browser webkit --story 9
```

`--mode local` with no address runs the reference contract in local mode. `--mode hosted` needs `--config`, `--base-url` or `--real`.

Each receipt holds `story_id`, `name`, `status`, `checks_passed`, `checks_total`, `failed_checks`, `missing_checks`, `invariant_findings`, `unsupported_ops`, `evidence_paths`, `elapsed_ms`, `mode` and `target`.
The evidence file holds every step, reply, check and finding of the story. Hold tokens are replaced with `[redacted]` before it is written.

Status rules:

- `fail`: the story raised an error, the oracle reported a finding, or a required check failed or never ran.
- `blocked`: the target could not perform one or more steps (`unsupported_ops` is above zero). A blocked story is never counted as a pass.
- `pass`: every required check ran and held, with no findings and no unsupported steps.

## Running the real Stage 4A stack

`--real` and the `real:` targets start the product from this checkout, reset it before every case and stop it at the end. No product file is changed or patched.

It needs two things:

- The built app in `apps/quarterdeck/dist`. From `apps/quarterdeck`: `npm ci --ignore-scripts`, then `npm run build`.
- A checkout of the accepted sfleet. `V3_SFLEET_CHECKOUT` names it. Without the variable the suite looks for `sfleet/verify-sfleet-3e2efca` beside the folder that holds this checkout.

```sh
python3 -B agent_fuzzer.py --target real:local
python3 -B agent_fuzzer.py --target real:hosted
V2_TARGET=real:hosted python3 -B -m unittest discover -s tests/v2_verification -p 'test_regression_*.py'
```

What is real and what stands in:

| Part | `real:local` | `real:hosted` |
|---|---|---|
| Home | The real `qd-local serve` process with its own store, session and `seat.sock` | The real `qd-web`, put together by `deploy/server_lane.assemble_qd_web` and served by its own `PrivateServer` |
| App | The built app, served by the home | The built app, served by the home |
| Fleet | Two real sfleet writers, `main` and `side`, started with `sfleet up --no-herdr` | The same, with the home's composite (ML-DSA-87 with ECDSA P-384) command key pinned |
| Decisions | `qd-local` calls the fleet socket as the `web` peer | The home signs each command; sfleet checks the signature |
| Mail | None | The real `CaptainMailbox` over the product's `FakeStalwart` |
| Sign-in | The real bootstrap and session cookie | A stand-in gate with two sessions, because the real approval gate refuses a plain `http://127.0.0.1` origin |
| Machine link | None: a local home is one machine. "Offline" stops one fleet's writer and hides its projection | The real `qd uplink` (`qd_cli.uplink.Uplink` over `HttpUplinkServer`), one per machine, each in its own thread: it holds the command stream, pushes snapshots and heartbeats, checks each command against the pinned key, calls the sfleet socket, posts receipts and uploads a proof when a `fetch_proof` command asks for it |
| Seats | Registered on the real `seat.sock`, each with the token its first `register` returned; replies, receipts and uploads go through it | Enrolled with real bot credentials; replies arrive as mail, receipts and uploads use the `/bot` routes |
| Seat runtime | `real_seat.py` runs the real seat commands from this checkout against the home's `seat.sock`: `omp-quarterdeck/lock-holder.py` holds `waiter.lock`, `qd seat sync` fetches and sends receipts, `qd seat arm` prints the wake line, and `qd seat hook` runs `SessionStart`, `PreInvocation`, `PostInvocation` and `Stop` | The same commands against the hosted home: `QD_HOME_URL` with the seat's bot token, and the seat's mailbox over a loopback HTTP front to the product's `FakeStalwart` |

`MachineLinks` runs the real uplink with the stack's clock, so `clock_advance` makes its heartbeat due. Two parts still stand in. A recorder sits between the uplink and the home: it passes every call on unchanged and notes each command, fence and accepted snapshot, which is what `uplink_capture` and `observe()` read. A `silent` machine is a stopped uplink plus one idle command stream that only records, because a hung `qd uplink run` cannot be made in-process; `connected` after `silent` or `offline` starts a fresh uplink with a new session.

The seat runtime is a script made of real product commands. It is not an agent in a Herdr pane, and these are its limits:

- `waiter_arm` starts one lock holder that stays, because the real `qd seat arm` exits as soon as it has printed a wake line. `waiter_wake` hands the lock to one real `qd seat arm` for a moment and reports the line it printed. When that waiter prints nothing and `qd seat status` counts nothing pending, the step reports `qd: 0 new (0 urgent)`; the real waiter prints no line then. When it prints nothing while something is pending the step answers 409 `no_wake`, and when the lock is no longer one private plain file it answers 409 `lock_unsafe`.
- `runtime_turn` runs the hooks the way the `agy` hook pack does and writes the offered rows to a transcript file. No model reads them. `read` and `done` are what the seat journal records.
- A draft is text the script holds. `pty_writes` is always 0, because there is no terminal. The three draft and terminal checks of story 10 prove the script, not a pane.
- A seat health alert comes from `qd seat status`: `waiter_down` with the `recovery` command it names.
- `watchdog_tick` runs the real `sfleet up <fleet> --tick` against the seat folder of that fleet's commander, named in `SFLEET_COMMANDER_SEAT_DIR`, with `SFLEET_WAITER_DOWN_DEBOUNCE_SECONDS=0` so one tick is enough to report a let-go lock. It ticks until the projection shows what the tick saw, five times at most. That is what puts `waiterDown` on the commander's chat row and on its ledger; no other step runs the watchdog, so the fleet reports `unconfirmed` until this step.
- On the hosted home a refused bot mail gets no answer on the wire: the home leaves it out of the thread. `seat_reply` then asks the product's own rule, `cards.bot_chat_refusal`, why, and reports 413 `too_large` or 400 `bad_request`; any other missing mail is 403 `forbidden`.

The Captain's client reads a file through the realm that holds it. The wire client does the same: it remembers the realm of each file from the step that stored it (`seat:<id>` for a seat's upload, `fleet:<ledger>` for a fetched proof or a machine's upload) and names it on `media_get`, on the attachment look-up and in the browser probe. A verified download also asks for `download=1`, because an HTML file shown inline is served with its refresh tags renamed.

What the real stacks cannot stage, and where they differ from the reference contract:

- Local mode is one machine: it has no machine link and no snapshot push, so story 7 is `blocked` there. `qd-local` and sfleet read the host clock, so a story run waits real seconds for `clock_advance`, 120 at most, and the fuzzer gets `unsupported`.
- The hosted home takes 10 chat sends a minute from one session and answers 429 `rate` after that. The local home has no limit. The reference contract does the same in each mode, and the oracle checks it as `send_rate`. Story 10 sends at that pace: after a `rate` answer it moves the home's clock one minute and sends again. The corpus cases `flood-256-urgent-retransmits` and `flood-cold-seat-then-arm` send in one burst. Every send of the burst must be answered `sent` or 429 `rate`, and the wake line must count exactly the messages and notices that were accepted.
- sfleet's `hold_resolve` socket verb takes a decision word such as `resume` or `approve` and the hold token. It answers `ok`, refuses a word it does not know with `hold_resolve_rejected`, and records no channel and no request key for the decision. The reference contract does the same, except that it records the channel. A decision with no channel is judged at the call: it must follow a `hold_resolve` the oracle allows in the same step, and it may not close a one-way hold.

A step the stack cannot perform is never faked.

The browser and the wire client sign in as two Captain sessions. A home keeps only the newest eight CSRF words of a session, so one shared session would make the suite's own reads spend the page's word.
`test_real_target.py` runs all 11 stories on both homes in Chromium and WebKit when the two needs above are met, and names every story as passing or blocked. All 11 pass on the hosted home. On the local home 10 pass and story 7 is blocked, because it needs two machines. It also runs `real_local.py --self-check`, which answers the `needs_human` card `a43` and the `revise_plan` option of `a42` with a "More input" note and reads both notes back from the `hold_resolved` and `plan_revision_requested` events in the fleet's `ledger.db`.

## Running against a real deployment

A wire config is a JSON file. Keep it outside the repository with mode `0600`, because it holds credentials.

```json
{
  "format": "v2-wire-config/1",
  "name": "staging",
  "base_url": "https://example.test",
  "credentials_file": "credentials.json",
  "socket": "/run/fleet/s.sock",
  "unix_peer": "seat",
  "qd": ["qd"],
  "settle_seconds": 0.2
}
```

The credentials file maps each actor to `{"cookie": "name=value"}` or `{"bearer": "token"}`. The actors are `captain`, the seats `bot-a`, `bot-b` and `bot-c`, and one `machine:<machineUid>` per machine.
Add a `control_token` field when the target offers the HTTP control plane described below, and `qd_env` for extra environment variables of the `qd` command.
`python3 -B reference_server.py` starts the reference server, prints the path of a ready-made config, and serves until interrupted.

### The wire dialect

`wire_map.json` (format `v2-wire-map/2`) says how each step reaches the target. `WireTarget` tries, in this order: the browser probe for `ui`, the control plane, the HTTP route, the Unix socket, the `qd` command. A step that none of them can perform is `unsupported`.

| Step | Route | Caller |
|---|---|---|
| `meta` | `GET /captain/api/meta` | Captain |
| `fleets` | `GET /captain/fleets` | Captain |
| `chats` | `GET /captain/api/chats` | Captain |
| `chat_read` | `GET /captain/api/chat/{seat}`, every page | Captain |
| `chat_send` | `POST /captain/api/chat/{seat}/send` | Captain |
| `chat_forward` | `POST /captain/api/chat/{to_seat}/forward` | Captain |
| `web_answer` | `POST /captain/cards/{card_id}/answer` | Captain |
| `web_rank` | `POST /captain/asks/{ask_key}/rank` | Captain |
| `web_fetch_proof` | `POST /captain/asks/{ask_key}/fetch-proof` | Captain |
| `settings_get`, `settings_put` | `GET` and `PUT /captain/api/preferences` | Captain |
| `media_get` | `GET /captain/media/{sha256}`, with `Range`, and with `?realm=` when an earlier step stored the file for a seat or a fleet | Captain |
| `captain_upload` | `POST /captain/media`, raw bytes | Captain |
| `media_put` | `POST /bot/media`, raw bytes, `?ledger_id=` for a machine | A seat or a machine |
| `media_probe` | `HEAD /bot/media/{sha256}` | A seat or a machine |
| `snapshot_push` | `POST /bot/fleet/snapshot` | A machine |

Steps use one set of field names and the map turns them into the wire names. A `chat_send` step has `seat`, `client_id`, `text` and optionally `quote` and `attachments` (a list of sha256); the wire body has `clientId`, `quote.id` or `quote.cardId`, and attachment objects with `sha256`, `mime`, `size` and `name`. A `chat_forward` step has `to_seat`, `from_seat`, `msg_id` and `client_id`. A `web_answer` step has `card_id`, `rev`, `offer_hash`, `option_key`, `note` and `request_key`; the wire body has `offerHash`, `pick` and `requestKey`. A field the map does not know is sent as it is, so a mutated request reaches the target unchanged.
Card ids and ask keys keep their colons in the path, because the homes match the raw path.

Every Captain write sends `Origin`, `Sec-Fetch-Site: same-origin` and a CSRF word. `WireTarget` reads the first word from `GET /captain/api/meta`, then keeps the word each JSON reply carries. The word goes in the JSON body as `csrf`, or in the `X-Csrf-Token` header for a raw upload. A step never names a CSRF word itself.

A reply becomes a status, a code and a body:

- An error body `{"error": word}` gives the code, and the HTTP status stays.
- An answer or rank reply gives its `answerState` as the code. A snapshot reply gives its `outcome`. The map's `word_status` table turns the word into a status, so `unknown` is 202, `superseded`, `already_resolved`, `mismatch` and `claimed_twice` are 409, `expired` and `voided` are 410 and `rejected` is 403.
- Other replies get the code named in the map: `meta`, `fleets`, `chats`, `thread`, `sent`, `settings`, `stored`, `held`.
- The body is the wire body with `id` also given as `msg_id`, `currentRev` as `current_rev`, `size` as `bytes` and `preferences.theme` as `theme`.

A `media_probe` answer has no body. It is 200 when a realm of the caller holds the file and 404 otherwise, whether the file is absent or held by another realm. Its refusal code is `http_` plus the status.
A forwarded message carries its origin in `forwardedFrom`: `seatId`, `messageId`, `from`, `at` and `textSha256`. The home writes it; a client cannot.
A seat's realm is `seat:<seat>`, a fleet's is `fleet:<ledgerId>`, and the Captain's uploads live in `captain`. The Captain reads any file some realm holds. The Captain may attach a file that `captain` holds, a proof that the realm of a fleet the home knows holds, and, in a forward, a file that the realm of the source seat holds. A file that only another seat holds is refused with 422 `attachment` on both homes. Sending or forwarding a message with an attachment grants the file to the destination seat.

### The control plane

The control steps change things a remote client cannot change: the clock, a machine link, a waiter process, the fleet watchdog, files in a spool, a card revision, a captured uplink command. They are `uplink_capture`, `waiter_arm`, `waiter_kill`, `waiter_wake`, `runtime_turn`, `seat_spool_drop`, `fs_symlink`, `spool_drop`, `card_rotate`, `clock_advance`, `watchdog_tick`, `machine_link`, and `ui` when no browser is given.

`WireTarget(config, control=...)` takes any object with `reset(seed)`, `apply(op)`, `observe()` and `close()`. `apply` returns `None` for a step it does not own, so the step goes on to its HTTP route. A real stack supplies its own control plane; it may also own `sock_call`, `seat_reply`, `media_put` and `media_probe` when the stack has no route for them.
With `control_token` in the config and no `control` argument, the steps go to `POST /__verify/op`, with `/__verify/reset` and `/__verify/observe`. Only the reference server offers these routes.

`observe()` returns `clock`, `snapshots` (the `fleet/1` document the home holds for each ledger) and `local`: per seat `holders`, `spool`, `pty_writes` and `health`; `pending` commands; `hold_tokens` and `secrets`; machine `sessions`; and `decisions`, one row for each hold resolution with `ledgerId`, `askId`, `door`, `by` and `requestKey`. sfleet records neither a channel nor a request key for a `hold_resolve`, so `by` and `requestKey` are empty in that row.
The oracle reads open dockets from the wire cards, and who resolved what from `decisions`.

The stories and corpus assume the scenario fixture that `reset` installs: two machines, fleet `main` on the first and `side` on the second, asks `a42` (one-way, with a proof) and `a43` on `main`, ask `a42` on `side`, and seats `bot-a`, `bot-b` and `bot-c`. Ledger ids, machine ids and card ids are read from the target.
Without a control plane every control step is `unsupported`, so the stories that need one report `blocked`.

## Browser path

`--browser chromium` or `--browser webkit` makes `user_stories.py` perform the `ui` steps of stories 1, 2, 4, 5, 6, 8, 9 and 11 in a real browser. The probe measures the rendered page: column count, touch target size, note field font size, change bar width, iframe attributes, the Web Crypto digest of a download, what a copy control put on the clipboard, and whether a proof ran a script or called out.

`ui_contract.json` names the routes, selectors and attributes the probe uses. It is written against the real app (Component 6). Change that file, not the probe, when the app's markup differs.
The app is one page on the routes `/queue`, `/queue/{card id}`, `/projects`, `/chat/{seat}` and `/settings`. A card id is percent-encoded in the route.
The docket is `docket-detail` with `data-card-id` and `data-rev`. Its controls are `docket-option-A` to `docket-option-D` (`aria-pressed` when chosen), `docket-submit` (`data-armed` while a one-way choice is armed) and `docket-more-input`. `docket-refusal`, `docket-notice`, `docket-armed` and `docket-resolved` carry the refusal, the conflict note, the one-way warning and the outcome. Each `what-changed` line has `data-changed`.
The chat is `chat` with `msg-row` rows (`data-id`, `data-sender`), `receipt`, `quote-ref`, `attachment-image`, `attachment-file`, `sender-like`, the row tools `msg-action-reply`, `msg-action-copy`, `msg-action-forward` and `msg-action-select`, the selection bar `bulk-count`, `bulk-copy`, `bulk-forward` and `bulk-clear`, the alert `seat-health` with `copy-recovery-command` inside it while the seat's waiter is down, and `composer-input` with `composer-send`. The theme controls are `open-settings` and `theme-option-light`, `theme-option-dark` and `theme-option-system`.

The `ui` steps are `open_docket`, `leave_docket`, `enter_docket`, `type_draft`, `choose`, `tap_primary`, `refresh`, `idle`, `hold_reads`, `scroll`, `open_chat`, `select_messages`, `copy_selection`, `copy_recovery`, `theme_controls`, `open_proof` and `verify_download`.
`open_docket` loads the page afresh. `leave_docket` and `enter_docket` move inside the app, which is what marks a revision as viewed. `refresh` waits for the page to show a change the home made; it never reloads. `idle` waits real seconds, for the 5 second one-way window.

Story 9 opens the one-way docket, leaves and comes back, so the revision is viewed and no line carries a change bar. It types a note, picks A and taps once to arm. `hold_reads` then parks the page's own reads of `/captain/fleets`, the card moves to a new revision, and the second tap sends the old one. The home answers 409 `hold_superseded`. The probe lets the reads go and checks the replacement card: the new revision, a 2 px bar on its lines, no choice, no arming, and the note still in `docket-more-input`.
A change bar is the left border of a line whose `data-changed` is `true`. The app marks every line of a revision newer than the one last viewed.

Story 8 runs at three sizes: 1440x900, 768x1024 and 390x844. At each size the probe opens every view in `main_views` and counts theme controls outside Settings. A control counts when its `data-testid` matches `theme_control.testids`, or when it is a button, switch or checkbox whose accessible name matches `theme_control.name`. A header button with only an `aria-label` is found this way. The probe then opens Settings with `open-settings` and reads the theme options.

Story 11 uploads a proof whose script sets `window.__pwned`, marks the page with `data-pwned`, calls another host and carries a meta refresh. A seat attaches it to a chat message, and the probe opens it from that message, as the Captain would. The probe counts a dialog, either mark, every request and navigation of the proof frame after its first load, and a page that left the chat. A request that the proof's own policy blocked is not counted. While the proof is open the probe aborts every request the frame makes to another origin, so a proof that calls out is counted and reaches nobody. It also reads the app page's `Content-Security-Policy`: frames must be limited to `'self'` by `frame-src`, or by `child-src` or `default-src` when `frame-src` is absent.

Story 5 kills the waiter of `bot-a`, the commander of fleet `main`, lets the fleet watchdog tick, opens that chat afresh and clicks `copy-recovery-command` on the "Waiter down" alert. The clipboard must hold exactly the command `qd seat status` names, `qd seat arm --seat bot-a`, and the button must then read "Copied". The probe replaces `navigator.clipboard.writeText` with a recorder before the page loads, so it reads what the page wrote in either browser.

Story 6 picks an option while the machine is online and only then takes it offline, so a disabled primary action is the offline guard at work and not an empty choice.

The probe finds Playwright in `apps/quarterdeck/node_modules` or `apps/web/node_modules` after `npm ci --ignore-scripts`, or at the `package.json` named by `QD_PLAYWRIGHT`. `QD_CHROME` names the Chromium binary, `QD_WEBKIT` the WebKit binary and `QD_NODE` the Node binary. Without a binary name Playwright looks in `PLAYWRIGHT_BROWSERS_PATH`. Never run `npx playwright install`.
When Playwright or the browser is missing, each `ui` step is `unsupported` and the story is `blocked`.

`test_browser_surface.py` always tests the probe protocol and the reference app shell. Its real-browser tests run once per engine. The Chromium tests run when Playwright can be found. The WebKit tests also need `QD_WEBKIT` or a `PLAYWRIGHT_BROWSERS_PATH` folder.
The reference server can plant three page faults for these tests: `header_theme_toggle`, `offline_submit_enabled` and `unsandboxed_proof`. Each one must fail its story in the browser.
The reference app is a stand-in with the real app's routes, test ids and wire calls. It proves the probe and the stories; `test_real_target.py` runs the same probe on the real app.

## Limits

- The reference signer uses keyed HMAC-SHA256 where production uses the RFC 10073 composite of ML-DSA-87 and ECDSA P-384. The fuzzer treats a signature as opaque bytes, so forged, stripped and replayed envelopes are tested the same way.
- The reference server and app are a stand-in. Passing against them proves the suite, not a deployment. Only a run against a real target with `real:` or `wire:` proves that target.
- The oracle judges from public state plus what the control plane shows. A target with no control plane gets fewer local checks.

## Checks for this folder

```sh
python3 -B tools/ci/no-comments
python3 -B tools/ci/file-kinds
uvx ruff==0.17.6 check tests/v2_verification
uvx ruff==0.17.6 format --check tests/v2_verification
MYPYPATH=tests/v2_verification uvx mypy==2.4.1 --strict tests/v2_verification
uvx vulture==2.16 tests/v2_verification --min-confidence 60
```

The folder has its own `ruff.toml`. Its modules import each other by plain name, so mypy needs `tests/v2_verification` on its path: set `MYPYPATH` as above, or add the folder to `mypy_path` in the root config.
