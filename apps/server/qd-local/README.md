# qd-local

The Local mode home store for Quarterdeck. It serves the same Captain API as the hosted `qd-web` (see `../api/home-v2/contract.json`), keeps chat and cards in one SQLite file, and answers fleet Decision Cards through the local sfleet socket. It is pure Python 3.11 standard library.

## Run

```sh
./qd-local serve --port 8787
./qd-local open
```

- `serve --port N [--home DIR] [--sfleet-home DIR] [--bundle DIR] [--read-only-decisions]` listens on `127.0.0.1:N` only. There is no flag for another address.
- `open [--home DIR]` prints `http://127.0.0.1:N/#bootstrap=<token>`. The token works once and for 120 seconds.
- The home folder defaults to `~/.quarterdeck/local`. It must belong to you and be closed to group and others (mode 0700), or `serve` refuses to start.
- `--sfleet-home` defaults to `$SFLEET_HOME`, then `~/.sfleet`.
- `--bundle DIR` serves the built web app from `DIR`. Without it `/` answers 404.
- `--read-only-decisions` refuses `one_way` card options in the browser. Answer those in a terminal.

## Fleet writes need a registered bridge

qd-local answers a fleet Decision Card, edits a rank and settles an unsure answer over the fleet's own socket. sfleet takes those writes only from the process it has pinned as the fleet's bridge, which it stamps `web`. A `qd-local` started on its own (a service, a Herdr pane, a background job) is not pinned, so every fleet write comes back `rejected`.

Pin the running server once for each fleet. Start `serve` first, then run this from an ssh or console login, not from a pane, a pipe or a script:

```sh
sfleet ops bridge-register <fleet>
```

- It reads the process id from `server.json` in `~/.quarterdeck/local`. For another home folder, set `QD_LOCAL_DIR` to it or pass `--pid`.
- The pin names one process. Run the command again after `qd-local` restarts.
- A refused write is answered 200 with `answerState` `rejected`, and `detail.reason` holds the word sfleet gave: `actor_refused` when this server is not the pinned bridge, `signature_required` when the fleet has a Hosted command key (`command-keys.json`) and takes only signed writes. Nothing else from the socket reply is copied.
- The note typed under "More input" goes to the fleet word for word as `note`, beside its `note_sha256`.

## What is in the home folder

| Path | What it is |
|---|---|
| `qd.db` | Seats, the SHA-256 of each seat's token, messages, cards, blob records, grants, stream events, preferences (SQLite, WAL, mode 0600) |
| `blobs/<sha256>` | Write-once media files |
| `seat.sock` | The seat socket (`seat-sock/1`, mode 0600, same user only, one token per seat) |
| `server.json` | Port, process id and boot epoch of the running server |
| `bootstrap-token` | The one-time token made by `open` |
| `machine.json` | The id of this machine |

## Safety rules it keeps

- A request must name `127.0.0.1:<port>` or `localhost:<port>` in `Host`, or it gets 421.
- A request that changes something must carry the same `Origin` and `Sec-Fetch-Site: same-origin`, or it gets 403 before its body is read.
- Every `/captain/*` route needs the session cookie. Every change also needs the session's `csrf` value in the body. An upload (`POST /captain/media`) carries it in the `X-Csrf-Token` header instead, because its body is the file.
- A refusal (421, 403, 401, 404) is sent at once and the connection is closed. The server never waits for the body of a request it refuses.
- No CORS headers are ever sent.
- Media is served only when a grant row exists for the realm the request names with `?realm=` (`captain` when it names none), with `nosniff` and the scripts-off policy from the contract. A file the owner uploads is kept under the realm `captain`, a picture without its metadata; a seat holds it only once a send names it. The owner's send may attach a file the realm `captain` holds, a proof the realm `fleet:<ledger>` of a fleet this home watches has, and, when the send carries `forwardedFrom`, a file the realm of the source seat holds. A file held only by some other realm, such as another seat's own upload, is 422 `attachment`, as in `qd-web`. An HTML file shown inline has its `<link>`, `<base>` and `http-equiv` `<meta>` tags renamed to the empty `<wbr>` element, as in `qd-web`; `?download=1` gives the stored bytes.
- Fleet state comes only from `fleets/*/projection/fleet-1.json` under the sfleet home. The sfleet database is never opened, and no route takes a file path.
- A `projection` folder that is a link is not followed. A link, a FIFO or a folder in place of `fleet-1.json`, `hold-tokens.json` or a proof file is refused without waiting on it.
- The hold token is read from `projection/hold-tokens.json` only to send it to the fleet socket. It is never stored, logged or returned. If that file is there but cannot be read safely, a one-way answer gets 503 `unavailable` and nothing is sent or stored.
- A seat acts on the seat socket only with its own token. See "The seat socket" below.
- Chat text, a seat card's body and the note on a card answer are refused with 400 `bad_request` when they hold a NUL character or half of a surrogate pair.
- A `clientId` names one message. Sent again with the same text, quote, attachments, answers and forward origin it gets the stored message back. Sent again with any of them changed it gets 409 `key_conflict` and nothing is stored. This holds for `send`, `forward` and a seat's `reply`.
- A seat's reply may answer only Captain messages of its own thread. A reply that names anything else in `answers` gets `bad_request` and nothing is stored.
- `waiterDown` is shown on a ledger and on its commander's chat row only while that fleet is `running` and its projection says the commander's waiter is down. A fleet that is `down`, `paused`, `moved` or `restarting`, in its grace time or after it, shows none.

Local mode trusts every process of your own user. It prevents mistakes and web attacks. The seat token keeps one seat from acting as another; it does not isolate a hostile program that already runs as you, which can read the token file and `qd.db`.

## The seat socket

One request per connection: one JSON object on one line, at most 1 MiB, then for `media` the file bytes. The answer is one JSON line, `{"ok": true, ...}` or `{"ok": false, "error": "<word>"}`. A peer of another user gets no answer.

| `op` | Request keys beside `seat_id` and `token` | Answer |
|---|---|---|
| `register` | `name`, `kind` (`plain` or `commander`), `cli_kind`, `push_tier` (`A`, `B`, `C`), `fleet_ledger_id` (or none) | `seat_id`, `protocol`, and `token` the first time only |
| `inbox` | none | `messages`: the unread Captain messages, oldest first |
| `receipt` | a `chat-receipt/1` receipt | `msg_id`, `state` |
| `reply` | a `chat-reply/1` reply, with `quote` and `attachments` if any | `id`, `fresh` |
| `card` | `card_id`, `title`, `body`, `options`, `sent_at_unix` | `card_id` |
| `media` | `name`, `size`, then `size` bytes | `sha256`, `mime`, `size` |

A request with no `op` is routed by its `kind`, so a stored receipt or reply can be sent as it is.

The first `register` for a seat makes its token, 64 hexadecimal characters, and answers it once. Only the token's SHA-256 is kept, in `qd.db`, so the token survives a restart and cannot be read back. Whoever registers the seat writes the token to a private file (mode 0600) and names that file in `QD_BOT_TOKEN_FILE` for `qd`. Every later request for the seat, a second `register` included, must carry it as `token`. A seat that was in `qd.db` before tokens existed has none until it registers once.

Refusals are checked in this order, and a refused request changes nothing:

1. `bad_request`: the line is not one JSON object.
2. `unknown_op`: the `op` is not one of the six.
3. `bad_request`: `seat_id` is not a seat name.
4. `unknown_seat`: the seat is not registered (never for `register`).
5. `forbidden`: `token` is missing, is not text, or is not the seat's token. For `register` this applies once the seat has a token; a first `register` that loses a race to another one also gets it.
6. The request's own checks: `bad_request`, `not_addressed` (a receipt for a message that is not a Captain message to this seat), `quote`, `attachment`, `key_conflict`, and for `media` `too_large`, `short_body` and `picture_refused`.

## Modules

| File | Job |
|---|---|
| `localmain.py` | Arguments, start and stop |
| `localhttp.py` | The HTTP listener and event stream writer |
| `localroutes.py` | Request to response routing, with no sockets |
| `localguard.py` | Host, Origin and fetch-site checks, bootstrap token, sessions |
| `localstore.py` | The SQLite store |
| `localchat.py` | Chat rows, threads, send, forward, alerts |
| `localmedia.py` | The blob store and media answers |
| `localevents.py` | The event stream frames |
| `localbundle.py` | The static web app bundle |
| `fleetbridge.py` | Projection watcher, ledger state, fleet socket client |
| `fleetdesk.py` | Fleet views and card, rank and proof commands |
| `seatsock.py` | The seat socket |
| `peercred.py` | Who is on the other end of a Unix socket |
| `localfiles.py`, `localwire.py` | Small shared helpers |
| `picture_clean.py`, `media_rules.py` | Copies of the files in `../qd-web`. Never edit them here |

## Check

From the repository root:

```sh
python3 -B -m unittest discover -s apps/server/qd-local/tests -p 'test_*.py'
```

`apps/server/qd-web/tests/test_home_pair.py` starts this server beside `qd-web`, both serving the built app, and asks both the same things. See `apps/server/qd-web/README.md`.
