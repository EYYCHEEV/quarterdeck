# Message delivery through the spool and hooks

A Captain chat message or a fleet notice reaches the agent as data injected by a hook, and is marked `read` (chat) or `done` (notice) only after the runtime's transcript shows the handoff.

## Sub-features

- Atomic publish into `spool/`; readers ignore dotfiles and deliver each `id` once.
- `SessionStart` bumps `gen` and writes `owner`.
- `PreInvocation` injects pending items, records `offer <gen> <turn_id> <inv_id> <msg_id>`, and redelivers after a failed handoff with `redelivery: n`.
- `PostInvocation` and a zero-tool `Stop` record `inv_ok <gen> <inv_id>` and confirm from the transcript: a `read` receipt file first, then the `read` line; `done` for a notice. The transcript row must be finished (`"status":"DONE"` or `"COMPLETED"`); a `RUNNING` row or a row with no `status` confirms nothing.
- `Stop` with any reason other than `NO_TOOL_CALL` records `inv_failed` and confirms nothing.
- An offer with no `inv_ok`, or with no finished transcript row, is fenced at the next `PreInvocation`: `fence <gen> <msg_id>`, then `gen` goes up and the message is offered again.
- A normal `Stop` with no waiter asks once for `qd seat arm`, unless the payload says `"fullyIdle":false`. A `Stop` whose payload says `"continuationActive":true` writes `arm_failed` and asks no more.

## How to get to it (user POV)

The Captain sends a chat message, or `sfleet` publishes a notice file into the seat's `spool/`. The agent sees it at the start of its next invocation as a system message that begins `[qd offer gen=G inv=I count=N]`, followed by one JSON line per message.

## Driving it with the `qd` command

```sh
qd seat hook SessionStart <<< '{}'
qd seat enqueue --kind captain_chat --id m-1 --text "hello"
qd seat hook PreInvocation <<< '{"invocationNum":0,"transcriptPath":"/tmp/t.jsonl"}'
```

Copy each `injectSteps[].systemMessage.systemMessage` into the transcript file as `{"type":"SYSTEM_MESSAGE","status":"DONE","content":"<text>"}`, one JSON object per line, then:

```sh
qd seat hook PostInvocation <<< '{"invocationNum":0,"transcriptPath":"/tmp/t.jsonl"}'
cat "$QD_SEAT_DIR/journal"
ls "$QD_SEAT_DIR/outbox"
```

Proof: the journal has `offer 1 t1-1 t1-1-i0 m-1`, `inv_ok 1 t1-1-i0` and `read 1 m-1`, and `outbox/` holds one receipt whose `state` is `read`. To prove the failure path, skip the transcript step, send `Stop` with `"terminationReason":"USER_CANCELED"`, run `PreInvocation` again, and see `fence 1 m-1` in the journal, `gen` go up by one, `"redelivery":1` in the injected line, and no `read` line for the old `gen`.

## Gotchas

- The hook finds the seat from `QD_SEAT_DIR` or `QD_SEAT`. Without either it prints `{}` and a line on standard error.
- The hook finds the runtime from `QD_OWNER_PID` and `QD_OWNER_START`, or by walking up past `sh` and `bash`. Run from a different shell and the owner changes, which bumps `gen`. That is the resume rule, not a bug.
- A hook waits at most 60 ms for the seat. While another `qd` process holds it longer, the hook prints `{}` and `qd: hook <Event> failed: SeatBusyError` on standard error.
- After three fences a message gets one final offer. If that fails too it is not offered again until the runtime restarts, even when another message bumps `gen`; `qd seat status` lists it under `wake_unconfirmed`.
- At most 32 messages are injected per invocation; the rest follow in the next one.
