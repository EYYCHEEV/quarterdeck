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
| `fuzz_corpus.json` | Seed `20261210` and 54 seed cases in five classes: spoofed actor, flood and race, stale replay, malformed input, prompt injection. |
| `agent_fuzzer.py` | Loads the corpus, makes 500 seeded mutations, runs every case, minimizes each failure and writes a regression test. |
| `oracle.py` | The judge. It replays each step, decides whether the step should have been refused, and checks the invariants after every step. |
| `reference_target.py` | An in-process model of the contract. It can plant three known bugs so that the fuzzer can prove it catches them. |
| `user_stories.py` | Stories 1 to 11, their required checks, receipts and evidence files. |
| `wire_target.py`, `wire_map.json` | Drives a real deployment over HTTP, the fleet writer Unix socket, the `qd` command and a browser. |
| `reference_server.py`, `reference_pages.py`, `reference_qd.py` | Serve the reference model over real transports on `localhost`, so the wire path is tested without a deployment. |
| `browser_surface.py`, `browser_probe.mjs`, `ui_contract.json` | The browser path: a Playwright probe that performs the `ui` steps on real screens. |
| `regressions/` | Minimized reproducers the fuzzer wrote. Each is a JSON file and a test that replays it. |

## Targets

Both tools take a target. The default is the reference contract.

| Target | Meaning |
|---|---|
| `reference` | The in-process model with no bugs. |
| `reference:<bug,...>` | The model with planted bugs: `accept_unsigned_card_resolve`, `leak_hold_token`, `html_proof_scripts`. |
| `wire:<config.json>` | A real deployment described by a wire config file. |

The fuzzer reads `--target` or the `V2_TARGET` environment variable. The regression tests read `V2_TARGET` too, so the same reproducers run against any target:

```sh
V2_TARGET=wire:/path/outside/the/repo/wire-config.json python3 -B -m unittest discover -s tests/v2_verification -p 'test_regression_*.py'
```

## Invariants

The oracle reports a finding as `invariant:rule`. The invariants are:

`no_crash`, `no_server_error`, `no_silent_accept`, `no_secret_leak`, `html_inert`, `render_inert`, `wake_count_only`, `digest_consistent`, `ledger_honesty`, `no_duplicate_delivery`, `single_waiter`, `no_lost_message`, `receipts_monotonic`, `receipts_honest`, `owed_honest`, `no_duplicate_apply`, `one_way_guard` and `expectation`.

`no_silent_accept` is the main one. For every step the oracle works out, from public state alone, whether the request is forged, stale, malformed or cross-realm. If it is, the target must refuse it, and no decision, message or pending command may appear because of it.

## Minimizer and regressions

When a case fails, the minimizer shrinks it with delta debugging and then shrinks each remaining request field by field.
A candidate is kept only if it still fails with the same signature on the target and is clean on the reference contract. This keeps a reproducer from passing for the wrong reason, and means it passes once the bug is fixed.
The result is written to `regressions/<slug>.json` and `regressions/test_regression_<slug>.py`. The slug is the signature plus a digest of the steps, so the same failure always gets the same file name.

The committed reproducers come from the three planted bugs. To write them again, run this in `tests/v2_verification` for each bug. Each run exits 1 because it finds the bug:

```sh
python3 -B agent_fuzzer.py --target reference:accept_unsigned_card_resolve
python3 -B agent_fuzzer.py --target reference:leak_hold_token
python3 -B agent_fuzzer.py --target reference:html_proof_scripts
```

`test_fuzzer_selfcheck.py` regenerates them into a temporary folder and compares them byte for byte with the committed files.

## User stories

```sh
python3 -B user_stories.py --mode local
python3 -B user_stories.py --mode local --story 9 --evidence-dir /tmp/story-evidence
python3 -B user_stories.py --mode hosted --config /path/outside/the/repo/wire-config.json
python3 -B user_stories.py --mode hosted --base-url https://example.test --credentials-file /path/outside/the/repo/credentials.json --socket /run/fleet/s.sock --qd qd
```

`--mode local` with no address runs the reference contract in local mode. `--mode hosted` needs `--config` or `--base-url`.

Each receipt holds `story_id`, `name`, `status`, `checks_passed`, `checks_total`, `failed_checks`, `missing_checks`, `invariant_findings`, `unsupported_ops`, `evidence_paths`, `elapsed_ms`, `mode` and `target`.
The evidence file holds every step, reply, check and finding of the story. Hold tokens are replaced with `[redacted]` before it is written.

Status rules:

- `fail`: the story raised an error, the oracle reported a finding, or a required check failed or never ran.
- `blocked`: the target could not perform one or more steps (`unsupported_ops` is above zero). A blocked story is never counted as a pass.
- `pass`: every required check ran and held, with no findings and no unsupported steps.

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

The credentials file maps each actor to `{"cookie": "name=value"}` or `{"bearer": "token"}`. The actors are `captain`, the seats `seat_bot-a`, `seat_bot-b`, `seat_bot-c`, and the machines `machine:devbox-s1` and `machine:m3-max`.
Add a `control_token` field when the target offers the control plane described below, and `qd_env` for extra environment variables of the `qd` command.
`python3 -B reference_server.py` starts the reference server, prints the path of a ready-made config, and serves until interrupted.

`wire_map.json` says how each step reaches the target:

| Kind | Steps | Transport |
|---|---|---|
| `http` | `meta`, `fleets`, `chat_read`, `chat_send`, `chat_forward`, `web_answer`, `web_rank`, `settings_get`, `settings_put`, `media_get`, `media_probe`, `media_put`, `snapshot_push`, `uplink_capture` | The production routes named in the map |
| `unix` | `sock_call` | One JSON line on the fleet writer socket |
| `cli` | `seat_reply` | The `qd reply` command |
| `browser` | `ui` | The Playwright probe, when `--browser` is given |
| `control` | `waiter_arm`, `waiter_kill`, `waiter_wake`, `runtime_turn`, `seat_spool_drop`, `fs_symlink`, `spool_drop`, `card_rotate`, `clock_advance`, `machine_link`, and `ui` when no browser is given | `POST /__verify/op` with the `control_token` |

A route's `params` entry maps a name in its path to the step field that fills it, so `/captain/api/chat/{seat_id}/send` takes the `seat` of a `chat_send` step.
The routes that differ by caller are separate steps:

| Step | Route | Who |
|---|---|---|
| `settings_get`, `settings_put` | `GET` and `PUT /captain/api/preferences` | Captain |
| `web_rank` | `POST /captain/asks/{ask_id}/rank`, where the id is `ledger:epoch:ask` | Captain |
| `chat_read`, `chat_send`, `chat_forward` | `GET /captain/api/chat/{seat_id}`, `POST .../send`, `POST .../forward` | Captain |
| `media_get` | `GET /captain/media/{sha256}`, with `Range` | Captain |
| `media_probe` | `HEAD /bot/media/{sha256}` | A seat |

A `media_probe` answer has no body. It is 200 when the seat's own realm holds the file and 404 otherwise, whether the file is absent or held by another realm. Its code is `http_` plus the status.
A forwarded message carries its origin in `forwardedFrom`.

The control steps change things a remote client cannot change: the clock, a machine link, a waiter process, files in a spool. A deployment under test has to offer the `/__verify` control plane for them, together with `/__verify/reset` and `/__verify/observe`. It must never be enabled in production.
The stories and corpus assume the scenario fixture that `reset` installs: machines `devbox-s1` and `m3-max`, fleets `main` and `side`, asks `a42` and `a43`, and seats `seat_bot-a`, `seat_bot-b` and `seat_bot-c`.
Without a control token every control step is `unsupported`, so the stories that need one report `blocked`.

## Browser path

`--browser chromium` or `--browser webkit` makes `user_stories.py` perform the `ui` steps of stories 1, 2, 4, 6, 8, 9 and 11 in a real browser. The probe measures the rendered page: column count, touch target size, composer font size, change bar width, iframe attributes, the Web Crypto digest of a download, and whether a proof ran a script or called out.

`ui_contract.json` names the routes, selectors and attributes the probe uses. Change that file, not the probe, when the app's markup differs.
The docket controls are `docket-option-A` to `docket-option-D`, `docket-submit` and `docket-more-input`. The chat controls are `msg-row`, `msg-action-reply`, `msg-action-copy`, `msg-action-forward`, `msg-action-select`, `bulk-copy`, `bulk-forward`, `bulk-clear`, `unread-pill`, `composer-input` and `composer-send`. The theme controls are `open-settings` and `theme-option-light`, `theme-option-dark` and `theme-option-system`.

Story 8 runs at three sizes: 1440x900, 768x1024 and 390x844. At each size the probe opens every view in `main_views` and counts theme controls outside Settings. A control counts when its `data-testid` matches `theme_control.testids`, or when it is a button, switch or checkbox whose accessible name matches `theme_control.name`. A header button with only an `aria-label` is found this way. The probe then opens Settings with `open-settings` and reads the theme options.

Story 11 uploads a proof whose script sets `window.__pwned`, marks the page with `data-pwned`, calls another host and carries a meta refresh. The probe counts a dialog, either mark, every request and navigation of the proof frame after its first load, and a page that left the proof screen. A request that the proof's own policy blocked is not counted. While the proof is open the probe aborts every request the frame makes to another origin, so a proof that calls out is counted and reaches nobody. It also reads the app page's `Content-Security-Policy`: frames must be limited to `'self'` by `frame-src`, or by `child-src` or `default-src` when `frame-src` is absent.

Story 6 picks an option while the machine is online and only then takes it offline, so a disabled primary action is the offline guard at work and not an empty choice.

The probe finds Playwright in `apps/web/node_modules` after `npm ci --ignore-scripts`, or at the `package.json` named by `QD_PLAYWRIGHT`. `QD_CHROME` names the Chromium binary, `QD_WEBKIT` the WebKit binary and `QD_NODE` the Node binary. Without a binary name Playwright looks in `PLAYWRIGHT_BROWSERS_PATH`. Never run `npx playwright install`.
When Playwright or the browser is missing, each `ui` step is `unsupported` and the story is `blocked`.

`test_browser_surface.py` always tests the probe protocol and the reference pages. Its real-browser tests run once per engine. The Chromium tests run when Playwright can be found. The WebKit tests also need `QD_WEBKIT` or a `PLAYWRIGHT_BROWSERS_PATH` folder.
The reference server can plant three page faults for these tests: `header_theme_toggle`, `offline_submit_enabled` and `unsandboxed_proof`. Each one must fail its story in the browser.

## Limits

- The reference signer uses keyed HMAC-SHA256 where production uses Ed25519. The fuzzer treats a signature as opaque bytes, so forged, stripped and replayed envelopes are tested the same way.
- The reference server and pages are a stand-in. Passing against them proves the suite, not a deployment. Only a run against a real target with `wire:` proves that target.
- The oracle judges from public state plus what the control plane shows. A target that offers no `/__verify/observe` gets fewer local checks.

## Checks for this folder

```sh
python3 -B tools/ci/no-comments
python3 -B tools/ci/file-kinds
uvx ruff==0.17.6 check tests/v2_verification
uvx ruff==0.17.6 format --check tests/v2_verification
uvx mypy==2.4.1 --strict tests/v2_verification
uvx vulture==2.16 tests/v2_verification --min-confidence 80
```

The folder has its own `ruff.toml`. Its modules import each other by plain name, so a root mypy config needs `tests/v2_verification` in `mypy_path`.
