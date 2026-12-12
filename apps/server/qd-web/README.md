# qd-web

The web server for the Quarterdeck app at `qd.example.invalid`. It is one standard-library Python service. It serves the web app's static bundle, the cards API v1 (list, one card, answer, comment), the chat API, the events stream and the `/captain/chat` redirect. With a state folder (`stateDir`) it is also the hosted home store: it keeps fleet snapshots, signed fleet commands, chat receipts, media and the theme preference, and it serves the bot routes under `/bot/`.

Sign-in pages and the sign-in state belong to approval-qd (`apps/server/approval-qd`). qd-web only asks approval-qd's private auth socket whether a session is good.

Related notes: the chat contract is in `docs/internals/chat-contract-v2.md`. The Captain API that this server shares with `apps/server/qd-local` is in `apps/server/api/home-v2/contract.json`.

## Routes

| Path | Methods | What |
|---|---|---|
| `/captain/cards`, `/captain/cards/{id}` | GET | cards API v1; the list also carries `cards`, every open or settled seat card in the shape the app reads (`seatCard` in `apps/server/api/home-v2/contract.json`) |
| `/captain/cards/{id}/answer`, `/captain/cards/{id}/comments` | POST | answer and comment, as the frozen answer API; an answer may add `offerHash` and `requestKey`, see Card answers |
| `/captain/events` | GET | server-sent events; every refresh event's data is `{"cards":true,"chats":<true or false>,"mail":true}`; `chats` is true only when the chat state changed in the span the event covers; a quiet stream gets one `: keepalive` line every 20 seconds |
| `/captain/api/chats` | GET | the chat rows, newest first: `{bot:{id, name, note?}, preview, at, last, unread, rev}`; no query |
| `/captain/api/chat?bot=&before=&after=` | GET | the newest messages of one bot, the ones before `before`, or the messages after `after` (at most 50), oldest first, with `older`; a page holds at most 15 messages and at most 786,432 bytes of messages, so fewer when they are long, and always at least one; `after` answers 409 `cursor` when the messages after it pass that size; a bot not in the list is 422 `bot` |
| `/captain/api/chat` | POST | send one chat message; body `{bot, text, clientId, csrf}` and an optional `quote`, at most 131,072 bytes (every other request body is at most 16 KB); a body over 16,384 bytes is read only after the origin and then the session pass, so a cross-site one is 403 `request refused` and an unsigned one is 401 `session`, each with no body byte read; the text has no limit in characters; the answer is one flat object `{id, from, text, at, refs, clientId, uploadVerdicts, csrf, freshUntil}`; no fresh sign-in; at most 10 sends a minute per session; a `clientId` that bot's thread already holds with another message is 409 `key_conflict`, see Chat answers |
| `/captain/api/chat/read` | POST | mark read, see Chat answers; at most 30 a minute per session |
| `/captain/api/chat/{seat}?before=&after=` | GET | the same thread as `?bot=`, with the seat in the path |
| `/captain/api/chat/{seat}/send` | POST | the same send, with the seat in the path; body `{text, clientId, csrf}` and optional `quote`, `attachments` and `forwardedFrom`; the answer adds `quote` (the quote as the thread shows it, or `null`) and `files` (`[]`), so it is a whole message |
| `/captain/api/chat/{seat}/forward` | POST | forward one chat message to this seat; body exactly `{fromSeatId, messageId, clientId, csrf}`; the answer is a whole message, like a send |
| `/captain/chat` | GET | 303 to `/`, empty body, no-store |
| `/captain/api/meta` | GET | home store only: `{mode, auth, oneWayPolicy, machines, features, preferences, csrf}` |
| `/captain/api/preferences` | GET, PUT | home store only: the theme, one of `system`, `light`, `dark`; a PUT body is exactly `{theme, csrf}` |
| `/captain/fleets` | GET | home store only: `{machines, asks, projects, queue, cards, csrf}` |
| `/captain/cards/fleet:{ledger}:{epoch}:{card}/answer` | POST | home store only: answer a fleet card, see Fleet commands |
| `/captain/asks/{ledger}:{epoch}:{ask}/rank`, `.../fetch-proof` | POST | home store only: change an ask's rank, or ask the machine for one proof file |
| `/captain/media/{sha256}` | GET, HEAD | home store only: one stored file, with `Range` support, see Media |
| `/captain/media` | POST | home store only: keep one file the owner picked, see Media |
| `/captain/api/credentials`, `/captain/api/credentials/{id}/revoke`, `/captain/api/machines/{uid}/fence`, `/captain/api/ledgers/{ledger}/assign-epoch` | GET, POST | home store only: the operator routes, see Home store |
| `/bot/chat/receipt`, `/bot/fleet/snapshot`, `/bot/fleet/answer-receipt`, `/bot/media` | POST | home store only: the bot routes, each with a bearer credential |
| `/bot/media/plan`, `/bot/media/{sha256}/complete` | POST | home store only: ask where one file goes, and report that it arrived, see Media |
| `/bot/fleet/commands` | GET | home store only: a machine's command stream (server-sent events) |
| `/bot/media/{sha256}` | HEAD | home store only: whether this credential's realm already holds a file |
| `/`, `/queue`, `/queue/{id}`, `/lanes/{id}`, `/projects`, `/projects/{id}`, `/projects/{id}/pages`, `/projects/{id}/pages/{ref}`, `/projects/{id}/artifacts/{ref}`, `/chat/{id}`, `/settings`, `/settings/{section}`, `/settings/bots/{id}` | GET, HEAD | the app page (`index.html`) |
| the bundle's own files | GET, HEAD | static files |

Every other path is 404 and every other method on a known path is 405 with an `Allow` header. A path with a character outside printable ASCII is 400. The older chat page, the `?with=` chat API and the chat assets are not served here; the approval app (the compose service `captain-app`) keeps them (`docs/internals/server-captain-app.md`).

## Card answers

- Answering the same card, revision and pick with the same note again gives 200 with the first answer's time in its message. The mail already sent is found in the sent copy and is never sent twice. A recipient the first answer did not reach gets its mail now, with the first answer's time in it.
- It counts as a repeat only when the sent copy has the same sender, recipient, subject and message id and the same card, revision, pick and note. Only the time may differ. Another note, another sender or no sent copy keeps the refusal, 503 `request unavailable`.
- An answer that adds `requestKey` (8 to 80 characters of `A-Z a-z 0-9 _ -`) is answered in the shape the app reads: `{requestKey, answerState, detail, csrf, freshUntil}`. `answerState` is `applied`, or `already_resolved` when the card is no longer open. An older `rev` is 409 `hold_superseded` with `currentRev` and a new `csrf`. The server keeps no request keys for seat cards, so a repeat of a key after the card settled answers `already_resolved`. `offerHash` is accepted and not checked, because a seat card has no offer.

## Chat answers

- A bot object is `{id, name, note?}`. `name` is the `botNames` entry for the id when there is one. Otherwise it is the id split at hyphens (empty parts dropped) with each word capitalised, and a short fixed list of product words spelled as written. It is left out when the result is empty, over 40 code points or not printable; the same check serves both (see `botNames` under Runtime config).
- A row is `{bot, preview, at, last, unread, rev}`, and `quiet`, `undelivered`, `deliveredUnread` and `waiterDown` when their rule holds (see below). A thread is `{bot, rev, features, messages, seenUpTo, seenAt, working, firstUnread, older}`. `features` is `["quote","read","cursor"]`, and with the home store also `"delivered"`, `"answers"`, `"attachments"` and `"forward"`. `working` is `null`. A message adds `quote` (`null`, `{id, from, at, text}` or `{cardId, version}`) and `files` (always `[]`) to its older fields.
- A `{cardId, version}` quote names a seat card, or a fleet card as `fleet:<ledger>:<epoch>:<card>`. A send may quote a fleet card the store holds at a version from 1 to its current `rev`; anything else is 422 `quote`. A quote of a fleet card that was sent keeps showing in the thread after the card closes or `projection.db` is rebuilt.
- Receipts come from the home store, not from mail. A seat posts `chat-receipt/1` to `/bot/chat/receipt` with the state `delivered` or `read` for one message the owner sent to that seat. The server stamps its own clock and never moves a mark back. A `chat-seen/1` mail is no longer read, and a bot message that follows the owner's is no longer taken as proof of reading.
- With the home store, each of the owner's messages carries `receipt` (`{state, sentAt, deliveredAt, readAt}`, state `sent`, `delivered` or `read`). `seenUpTo` is the owner's newest message with a read mark and `seenAt` is that mark's time, or both are `null`.
- A bot's `chat/1` mail may carry `answers`, a list of 1 to 64 of the owner's message ids that this reply answers. Each named message is marked read and answered. A message shows its `answers` as sent.
- A bot's `chat/1` mail is a chat message only when it keeps these rules. One that breaks a rule is not shown, not counted as unread, not taken as an answer, and cannot be marked read, quoted or forwarded.
  - The text is at most 200,000 characters, the limit qd-local has. The owner's own send cannot pass it, because its body is at most 131,072 bytes.
  - The text is not empty, unless `attachments` is a valid list.
  - The text holds no NUL and no half of a surrogate pair, the rule qd-local has.
  - `answers`, when it is there and not `[]`, is a valid list and names only chat messages the owner sent in that thread. They are the ones the server holds when it reads the reply, wherever the mail server lists them, so a reply listed before the message it answers is still taken.
  - Mail gives the seat no answer, so `cards.bot_chat_refusal(document, known_captain_ids)` tells the reason for a parsed body: `None` when it is a chat message, `"too_large"` for the text limit and `"bad_request"` for every other rule. The thread uses the same function.
- A `chat/1` mail may carry `attachments`, a list of `{sha256, mime, size, name}`. One shows on a message only when the seat's own realm holds that file. The owner's send may attach a file the realm `captain` holds (one the owner uploaded with `POST /captain/media`), a proof the realm `fleet:<ledger>` of a ledger this home holds has, and, when the send carries `forwardedFrom`, a file the realm of the source seat holds; the seat it is sent to then holds it too. A file held only by some other realm, such as another seat's own upload, is 422 `attachment`. `qd-local` applies the same rule. A send or a forward with at least one such file may have an empty `text`; with no text and no file it is 400 `text`. A text that holds a NUL or half a surrogate pair is 400 `text` too.
- A send or a forward whose `clientId` that bot's thread already holds answers 200 with the first message again, and mails nothing new, when the text, quote, attachments and forward origin are the same. When any of them differs it is 409 `key_conflict` and nothing is mailed; the log cause is `KeyConflict`. A mail failure stays 502 `mail`.
- A forwarded message carries `forwardedFrom` (`{seatId, messageId, from, at, textSha256}`). The server builds it from the source message. A send that claims one must match the source exactly, text included, or it is 422 `forward`. A bad attachment is 422 `attachment`.
- The counted messages are the bot's chat messages after the owner's newest message (all of them when the owner has none). `firstUnread` is the oldest counted message without `$seen`, or `null`; a row's `unread` is true when any counted message lacks it.
- `rev` is the number from the first 13 hex digits of the sha256 of (last message id, `seenUpTo`, `seenAt`, `firstUnread`, `unread`, `working`, `quiet.since` when the row has that field, the receipt marks and the two receipt alerts when there are any, and `waiterDown.since` when the row has that field), so it changes exactly when one of them does. The event stream names a chat when its row changes, including its `rev`.
- `quiet` is `{"since": <time>}` on the row of a commander named in `commanders` (see Runtime config) when a message of the owner has been owed an answer for 3600 seconds or more; `since` is that message's `at`. For a seat with a live credential, a message is owed until a reply names it in `answers`, and only messages sent since the seat's first credential count. For any other seat the older rule holds: the owner's oldest chat message with no chat message from the bot after it. A row without the condition has no `quiet` key. The age is the server's clock against the mail server's `receivedAt`. When the mail state has not changed, the live loop still rebuilds the chat rows from the mail it already holds once the earliest due time has passed, with no mail request, so the event stream names the chat within about 5 seconds of the hour.
- `undelivered` is `{"since": <time>}` when a message to a push seat (credential tier `A`) has had no delivered mark for 60 seconds. `deliveredUnread` is `{"since": <time>}` when a delivered message has had no read mark for 60 seconds. Both count only messages sent since the seat's first credential, and a seat without a live credential has neither.
- `waiterDown` is `{"since": <text>}` when the installed snapshot of a ledger says the fleet's `lifecycle` is `running` and `health.commander_waiter` is `down`; `since` is the snapshot's `health.since`. It is on that ledger's entry in `machines[].ledgers[]` of `/captain/fleets`, and on the chat row of the bot the snapshot names as `commander.seat_id`, when that bot has a row. A fleet that is `paused`, `down`, `moved` or `restarting`, inside its grace or after it, gives no key whatever its waiter. A waiter that is `up` or `unconfirmed`, or a `health.since` that is not text, gives no key. The event stream carries a `fleets` event when a snapshot is installed and when a ledger state changes, as it does at the end of a grace.
- Newer only: `GET /captain/api/chat?bot=<id>&after=<message id>` answers the messages after that id, oldest first, at most 50, with the thread's other fields. An id that is not in that thread, or more than 50 newer messages, is 409 `cursor`. `after` together with `before` is 400.

### Mark read

`POST /captain/api/chat/read` with exactly `{bot, upTo, csrf}` (JSON, at most 4096 bytes, no query).

- It sets `$seen`, through `Email/set` with only the `keywords/$seen` key, on every bot chat message of that thread up to and including `upTo` that lacks it. It sets nothing else and never un-reads.
- The mail server allows 16 objects in one set and 8 calls in one request, so the ids go in sets of at most 16, at most 8 sets to a request (20 unread mails are one request of 16 and 4; 130 are two requests). Every set must be confirmed, or the mark is a mail failure.
- It writes only to the Inbox mail ids that each validated row carries, never to every mail with the same Message-ID. A second Inbox mail with the same Message-ID is marked with the row only when its sender, subject, body and time all match the row's. An id that is not an Inbox mail of the last listing is refused. With nothing to set it makes no mail call.
- It answers exactly `{csrf, freshUntil}`. A bot not in the list is 422 `bot`. An `upTo` that is not one of that bot's chat messages in the thread is 422 `read`. A body fault is 400. More than 30 a minute per session is 429 `rate`. A mail failure or a refused allowance is 502 `mail` at once, with no waiting.
- It needs no fresh sign-in and does not extend the session's idle time.

### Quotes

A send may add `quote`, either `{id, text}` (a message of that thread) or `{cardId, version}` (a card in the card index, version 1 up to its latest).

- The text is 1 to 280 code points and must sit inside the message by words. Runs of letters and digits are compared as written. A link's target and a list number at the start of a line are left out of the message's words. The first and last words of the quote may be part of a word, and nothing in the middle may be skipped. A quote with no letters or digits must be an exact part of the message.
- The server fills `from` and `at`; a send that carries them is refused.
- Every fault is 422 `{"error":"quote"}` and does not count toward the send limit.
- The `chat/1` mail carries the quote as sent. In a thread, a quote that fails the checks (also one over 4000 code points) shows as `null` and the message still shows.

## The card list and its size

The list has a content-derived `ETag`; an unchanged `If-None-Match` refresh returns an empty `304`. The server compresses every nonempty JSON response when the client accepts gzip. A 31-card stand-in list of open cards (one project and lane, short titles, a due time each) is 6934 bytes uncompressed, below 8 KiB. A 31-card sample with answered and withdrawn cards and two plain-mail records is 7572 bytes, also below 8 KiB; each answered card adds about 50 bytes.

## Mail server budget

The mail server allows 120 requests a minute for the owner's account, and the approval app uses the same account. So qd-web holds itself to 12 requests a minute idle and 60 a minute at most.

- One tick every 5 seconds makes one request: a JMAP `Email/get` with no ids, which returns the account's Email state. The cards list is read only when that state differs from the one at the last good read. The state text is never sent to a client.
- Every request to the mail server goes through one counter (`mailstate.py`). In any 60 seconds the tick may use 36 and everything together 60, so the owner's own actions keep at least 24. A tick that cannot cover a refresh makes no request at all and tries again at the next tick.
- After any answer other than 200, or when the server cannot be reached, every request is held back for 10 seconds, then 20, 40 and at most 60 on repeats. A good answer clears it. Nothing leaves qd-web during a pause, so there is no retry storm, and a client that needs the mailbox gets 503. The tick and every other request never wait.
- A send has one 8-second deadline that starts when it arrives. It spends that deadline on waiting for its turn and on any pause together. Only one send is in the mail path at a time, and at most 4 may wait behind it, counting chats and card mail together.
  - One of the 4 places is kept for chat. Card answers, comments and notices fill at most 3: a card that arrives when 3 or more are waiting is refused at once, and a chat only when 4 are waiting.
  - Waiting sends get explicit tickets. The next send is the oldest waiting chat, and when no chat waits, the oldest waiting card send. Chats keep their arrival order, and a stream of cards cannot overtake a chat.
  - A send that meets a pause that ends inside what is left of its 8 seconds waits it out and goes on. A send whose 8 seconds run out, or that meets a longer pause, fails: 502 `mail` for a chat, with the log cause `SendBusy` or `BudgetRefused`. A card answer or comment goes through the same line and, when refused, gives its usual 503.
- If the server returns no usable state, the cards list is read once a minute instead and the state text is `blind-1`, `blind-2` and so on.
- Measured against the stand-in server: idle 12 a minute; busy (a change before every tick, three more mail reads on each change) 51 in the worst 60 seconds, the tick alone 30; a server that answers 429 to everything is asked 4 times in 2 minutes.
- A chat send is put into the server's copy of the mailbox as soon as it succeeds, so the next thread read and the app's look-up by `clientId` find it. The copy holds at most the newest 64 such sends that no refresh has listed yet; an older one leaves the copy. The next refresh that lists a message replaces it, and the thread never shows it twice.
- The copy keeps the mail server's read mark (`$seen`) of every message. A mark read sets it at once in the copy, and a refresh that began before the mark and ends after it does not undo it.
- With `incremental` on, a refresh asks `Email/changes` since the state the tick read, fetches only the changed messages (with `keywords`) and gives the list a full read would give. On any doubt (no earlier state, an error such as `cannotCalculateChanges`, `hasMoreChanges`, more than one page of changes, an unusable new state) it reads everything again.

## Log lines

One line each to stderr. None carries message text, a client id, a cookie, a token or an address.

- `QD_CHAT_REPLY route=<list|thread|send|forward|read> status=<code> error=<the answer's error code, spaces written as _, or -> cause=<class name of the innermost exception, or -> ms=<whole milliseconds>`: every answer on `/captain/api/chats`, `/captain/api/chat` (GET and POST), the `/captain/api/chat/{seat}` forms and `/captain/api/chat/read`. A newer-only read (`after`) is logged as `thread`.
- `QD_V2_SWEEP_FAILED cause=<class name>`: the home store's once-a-second sweep (expired commands, machine states) failed and will run again.
- `QD_MAIL_REFRESH ms=<n> requests=<n>`: a refresh of the copy ran (also one that failed). A tick that finds the state unchanged logs nothing.
- `QD_MAIL_BUDGET refused=<pause|full> background=<true|false>`: the counter refused a request.
- The two mail lines share a cap of 30 lines a minute. After a capped minute one `QD_MAIL_LINES_SUPPRESSED count=<n>` line says how many were left out.

## Static bundle

- Served from the folder named by `bundleDir` (default `/opt/quarterdeck/qd-web/static`, read only). The folder is read once at start into a table, and a request path is only ever looked up in that table, never joined to a folder.
- Start is refused when the folder is missing, has no `index.html`, or breaks a size limit (4096 files, 16 MiB a file, 128 MiB in all).
- Skipped and listed, not served: links, dot files and folders, names with characters outside `A-Z a-z 0-9 . _ ~ @ + = -`, anything under `captain/`, and extensions outside a short allow-list.
- `index.html` and the app pages get `Cache-Control: no-store` and no `ETag`. Hashed files under `/assets/` (a name, a hyphen, eight characters of `A-Z a-z 0-9 _ -` and an extension) get `public, max-age=31536000, immutable`. Everything else gets `no-cache` with a strong `ETag` and `304`.
- Content-Security-Policy: `default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`. Each inline script in `index.html` is hashed at start and added as `script-src 'self' 'sha256-...'`. With `QD_MEDIA_BACKEND=s3` the one origin of the object store is added to `img-src`, `media-src` and `connect-src`, and nothing else is. That origin is sent only with `index.html` and the app pages, and only to a request whose `__Host-qd-approval` session the sign-in service accepts. A request with no session, or a refused one, still gets the page, with the policy that names no object store. No other file names it for anyone.

## Runtime config

`runtime.json` is read once at start. The template is `runtime-config.template.json` in `deploy/qd-web/`; the deployment placeholder `${deployment:jmap-session-url}` is filled when the config is rendered.

- Required: `format` (1), `bindPort` (8080 in the template), `jmapSessionUrl`, `keyPath`, `keyReadbackPath`, `registryPath`, `authSocket`.
- Optional: `bundleDir`, `chatBotsPath`, `botNames`, `commanders` and `stateDir`.
  - `stateDir` is the folder of the home store. Without it the home store routes and the `/bot/` routes do not exist. The template sets it to `/var/lib/quarterdeck-qd-web/v2`.
  - `chatBotsPath` is the file `chat-bots.json` that lists the bots the owner may chat with.
  - `botNames` is an object from bot id to display name.
  - `commanders` is a list of bot ids, the commanders whose silence the `quiet` field reports. Empty or missing turns the rule off.
- Every path must be absolute. Any other key is refused, and that includes the removed `mailStatePath`.
- `botNames` is checked once at start and never at request time. Each id must match `[a-z][a-z0-9-]{0,31}`. Each name must be a string of 1 to 40 code points with no character of the Unicode categories Cc, Cf, Cs, Co or Cn (so no control, bidirectional, joining or zero-width, surrogate, private-use or unassigned character) and no separator other than the plain space. Ordinary non-ASCII letters and plain spaces pass; a joined emoji needs a joining character and is refused. Any fault stops the start with `Captain runtime configuration is invalid`. A name here wins over the naming rule, and the names the rule makes pass the same check.
- `commanders` is checked once at start like `botNames`: a list in which each id matches `[a-z][a-z0-9-]{0,31}`. Any fault stops the start with the same line. An id that is not in the chat list gets no row and is not an error.
- Without `chatBotsPath`, or when the file is missing or invalid, the chat list holds the steward bot only. One fixed line `QD_CHAT_BOTS_REFUSED` is logged for each run of failures, and no earlier copy of the file is kept.
- The `chat-bots.json` file is read again on every list and every send. It must be a regular file of at most 4096 bytes, not writable by group or other, owned like its folder, holding exactly `v` (1), `at` (a whole number of seconds since the epoch) and `bots` (at most 64 names of the form `[a-z][a-z0-9-]{0,31}`). A file without `at` is refused. A file is also refused when its `at` is more than 90 seconds older than the server clock or more than 60 seconds ahead of it, so a list that stopped being refreshed cannot keep a removed bot.

## Container

The Compose fragment is `compose-fragment.json` in `deploy/qd-web/`; `package_plan.py` validates it. The service runs as the approval app's user 2700:2700 with one extra group, 2711, for the qd-auth socket. It has a read-only root, all capabilities dropped, no-new-privileges and no published port (the reverse proxy reaches port 8080 on the service network). The one stated layout exception is that qd-web shares the approval app's user, because the mailbox key reader accepts only a key owned by the running user.

| Host | In the container | Mode |
|---|---|---|
| `${QD_PACKAGE}/qd-web` | `/opt/quarterdeck/qd-web` (code and `static/`) | ro |
| `${QD_ROOT}/qd-web-config` | `/etc/quarterdeck-qd-web` (`runtime.json`) | ro |
| `${QD_ROOT}/secrets/captain-mail-key` | `/run/quarterdeck-captain-mail` | ro |
| `${QD_ROOT}/volumes/captain-state` | `/var/lib/quarterdeck-captain` (registry and key readback) | ro |
| `${QD_ROOT}/volumes/qd-web-state` | `/var/lib/quarterdeck-qd-web` (the service's own state, the one writable mount) | rw |
| `${QD_ROOT}/volumes/qd-auth` | `/run/quarterdeck-qd-auth` (auth socket) | ro |
| `${QD_ROOT}/secrets/qd-web-signing` | `/run/quarterdeck-qd-web-signing` (`command.key`, the signing key) | ro |

The fragment sets `QD_SIGNING_KEY_FILE` to `/run/quarterdeck-qd-web-signing/command.key` and `QD_SIGNING_KEY_ID` to `qd-web-1`. It passes each media variable (see Media) as a deploy-time reference of its own name, such as `${QD_MEDIA_BACKEND}`, so a deployment that leaves them unset stores files on disk. The container is held to 1 GiB of memory with no extra swap, 1.5 CPUs, 96 processes and 1024 open files. The container's Python must load OpenSSL 3.5 or newer; without it no command is signed.

## Home store

The home store lives in the folder named by `stateDir` (mode 0700; files 0600).

| Path | What it is |
|---|---|
| `state.db` | What cannot be rebuilt: bot credentials (only the sha256 of each bearer), machines, which machine owns which ledger and the highest position seen, pending commands and their fences, answer receipts, file records and grants (the tables of `media_store.MediaCatalog`: `blobs`, `blob_grants` with the type each realm stored, `remote_objects`, `proof_manifest`), chat receipts, preferences |
| `projection.db` | The newest accepted snapshot of each ledger. It can be deleted; the next snapshot fills it again, and until then the ledger shows `syncing` |
| `blobs/<sha256>` | Stored files, written once |

- A bot credential is `plain` or `commander` (a seat, with a push tier `A`, `B` or `C`) or `machine`. `POST /captain/api/credentials` with `{kind, label, csrf}` and `seatId` or `machineUid` (and `pushTier`) answers the bearer once. `GET` lists them without it. Minting, revoking, fencing a machine and assigning an epoch each need a fresh sign-in.
- `POST /bot/fleet/snapshot` takes `{session_nonce, snapshot}` from a machine credential, where the snapshot is `fleet/1`. The answer names the outcome, the ledger state, the highest position seen and any fences the machine still owes.
  - The first machine to send a ledger owns it. Any other machine that sends it, at any position or in an unknown format, is recorded as a claimer and freezes the ledger as `claimed_twice`; nothing else changes. The ledger stays frozen until every claimer has been fenced with `POST /captain/api/machines/{uid}/fence`. A fence also revokes the machine's credentials and drops its stream.
  - Fencing the owner while a claimer remains gives the ledger to the earliest claimer. The ledger then shows `syncing`, and takes no command, until that machine sends its own snapshot after the handover, even one equal to the snapshot already held. The old owner's unanswered card answers and rank edits are settled as `unverifiable` at that moment: the fenced machine can no longer report them, so the server does not know whether they applied and never calls them `voided` on its own. A later terminal receipt for one of them from the ledger's new owner replaces `unverifiable`. Fencing an owner with no claimer leaves its unanswered commands `unknown`.
  - A lower position in a new session, or the same position with another digest, freezes the ledger as `mismatch`. It stays so until `POST /captain/api/ledgers/{ledger}/assign-epoch` and a snapshot at that epoch or later. An unknown format is a `mismatch` that the next valid snapshot clears.
  - A frozen ledger never changes the state of another ledger on the same machine.
- A ledger state is one of `claimed_twice`, `mismatch`, `down`, `restarting`, `offline`, `stale`, `syncing`, `current`, in that order of precedence. A machine is `stale` after 45 seconds without word and `offline` after 180 seconds or 10 seconds after its stream closed. Only a request the machine itself makes counts as word; the keepalive lines the server writes on its command stream do not. `restarting` holds only until `grace_until`; then it is `down`.
  - A machine with no open stream is `syncing` for the 10 seconds after its stream closed, and for up to 45 seconds after a new session sent its first snapshot without yet opening a stream. A stream that closes ends that longer wait, also when it closes in the second the session began.
  - The once-a-second sweep sends a `fleets` event whenever a ledger state differs from the one the last `fleets` event showed, so a state that changes with time alone is announced, and an unchanged state is not announced twice.
- `/captain/events` also carries `preferences`, `fleets`, `answer` and `media` events before the `refresh` event with the same id. A `Last-Event-ID` beyond the server's count (a restart) gets one `reset_required` event first.

### Fleet commands

- A card answer, a rank edit and a proof fetch go to the owning machine as a signed command on its `/bot/fleet/commands` stream. The signature covers the canonical JSON header, which holds the sha256 of the payload. The envelope is `{header, payload, signature_hex}` and names no algorithm: the machine reads the algorithm from the key it pinned under the header's `key_id`. A card answer and a rank edit are stored beside a void-only fence with the request key `fence-<key>` (so up to 86 characters) and no expiry.
- The default algorithm is `mldsa87-ecdsa-p384-sha512`, the RFC 10073 composite `id-MLDSA87-ECDSA-P384-SHA512`: an ML-DSA-87 signature and an ECDSA P-384 signature over the same message, under the context `quarterdeck-command/2`, and both must verify. `ed25519` (RFC 8032) stays for a key rollover and for machines without OpenSSL 3.5. Both are signed through OpenSSL 3.5 or newer, with its defaults: hedged ML-DSA and a random ECDSA nonce. `signer.generate_keypair()` makes a fresh key pair.
- The signing key is the file named by `QD_SIGNING_KEY_FILE`: one JSON object `{"format": "command-signing-key/2", "alg": "mldsa87-ecdsa-p384-sha512", "private_key_hex": "<hex>"}` of at most 2048 bytes, a regular file with one link, owned by the service user, mode 0400. For the composite the key is the 32-byte ML-DSA-87 seed followed by the RFC 5915 `ECPrivateKey` of a P-384 key; for `ed25519` it is the 32-byte seed. A file that is there but fails this, a key on another curve, or an OpenSSL older than 3.5 stops the start. Without the variable or the file, `oneWayPolicy` is `read-only` and every command answers 403 `read_only_decisions`.
- A command is signed only after the session check, and a card answer needs a fresh sign-in. It is sent only when the ledger is `current`; otherwise the answer is 409 `ledger_not_current` with `ledgerState`. An answer to an older revision or offer is 409 `hold_superseded` with `currentRev`.
- The body of a card answer is exactly `{rev, offerHash, pick, note, requestKey, csrf}`. The same `requestKey` with the same payload for the same ledger and epoch answers the stored outcome and sends nothing again, even while `projection.db` is empty. With another payload, ledger or epoch it is 409 `key_conflict`. Two requests with one key that arrive at once (a double click) are one command: the key is recorded once, the second request waits for the receipt as the first does, and both get the same answer, `unknown` while there is no receipt. A rank edit and a proof fetch follow the same rule.
- A request without a session is refused as 401 before anything is said about its body.
- The machine posts `answer-receipt/1` to `/bot/fleet/answer-receipt`. The first terminal receipt for a request key is kept and a later one cannot replace it. `unverifiable` is not terminal: a terminal receipt from the machine that owns the ledger replaces it. A command still unanswered 30 seconds after it was signed gets its fence sent, and the ledger shows `syncing` until the machine answers the fence. A proof fetch has no fence: it is settled when the file arrives, or as `expired`.
- A fleet card shows the answer given to its current `rev` and `offerHash`, not one given to an earlier revision. That is the answer that resolved it (`applied` or `already_resolved`) when there is one, and otherwise the newest of its commands in flight and its receipts. A card that waits on the Captain stays in `queue`, and in the `actionableCount` of a `current` ledger, until its current revision has a resolving answer.

### Media

- `POST /bot/media` takes one file of at most 20 MiB as the request body. A seat's file goes to the realm `seat:<seat>`; a JPEG, PNG or WebP picture is stored without its metadata. A machine names `?request_key=` (the proof of a pending fetch, stored byte for byte and refused with 422 `proof_mismatch` when the sha256 differs) or `?ledger_id=` (a ledger it owns); its realm is `fleet:<ledger>`. A request key or ledger that is unknown gets the same 403 as one that belongs to another machine.
- `POST /captain/media` takes one file the owner picked, of at most 20 MiB, as the raw request body. The `csrf` value travels in the `X-Csrf-Token` header and the route takes no query; without the header, with a query or with an empty body it is 400 `bad_request`, and over the limit it is 413 `too_large`. The file goes to the realm `captain`, a picture loses its metadata, and the answer is `{sha256, mime, size, csrf}`. A seat holds the file only once a send names it in `attachments`.
- `HEAD /bot/media/{sha256}` answers 200 only when one of the caller's own realms holds the file, and the same 404 for a file that is absent or held by another realm.
- `GET /captain/media/{sha256}` needs a session and a grant in one named realm. `?realm=` names it (`seat:<seat>` for a file shown in that seat's thread, `fleet:<ledger>` for a proof); without it the realm is `captain`, the owner's own uploads. The file is looked up in that realm only, so what one seat stores or declares under a sha256 never changes what the owner gets for another realm's file; a file the named realm does not hold is 404. It honours one `Range` (206, or 416 with `Content-Range: bytes */<size>`). Every answer carries `X-Content-Type-Options: nosniff`, `Cross-Origin-Resource-Policy: same-origin` and the fixed `Content-Security-Policy` of the contract, which sandboxes the file and allows no script. The type comes from the first bytes of the file, never from the uploader. `?download=1` asks for an attachment with the stored bytes. An HTML file shown inline has every `<link>` and `<base>` tag, and every `<meta>` tag written before the last `http-equiv` in the file, renamed to the empty `<wbr>` element, so the page cannot open a connection before the policy applies; its length does not change.
- Where files are kept is chosen once at start by `QD_MEDIA_BACKEND`. Unset or `disk` keeps every file under `blobs/`. `s3` signs short-lived URLs for an S3-compatible store and needs `QD_R2_BUCKET`, a key id and a secret key, and an `http` or `https` origin in `QD_R2_PUBLIC_ENDPOINT` or `QD_R2_ENDPOINT`; `QD_R2_REGION` is optional. The key id comes from `QD_R2_ACCESS_KEY_ID_FILE` or `QD_R2_ACCESS_KEY_ID`, and the secret key from `QD_R2_SECRET_ACCESS_KEY_FILE` or `QD_R2_SECRET_ACCESS_KEY`, never both: a `_FILE` setting names a regular file owned by the service user with mode 0600 or 0400, and the shipped compose fragment uses only those, so no key is in the container's environment. Each endpoint that is set must be a bare origin: a lower-case host name or IPv4 address, an optional port from 1 to 65535, and no user name, path, query, space or semicolon. The region must match `[a-z0-9-]+`. Any other value, or `s3` with one of them missing or unreadable, stops the start. Files that come through qd-web itself (the owner's uploads, pictures, HTML and small text) stay under `blobs/` in the state folder, which is the one writable mount.
- With `s3`, a bot posts `{sha256, size, mime}` to `/bot/media/plan` (a machine adds the same `?request_key=` or `?ledger_id=` as above) and gets `{mode, url, headers, expiresIn}`. `mode` is `presigned` with a URL to `PUT` the bytes to, or `direct` when the file must come through `POST /bot/media` (always so on disk, for HTML, for a seat's JPEG, PNG or WebP picture, which must lose its metadata on the way, and for a machine's file with no pending fetch). After the `PUT` the bot posts `{}` to `/bot/media/{sha256}/complete`. Objects are stored under a key that names the realm, so two realms never share one. qd-web does not connect to the store unless `QD_R2_VERIFY_HEAD=1`: then `complete` first asks the store for the object (a signed `HEAD` to `QD_R2_ENDPOINT` with `x-amz-checksum-mode: ENABLED`) and answers 409 `upload_not_stored` unless its length and SHA-256 checksum match the plan, or 503 when the store cannot be reached. A `GET /captain/media/{sha256}` of a file kept in the store is a 307 to a URL signed for 300 seconds; `HEAD` is answered from the record and never redirects.
- The public door (`apps/server/door`) passes `/bot/media/plan` and `/bot/media/{sha256}/complete` to qd-web, so a bot behind the door can use `s3`.
- `media_rules.py` and `picture_clean.py` are the same bytes in `apps/server/qd-local`; a test compares them.
- `command_verify.py` is the same bytes in `packages/qd-cli/qd_cli`; a test there compares them.

## Files

- Shared with the approval app and taken unchanged: `auth_bridge.py`, `checker_adapter.py`, `security.py`, `approval_app.py`, `approval_security.py`, `invite_prompt.py`, `door_policy.py`, `qd_cards.py`, `qd_jmap.py`.
- Changed for qd-web: `application.py` (chat removed, one shared failure mapper), `cards.py` (chat receipts, answers, attachments), `live.py` (the state gate and the fixed event text), `mail_gateway.py` (owned by qd-web: the send line, incremental reads, read marks, and the chat envelope with its optional quote, attachments and forward origin), `server.py`.
- Specific to qd-web: `webapp.py` (the router), `bundle.py`, `mailstate.py`, `package_plan.py`, `chat_api.py` (chat rows, threads, send, forward, mark read) and `bot_list.py` (the `chat-bots.json` reader).
- The home store: `v2_store.py` (the two SQLite files and the state rules), `signer.py` (signing, key files and the command envelope), `command_verify.py` (the verifier the machines share: the OpenSSL loader, RFC 10073 and Ed25519 verification, and the key rules), `captain_v2.py` and `bot_routes.py` (the routes), `v2_http.py` (wiring, streaming and the media routes), `v2_live.py`, `v2_media.py` (the upload edge and the storage choice), `media_rules.py`, `picture_clean.py`, and from `apps/server/media_store` the files `backends.py`, `sigv4.py` and `exif_clean.py` (the file records, grants and signed URLs).

`application.ApprovalGate` is the approval app's in-process session gate, kept byte for byte because the frozen sample generators and the frozen answer suite build it. `server.py` never builds it: sessions are checked only through `auth_bridge.SocketApprovalGate`, and a test pins both facts.

## Tests

```sh
python3 -B -m unittest discover -s apps/server/qd-web/tests -p 'test_*.py'
python3 -B deploy/server_lane.py qd-web
```

The first line runs the suites from the repository. `tests/lane_paths.py` builds the package layout once in a temporary folder, with the same `assemble_qd_web` that the second line, the CI lane, uses.

The suites cover the routes, the static bundle, the server, the modules shared with the approval app, the mail budget, the package plan, the frozen answer samples and the cards. They use stand-ins for sign-in and mail. The `test_v2_*.py` suites cover the home store. `test_v2_properties.py` needs `hypothesis` and is skipped without it:

```sh
uvx --with hypothesis==6.170.36 python3 -B -m unittest apps/server/qd-web/tests/test_v2_properties.py
```

`test_home_pair.py` starts this server and `qd-local` on loopback ports, both serving the built app from `apps/quarterdeck/dist` (or the folder named by `QD_APP_DIST`), and asks both the same things over HTTP: the app page and its policy, the home routes, an upload sent beside a quote, an HTML proof, and a card answer. With `QD_CHROME` set it also drives the built app in the pinned browser against both. Sign-in and mail are the only stand-ins. It is skipped when the app is not built; with `QD_APP_DIST` set, a missing build or browser is a failure instead:

```sh
(cd apps/quarterdeck && npm run build)
QD_APP_DIST=apps/quarterdeck/dist python3 -B -m unittest apps/server/qd-web/tests/test_home_pair.py
```
