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

## What is in the home folder

| Path | What it is |
|---|---|
| `qd.db` | Seats, messages, cards, blob records, grants, stream events, preferences (SQLite, WAL, mode 0600) |
| `blobs/<sha256>` | Write-once media files |
| `seat.sock` | The seat socket (`seat-sock/1`, mode 0600, same user only) |
| `server.json` | Port, process id and boot epoch of the running server |
| `bootstrap-token` | The one-time token made by `open` |
| `machine.json` | The id of this machine |

## Safety rules it keeps

- A request must name `127.0.0.1:<port>` or `localhost:<port>` in `Host`, or it gets 421.
- A request that changes something must carry the same `Origin` and `Sec-Fetch-Site: same-origin`, or it gets 403 before its body is read.
- Every `/captain/*` route needs the session cookie. Every change also needs the session's `csrf` value in the body. An upload (`POST /captain/media`) carries it in the `X-Csrf-Token` header instead, because its body is the file.
- A refusal (421, 403, 401, 404) is sent at once and the connection is closed. The server never waits for the body of a request it refuses.
- No CORS headers are ever sent.
- Media is served only when a grant row exists for the realm the request names with `?realm=` (`captain` when it names none), with `nosniff` and the scripts-off policy from the contract. A file the owner uploads is kept under the realm `captain`, a picture without its metadata; a seat holds it only once a send names it. An HTML file shown inline has its `<link>`, `<base>` and `http-equiv` `<meta>` tags renamed to the empty `<wbr>` element, as in `qd-web`; `?download=1` gives the stored bytes.
- Fleet state comes only from `fleets/*/projection/fleet-1.json` under the sfleet home. The sfleet database is never opened, and no route takes a file path.
- A `projection` folder that is a link is not followed. A link, a FIFO or a folder in place of `fleet-1.json`, `hold-tokens.json` or a proof file is refused without waiting on it.
- The hold token is read from `projection/hold-tokens.json` only to send it to the fleet socket. It is never stored, logged or returned. If that file is there but cannot be read safely, a one-way answer gets 503 `unavailable` and nothing is sent or stored.

Local mode trusts every process of your own user. It prevents mistakes and web attacks. It does not isolate a hostile program that already runs as you.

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
