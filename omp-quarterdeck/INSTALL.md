# Install the Quarterdeck wake extension

This package wakes an OMP session when Quarterdeck mail arrives. It does not read keys itself, acknowledge mail, or install anything automatically.

## Prerequisites

- OMP with TypeScript extension loading.
- Bun.
- The `qd` command from the `quarterdeck_mcp` wheel of the same release. See the repository README.
- Python 3. The extension runs a small helper, `lock-holder.py`, in it to allow one poller per bot across all OMP sessions on the machine. The helper uses only Python's standard library. `qd` needs the same Python.
- A bot configuration file for `qd`. It names the server and the bot and holds no key.

## Get the files

Download `quarterdeck-omp-wake-X.Y.Z.tar.gz` and `SHA256SUMS` from one release page. In the download folder, replace `X.Y.Z` with the release version and run the block for your platform.

On Linux, the block looks up the archive by its exact name in `SHA256SUMS`, checks just that one entry, and unpacks only if it matches.

```sh
(
  archive=quarterdeck-omp-wake-X.Y.Z.tar.gz
  sum_line=$(LC_ALL=C awk -v name="$archive" '
    substr($0, 65, 2) ~ /^ [ *]$/ && substr($0, 67) == name {
      count++
      line = $0
    }
    END { if (count == 1) print line }
  ' SHA256SUMS) &&
  if [ -n "$sum_line" ]; then
    printf '%s\n' "$sum_line" | LC_ALL=C sha256sum --check - &&
      tar -xzf "$archive"
  else
    printf 'Expected exactly one checksum for %s in SHA256SUMS.\n' "$archive" >&2
    false
  fi
)
```

A match prints `quarterdeck-omp-wake-X.Y.Z.tar.gz: OK`. If the entry is missing or repeated, the block asks for exactly one checksum. If the archive differs, the check prints `FAILED`. In either case, the block stops without unpacking.

Place the unpacked folder under OMP's user extension directory and keep its files together. Do not copy only `index.ts`; it loads the poller, lock holder, and cursor code beside it.

## macOS

The wake runs on macOS with the same files and the same steps as on Linux, and needs nothing beyond the prerequisites above.

- **Prerequisites:** the same as above. The wake runs `python3` from your `PATH`, or the command named by `QUARTERDECK_PYTHON`. Use the Python that `qd` runs under.
- **Check the sum with `shasum -a 256`:** use this block instead of the Linux block. It checks just the one entry for the exact archive name and unpacks only if the check passes.

```sh
(
  archive=quarterdeck-omp-wake-X.Y.Z.tar.gz
  sum_line=$(LC_ALL=C awk -v name="$archive" '
    substr($0, 65, 2) ~ /^ [ *]$/ && substr($0, 67) == name {
      count++
      line = $0
    }
    END { if (count == 1) print line }
  ' SHA256SUMS) &&
  if [ -n "$sum_line" ]; then
    printf '%s\n' "$sum_line" | LC_ALL=C shasum -a 256 --check &&
      tar -xzf "$archive"
  else
    printf 'Expected exactly one checksum for %s in SHA256SUMS.\n' "$archive" >&2
    false
  fi
)
```

A match prints `quarterdeck-omp-wake-X.Y.Z.tar.gz: OK`. If the entry is missing or repeated, the block asks for exactly one checksum. If the archive differs, the check prints `FAILED`. In either case, the block stops without unpacking.

## Configure

Set the path of the bot configuration and the `qd` command before starting OMP:

```sh
export QUARTERDECK_CONFIG="/path/to/connect-config.json"
export QUARTERDECK_QD="/path/to/venv/bin/qd"
```

`QUARTERDECK_CONFIG` is required unless a seat is set (see Seat directory below). With a seat and no `QUARTERDECK_CONFIG`, the session serves the seat directory only: it starts no mail poll, takes no poller lock and sends no mail notice. With neither, the extension does not load. Its `adapter.bot` value is the extension's only bot identity and decides the lock and cursor folder. There is no default bot name and no separate bot name variable. A missing file, a missing identity, or an invalid identity stops session start before any folder is made or any poll starts, and the model of that session gets one wake reminder (see Expected behavior).

`QUARTERDECK_QD` must point at the `qd` command. Its default is the bare name `qd.py`, which works only if an executable file with that name is on `PATH`. Do not point it at the lower-level `qd_jmap.py`. An empty `qd wait` exits successfully with no output, so the extension waits again after a short pause. The lower-level command exits with an error on an empty result and would send the extension into error backoff.

Optional values are `QUARTERDECK_CURSOR_ROOT` (default `~/.config/quarterdeck`), `QUARTERDECK_MCP_SERVER` (default `quarterdeck`), `QUARTERDECK_PYTHON` (default `python3`, the Python that runs the lock helper) and `QUARTERDECK_LAUNCH_LINE` (no default; the path of a launch-line file, described next). Do not put a key, an invite, or any other secret in these variables.

The wake reminder names this seat's approved launch line. Put that line, alone on one line, in `~/.config/quarterdeck/<configured-bot>/launch-line` (under `QUARTERDECK_CURSOR_ROOT` when you set it). Or set `QUARTERDECK_LAUNCH_LINE` to the path of a launch-line file; that file replaces the default one. The variable holds a path, never the line itself. The file must be a regular file with one link, owned by you, with mode 0600 or 0400, at most 2 KB, holding one line of printable ASCII characters with no backtick. The file must lie under your home folder, and its folder and every folder above it, all the way up to the filesystem root (your home folder and the folders above it included), must be a real folder (not a link), owned by you or by root, and not writable by group or others. A root-owned folder with the sticky bit is refused as a parent of your home folder. This holds for a file named by `QUARTERDECK_LAUNCH_LINE` too. The extension reads it only when a reminder is due, never runs it, and shows it as text. A file that is missing or fails any of these checks gives the reminder without a line. When the client configuration cannot be read the bot is unknown, so only `QUARTERDECK_LAUNCH_LINE` can supply the line then.

Load the package by hand for a first check:

```sh
omp -e /path/to/omp-quarterdeck/index.ts
```

## Seat directory (optional)

Set a seat to let the session also serve a Quarterdeck seat directory (`seat-dir/1`), the same folder the `qd seat` commands use:

```sh
export QD_SEAT="bot-a"
```

`QD_SEAT` names the seat under `~/.quarterdeck/seats`, and `QD_SEATS_DIR` replaces that root. `QD_SEAT_DIR` gives the full seat folder instead; `QD_SEAT` then only names the seat in receipts, and without it the name is the last part of the folder path. The seat name must start with a letter or a digit and hold only letters, digits and `._:@+=-`, at most 128 characters. An invalid name stops the extension from loading. With none of these variables set, nothing in this section applies and the extension behaves as described in the rest of this file.

With a seat set, a main-agent session does the following:

- At session start it raises `gen` by one, writes `owner` (its own process, runtime `stronk-omp`, and a `bridge_id` that is new at every session start), removes a stale `arm_failed`, and takes `waiter.lock` through `lock-holder.py`, which records the `gen`, its pid and its start time in the lock file. While it holds the lock it touches `beat` every 5 s. A holder left over from an older `gen` gets 1.5 s to exit. If the lock cannot be taken, the session writes `arm_failed` and tries again with 1 s to 60 s backoff.
- It changes the seat folder only while it holds the seat mutex, the same file lock on the seat folder that the `qd` command takes, and only while `owner` (process and `bridge_id`) and `gen` still name this session. A session that finds another owner, even a newer session of the same process, writes nothing more and stops serving the seat. If the mutex stays busy for 5 s that step fails, and the check that runs every second tries again.
- It looks at `spool/` every second and sends one displayed `quarterdeck.seat-wake` aside that reads exactly `qd: N new (U urgent)`. Captain chat and urgent notices wake at once. Routine notices wait 3 s, so a burst gives one wake. The wake never carries a sender, an id or any text. File names that start with a dot are ignored, and an id that appears in two files is taken once. On a host with no delivery receipt for asides, a wake that starts no run within 10 s is sent again, at most four times for an item until a run starts.
- At each model turn of a run it hands every waiting item to the model in one displayed `quarterdeck.seat-inbox` aside, one JSON line per item with its `id` and `sender`, and writes `turn_open` and `offer` lines to `journal`. An item that was handed over in an earlier `gen` carries `redelivery`. A Captain chat that was forwarded carries `forwardedFrom`, unchanged from the home store; a chat whose `forwardedFrom` is not a whole origin (`seatId`, `messageId`, `from`, `at`, `textSha256`) is not taken into `spool/`.
- When the run completes, it saves a `read` receipt in `outbox/` and only then writes the `read` line for each Captain chat. For each notice it writes `done` and removes the notice file. Then it writes `turn_close`. A run that is interrupted or fails writes `inv_failed` and marks nothing as read. So does a run whose handover the host did not confirm: a host with no delivery receipt for asides, or a refused or failed aside, writes `inv_failed <gen> <inv> unconfirmed`. One second after such a run the session wakes the model again by itself and hands those items over again in a new `gen`, at most three times per item. `qd seat status` counts them in `spool.pending` until then.
- It copies the `answer` lines of a saved reply in `outbox/` into `journal` when they are missing, together with the `reply` line that ties the reply's client id to its body, so `qd reply --client-id` repeats or refuses that id as it does after `qd` sent the reply. It removes answered Captain chats and done notices from `spool/`. A saved reply that is not a valid reply envelope (no body, a wrong `seat_id`, an id that does not match its `client_id`, answers that are not ids) adds no `answer` line and is neither sent nor removed. The same holds for a receipt that is not a valid `delivered` or `read` receipt of this seat.
- After a run, and then once every 10 minutes, it reminds the model of Captain chat that it has read and not answered: one displayed `quarterdeck.seat-owed` aside that reads exactly `qd: N owed. Answer Captain chat with qd reply --to <id>; qd owed lists the ids.` The reminder carries no sender, id or text, and needs no mail configuration.
- It never types into the terminal and never changes the text in the composer.

The extension sends `outbox/` files itself when `QD_HOME_DIR` names the home store folder, the same variable the `qd` command reads. It writes each file to `from-seat/` in that folder under the same name and with the same bytes as `qd`, then removes it from `outbox/`. If `from-seat/` is missing or cannot be written, the file stays in `outbox/` and the extension tries again with 1 s to 60 s backoff. A program that loads the extension with its own sender (the `seat.sendOutbox` option of `createQuarterdeckExtension`) replaces this. With neither, the files stay in `outbox/` for `qd` to send.

With `QD_HOME_DIR` set, the extension also fetches inbound Captain chat itself, as the `qd` waiter does. About once a second, in the background and one read at a time, it reads the `.json` files in `to-seat/` of that folder, copies each valid Captain chat that is neither answered nor already in `spool/` into `spool/`, and saves a `delivered` receipt for each chat it copies. It never removes a file from `to-seat/`. If `to-seat/` is missing or cannot be read, it tries again with 1 s to 60 s backoff. A `to-seat/` that does not answer holds up neither the look at `spool/`, nor `outbox/`, nor `beat`.

With `QD_HOME_SOCK` or `QD_HOME_URL` set and `QD_HOME_DIR` not set, the extension reaches the home store through the `qd` command. About once a second, in the background and one run at a time, it runs `qd seat sync` for the seat. That command pulls new Captain chat from the home store into `spool/` and saves a `delivered` receipt for each chat it adds. It then sends what waits in `outbox/`, which is where the `read` receipts are, and what waits in `queue/`: replies with quotes or attachments, cards and mail acknowledgements that `qd` could not send at once. The extension's look at `spool/` wakes the model for a pulled chat as for any other seat message. `QUARTERDECK_SEAT_QD` names that `qd` command; the default is `qd` on `PATH`. The command reads the variables every `qd` call reads: `QD_HOME_SOCK` with `QD_BOT_TOKEN_FILE` for the local home store, or `QD_HOME_URL` with `QD_BOT_TOKEN_FILE`, `QD_JMAP_SESSION_URL`, `QD_JMAP_KEY_FILE` and `QD_CAPTAIN` for the hosted one. `QD_BOT_TOKEN_FILE` names a private file (mode 0600) that holds the seat's token. For the local home store that is the token `seat.sock` answered once, when the seat was first registered; every request on the socket carries it, and a seat without it gets `forbidden`. It takes the delivery lock that every `qd` call takes, so an item goes out once. If it exits non-zero, because the home store did not answer or one of those variables is missing, the extension tries again with 1 s to 60 s backoff. An item the home store keeps for later is tried again on the next run. An item it refuses for good moves to `refused/` and its chat stays owed. A seat with neither variable runs no command.

## Expected behavior

Only the main agent may start the wake extension. Among main-agent sessions for a bot, the session that obtains `~/.config/quarterdeck/<configured-bot>/wake-poller.lock` runs:

```text
qd --config <bot-config> wait --after <cursor> --timeout 300
```

The first call leaves out `--after` when no cursor exists. Other sessions for the same bot do not poll. The cursor is written atomically to `~/.config/quarterdeck/<configured-bot>/wake.cursor` with mode 0600. An empty wait is followed by another after 250 ms. Errors, including rate limits, use bounded exponential backoff. When the session ends, the extension stops its wait process and releases the lock.

A session that cannot take the lock for any reason other than another session holding it does not poll, and shows one `quarterdeck.mail` aside for the session: "Quarterdeck: this session is not watching mail because the wake could not take its poller lock. See the wake extension's INSTALL.md." This happens when the Python command cannot start, when the helper fails, or when the lock file is not a regular file with one link, owned by you, with mode 0600. Check that `python3` runs (or that `QUARTERDECK_PYTHON` names a working Python 3) and that `wake-poller.lock` in the bot's folder is such a file. A session whose lock is held by another session stays quiet. A lock lost later in the session ends the polling; the wake reminder below tells the model.

When the wake is confirmed not running in a main-agent session, the model gets one `quarterdeck.wake-health` aside, sent the same way as the notices below: "[Quarterdeck] Mail wake is not running. At the next authorized start, use: " followed by the seat's approved launch line in backticks. With no valid launch line on file it reads: "[Quarterdeck] Mail wake is not running, and this seat has no approved launch line on file. Ask your lead or whoever runs your agents for it; do not start a second mail waiter." The wake counts as not running when the session could not take its poller lock (the reminder then follows the lock notice as its own message), when the lock is lost later in the session, and when the client configuration cannot be read at session start. A lock held by another healthy session is not absence and gets no reminder. Waits that fail for 30 minutes keep their own stalled notice and get no launch line, because a restart does not fix a server or network fault. The reminder goes at session start, when the lock is lost, at the `session_ready` event and after each completed compaction (`session_compact`), at most once per context while the wake stays absent. It uses the same per-session notice budget of at most one notice per 2 minutes, and a reminder refused before admission is not counted and goes at the next of those events. It holds only the fixed text and the launch line, never a sender, subject, id, body or server text. It restarts nothing and starts no second waiter. It does not detect that the extension itself was not loaded.

At session start and every 10 minutes, the lock-holding main-agent session also runs `qd --config <bot-config> wait --timeout 0` without a cursor. This quick pass finds mail that was announced but not acknowledged. Mail first found this way gets the normal count-only wake. Mail still unhandled at least 10 minutes after its wake gets a count-only reminder; each id gets at most one reminder per 10 minutes. Due reminders share one per-session notice budget of at most one notice per 2 minutes. Fresh mail does not use that budget: it follows the window and urgent rules below.

The extension also runs `qd --config <bot-config> owed` in that session, at session start, every 10 minutes and when an agent run ends, and may send one count-only notice about the Captain's chats that still wait for a reply. The notice gives the number and tells the bot to reply with `qd_chat` or `qd chat`; it never shows an id or any text. A chat gets at most one such notice per 10 minutes. If `qd owed` fails or prints something unexpected, nothing is sent.

Each notice is a displayed `quarterdeck.mail` aside that reaches a running main agent at its next step boundary, or starts a turn when idle. It contains only fixed text and generated counts, with no sender, subject, id, body, preview or server-supplied details. A fresh-mail notice reads `Quarterdeck: N new mail (U urgent, R routine).` followed by the line that tells the agent to read the mail and acknowledge it, with N = U + R. Mail is urgent when its sender is the Captain, which includes a Captain's card answer, or when its subject starts, after any leading spaces and in any letter case, with BLOCKED, HOLD, STOP or URGENT and then ends or goes on with a character that is not a letter. Everything else is routine, and sender and subject decide the class only. An urgent mail sends its notice at once, carrying every pending routine mail. The first routine mail after a notice opens a window of 60 seconds that later mail does not extend, and when it ends one notice carries everything that arrived in it. Just before a fresh-mail notice goes, the extension reads the unacknowledged mail once with `qd --config <bot-config> wait --timeout 0` and leaves out mail the seat has already acknowledged; no mail left means no notice, and a failed read, or a page that reports more mail than it shows, leaves the notice as counted. The extension uses `sendMessageWithReceipt` when available: admission completes the notice; explicit pre-admission refusal keeps the cursor and retries with backoff; a rejection is indeterminate and never resent. Without receipts, `sendMessage` is called once and a throw is also indeterminate. The 10-minute reminder covers a lost notice. The agent reads the mail as data with the MCP tool `qd_wait` or the command `qd wait`, and acknowledges it with `qd_ack` or `qd ack <id>`; the extension never acknowledges mail.

The extension also accepts the Quarterdeck MCP notification `notifications/quarterdeck/mail` from the configured MCP server. Push and polling use the same validation, de-duplication, cursor and bounded count-only notice path. Retained startup batches are coalesced into one notice. Subagents neither buffer MCP notifications nor start a poller or send a notice; a missing agent field counts as main.

Pending notices retain at most 1000 message ids across startup and live delivery, never sender or subject; overflow does not advance the poller's cursor past uncounted mail, and dropped MCP ids remain unacknowledged for polling.

## Check it

From this folder, run `bun test`. Then start one disposable OMP session with your configuration and confirm that a real mail starts a turn while the session is idle. A second session for the same bot must not start another `qd wait` process.
