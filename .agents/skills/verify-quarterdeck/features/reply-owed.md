# Replies, read marks and owed messages

`qd reply` answers the Captain. A Captain message stays owed until a durably saved reply names it. `qd read` is the manual way to mark messages for runtimes without hooks.

## Sub-features

- `qd reply --to id1,id2 <text>` records exactly those ids in `answers[]`.
- Without `--to`, `answers[]` is filled in only when exactly one unanswered Captain message was offered in the open turn; with none or several it stays empty and a hint goes to standard error.
- The reply file is committed to `outbox/` before `answer <gen> <msg_id> <client_id>` is journaled; a crash in between is repaired from the outbox.
- `qd read <ids>` writes a `read` receipt then the `read` line for chat, and `done` for a notice. With a home store set it sends those receipts at once and prints `"flushed":true`.
- `qd owed` lists Captain messages in the spool with no `answer` line.

## How to get to it (user POV)

The agent reads the injected message, which ends with `Answer Captain chat with: qd reply --to <id> "<markdown>"`, and runs that command as a tool call inside the same turn.

## Driving it with the `qd` command

After the delivery steps in [seat-delivery.md](seat-delivery.md):

```sh
qd owed
qd reply "All checks are green."
qd owed
cat "$QD_SEAT_DIR/journal"
ls "$QD_SEAT_DIR/outbox"
```

Proof: the first `qd owed` prints `{"owed":["m-1"]}`; the reply prints `{"answers":["m-1"],...}`; the second prints `{"owed":[]}`; the journal ends with `answer 1 m-1 <client_id>`; `outbox/` holds a `reply` file listing `m-1`; the `m-1` file is gone from `spool/`. For the two-message rule, enqueue `m-1` and `m-2` before `PreInvocation`, run `qd reply "x"` and see `"answers":[]` and both ids still owed.

## Gotchas

- With no home store configured (`QD_HOME_DIR` or `--home-dir`), `"flushed"` is `false` and the reply waits in `outbox/` for a waiter with a home store. That is the offline path, not a failure.
- `--to` takes chat ids as given, even ones not in the spool. A wrong id clears nothing locally. An id that names a fleet notice is refused with exit `2` and nothing is written, also after the notice was marked `done` and left `spool/`.
- `qd read` exits `1` and lists ids it could not find under `missing`. Without a home store `"flushed"` is `false` and the receipts wait in `outbox/`.
- A fleet notice never appears in `answers[]`.
- A chat answered inside the invocation that offered it leaves `spool/` at once; its `read` receipt and `read` line still follow at `PostInvocation` or `Stop`, after the `answer` line.
