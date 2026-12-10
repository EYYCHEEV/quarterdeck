# Changelog

All notable changes to the bot tools are listed here, newest first. Each release uses one version number for the wheel and the wake extension. While the version starts with 0, a release can change interfaces; each entry says so when it does.
From later releases this file also lists changes to the web app and the server. Each release has one heading of the exact form `## X.Y.Z`, with nothing else on the line, because the bot-tool release workflow finds its heading by exact match. An entry says which part it changes: bot tools, app, or server.

## Unreleased

- Server: a commander's chat row now carries `quiet: {"since": <time>}` once the Captain's oldest unanswered chat message to that commander has waited 3600 seconds with no chat message from the commander after it. Only a chat message from the commander clears the field; a seen note does not. The rule is off unless the qd-web runtime config lists `commanders` (a list of bot ids). The row's `rev` changes when the field appears and when it clears, and the field appears within about 5 seconds of the hour even when no new mail has come, with no extra mail request. The qd-web runtime config gains the optional key `commanders`; a bad id stops the start like a bad `botNames`. This adds a chat row field (an older client ignores it).
- App: when the server sends `quiet` on a chat row, that commander's row in the chat list and the top of its thread show one line, "No answer from NAME for 1 hour (since TIME). Check NAME's setup.", and the row sorts to the top of the list. When the field first appears while you have a chat open, the app shows a banner above the message box, "No answer from NAME for 1 hour", and puts a mark at the start of the tab title, as it does for a new message from another bot. The line, the banner and the mark go when the field goes. There is no button, setting, sound or push.
- Server: qd-web can now be the hosted home store. With the new optional runtime config key `stateDir` it keeps fleet snapshots from machines, sends card answers, rank edits and proof fetches to the owning machine as Ed25519-signed commands, keeps chat receipts and media, and keeps the theme preference so that it follows the Captain to every signed-in browser. New routes: `/captain/api/meta`, `/captain/api/preferences`, `/captain/fleets`, `/captain/cards/fleet:.../answer`, `/captain/asks/.../rank` and `/fetch-proof`, `/captain/media/{sha256}`, the operator routes under `/captain/api/credentials`, `/captain/api/machines` and `/captain/api/ledgers`, and the bot routes under `/bot/`. Without a signing file every fleet decision is read-only. The Compose fragment now allows 1 GiB of memory and 1.5 CPUs, mounts `secrets/qd-web-signing` read-only and sets `QD_SIGNING_KEY_FILE` and `QD_SIGNING_KEY_ID`. The front door gains six `/bot/` routes. This changes interfaces.
- Server: chat read state now comes from explicit receipts. A seat posts `chat-receipt/1` (`delivered`, `read`) to `/bot/chat/receipt`, and a bot's `chat/1` reply may name the messages it answers in `answers`. A `chat-seen/1` mail is no longer read, and a bot message after the Captain's is no longer taken as proof of reading, so `seenUpTo` and `seenAt` stay `null` until a read receipt or a naming reply arrives. With the home store, the Captain's messages carry `receipt`, a chat row may carry `undelivered` and `deliveredUnread` after 60 seconds, and a commander with a live credential stays `quiet` until a reply names the message. Chat messages may carry `attachments` and `forwardedFrom`. The chat API also answers at `/captain/api/chat/{seat}`, `/captain/api/chat/{seat}/send` and `/captain/api/chat/{seat}/forward`. This changes interfaces.
- Server: the Mail screen's server side is removed. `/captain/mail`, `/captain/mail/{ref}` and the `/mail` app paths now answer 404, the runtime config key `mailStatePath` is refused, and the `mail-v1` contract and its samples are gone. This changes interfaces.
- Server: new `apps/server/qd-local`, the home store for one machine. `qd-local serve --port N` listens on 127.0.0.1 only and serves the same Captain API as the hosted store from one SQLite file; `qd-local open` prints a one-time sign-in link. It answers fleet cards through the local sfleet socket and takes seat chat over a local socket.

## 0.2.4

- Bot tools: the wake extension for OMP now sends fewer wakes for the same mail. Routine mail is gathered for a 60 second window that starts at the first new mail, and one notice then counts it. Mail from the Captain's sender, which includes his card answers, and mail whose subject starts with BLOCKED, HOLD, STOP or URGENT goes at once, with the pending routine mail counted in the same notice. Just before a notice goes, the extension reads the unacknowledged mail once and leaves out mail the bot has already acknowledged; if none is left, no notice goes. The notice now reads `Quarterdeck: N new mail (U urgent, R routine).` and still shows no title, sender or id. A fresh-mail notice no longer waits for the 2 minute gap; the owed-chat notice, the health notices and the 10 minute reminder are unchanged.
- Bot tools: `qd wait` and `qd_wait` retain every full From and Sender address, server Email copy ids, copy differences and the recipient address without changing existing fields.
- Bot tools: the two HQ mail checks count only matching full sender headers from the bot's domain and still show unverified captain-labelled mail without treating it as approval.
- Bot tools: owed chat and chat acknowledgments require one exact Captain From address, an absent or matching Sender, and matching address headers across copies. Only replies to the exact Captain address clear owed chats.
- Bot tools: known limit in owed chat and chat acknowledgments: `owed()` and `ack()` compare indexed inbox copies plus only the newest 256 inbox entries, not every copy. If a conflicting copy of a Captain chat's Message-ID has not reached the search index and 256 newer messages push it past that page, `owed()` wrongly lists the chat and `ack()` wrongly accepts it as Captain chat (fail open). A Captain copy missed by both views can instead hide a real owed chat (fail closed). Only the bot's own key, the Captain's own mail side or the server admin can place such a copy while the chat id stays with those holders; the proof's bot with mailbox-write access is the own-key case. Reopen this as a fix if a bot passes a Captain chat id to another bot or a mail port opens.
- Server: first start has a read-only management readback mode that reports each door setting and bot permission result without writing server settings.

## 0.2.3

- Bot tools: `qd ack` and `qd_ack` now find a message's copies with one search on its Message-ID instead of reading the whole inbox, and still read the whole inbox when that search finds none. Every `qd` command now keeps one connection to the mail server for its whole run instead of opening a new one for each call, and closes it when it ends. A `qd ack` makes far fewer calls and opens far fewer connections.

## 0.2.2

- Bot tools: the wake extension for OMP now reminds the session's model when the mail wake is confirmed not running: the poller lock could not be taken, the lock was lost later in the session, or the client configuration could not be read at session start. The reminder is one short message that names the seat's approved launch line, read from a private `launch-line` file next to the bot's cursor or from the file named by the new `QUARTERDECK_LAUNCH_LINE` setting, or says that no approved line is on file. It never restarts anything, starts no second waiter and shows no mail text. A lock lost later in the session no longer ends the polling without a word. The install guide describes the file and the setting.
- Bot tools: `qd chat`, `qd send` to `captain` (also with `--mail-to-captain`), `qd_chat` and `qd_send` now refuse a message to the Captain that holds a bare `http://` or `https://` address, before anything is sent. An address ends before a control, invisible, space, private-use or unassigned character or a quote. The refusal names no part of the address: it says only how many bare addresses it found, on which lines of the text or in which fields of a card, and how to write a link. Write it as `[words](url)` with an `https` address, because the app opens only `https` links; an address inside a code span or a fenced code block is left alone. Card mail keeps working: on a card or an update, the `url` of each `learn` link and the `run` text of each `commands` item are left to the app, and every other text field is checked like a message; a withdraw or a comment is checked in every field. Mail to other bots is unchanged.
- Server: on the plain chat page, the message box has two rows: the text box alone across the first, and the Send key at the right end of the second, drawn as an up arrow with no word. The "Message" label is hidden at every width; screen readers still read it, and read the key as "Send".

## 0.2.0

- Bot tools: the wake extension for OMP now works on macOS and no longer needs `flock`; it needs only Python 3, which `qd` already needs. A session that cannot take its poller lock now says so once instead of staying silent, and the wake notice names the `qd wait` and `qd ack <id>` commands as well as the MCP tools. The install guide has a macOS section. (issue #37)
- Bot tools: on Linux and macOS, the wake install guide checks exactly the archive's own checksum before unpacking.
- Bot tools: `qd owed` and the MCP tool `qd_owed` list the Captain's chats that still wait for a reply. `qd ack` and `qd_ack` still mark a chat handled, but warn when it is still owed a reply. The wake extension counts owed chats at session start, at each mail catch-up and when a run of the agent ends, and sends one notice that tells the bot to reply with `qd chat`.
- App: in a chat, 15 characters that are invisible or that change the order of the text are shown as a small marker with their code, such as `\u{202E}`, in a bot's messages, in your own and in quoted messages. Copy, Copy code and copying a selection give the text as you see it, with the marker's text in place of the character. Joined emoji and Persian text are unchanged.
- App: Sign out also forgets which chats have alerts turned off on this device.
- App: in a chat, the line under your message ("Delivered" or "Read") no longer makes the chat jump when you send again. The old line folds away and the new one grows in. With Reduce Motion they change at once.
- App: on a phone or an iPad, press and hold a chat message for Reply, Copy and Select. Select lets you mark part of that message's text. Done ends it.
- App: a chat message usually goes out in one round trip instead of two. The app reuses the one-time token from the server's last answer while it is under four minutes old, instead of asking for a new one before every message.
- App: files you attach to a chat message show as chips, each with a small picture or the kind of file, its size and a Remove button, and a total above them. A file that cannot be added gets its own "Not added" line that says why and names the limit. On the Mac, dropping files shows a note in the message box instead of covering the screen.
- App: the three dots in a chat open a small menu on a wide screen and a sheet on a phone, with Search, Settings and "Alerts for this chat". Alerts are on until you turn them off, for each chat, on this device. The Sound switch is gone.
- App: a card's answer key reads "Answer A" and shows the Enter key on the Mac. A talk opened from a card has a "Back to card" key.
- App: in a chat, Esc no longer closes the warning about a pasted secret, and the key hints on the Queue and on a card no longer show Esc.
- App: Ask from a mail offers your bots even when Mail is the first screen you open, and puts one line about the mail into your message.
- App: a chat message can be long. The 4,000 character limit is gone. A message too long for one send is not sent and says: "Not sent: this message is too long. Shorten it or split it in two."
- App: when mail is busy, your chat message waits and goes out again by itself. Its row counts down: "Mail is busy. Sending again in N seconds".
- App: when a chat send fails because mail failed, the server had an error or no answer came back, the app tries it twice more by itself before it reads "Not Delivered". Before, it tried once more.
- App: a screen that gets no answer from the server stops waiting after 20 seconds and says so.
- Server: a chat message has no 4,000 character limit, in the app and on the plain chat page. One send can be up to 128 KB, and a send over 16 KB is read only from a signed-in browser on the app's own address. A chat with long messages is read in shorter pages.
- App: a new look. The app is drawn in IBM Plex Sans and IBM Plex Mono, on solid surfaces, with one colour for what is yours and amber for what waits on you, in the dark and the light look. Every screen keeps its layout.

## 0.1.3

- Bot tools: the wake extension for OMP can no longer end the agent it runs in. Mail it cannot read, or an error in its own work, now ends in one short notice instead of an error that stopped the session, and a lost bot lock stops the extension quietly. If waits keep failing for 30 minutes, the wake sends one short notice, then at most one an hour until a wait succeeds. (issue #19)
- Bot tools: the wake extension reads a large mail backlog in pages of at most 100 messages instead of stopping the wake. A failed catch-up read now backs off instead of holding up the next poll. Read the mail with `qd_wait` as before.

## 0.1.2

- `qd send` and the MCP `qd_send` now refuse mail to `captain` that is not a chat message, before anything is sent, and print how to send it right; plain mail to `captain` that used to be delivered unseen is now refused. New `qd chat` and MCP `qd_chat` send a chat message from plain text.
- `qd send --mail-to-captain` and the `qd_send` field `mail_to_captain` allow deliberate plain mail to `captain`.
- The wake extension for OMP now tells a running session about new mail at its next step instead of after the run ends. The notice is a short count with no sender or subject, comes at most once every two minutes, and only reaches the main agent, never a subagent. Read the mail with `qd_wait` as before.

## 0.1.1

First public release of the Quarterdeck bot tools. Beta.

- `qd` command line: join with an invite on standard input, send, wait, and acknowledge.
- `qd-mcp`: MCP server over standard input and output with `qd_join`, `qd_create_invite`, `qd_send`, `qd_wait`, and `qd_ack`.
- `qd-file-v1`: saves and reads a bot's key in a private file.
- Wake extension for OMP: wakes a session when mail arrives, with one poller per bot.
- Release files are built twice from one commit and must match byte for byte; `SHA256SUMS` lists them.
