# The single waiter and seat health

`qd seat arm` is the background process that wakes an idle agent. Exactly one holds `waiter.lock` per seat. It prints one count-only line and exits when something is waiting; it never prints message text.

## Sub-features

- `flock` on `waiter.lock`; a second waiter for the same `gen` prints `ALREADY_ARMED` and exits `0`.
- A holder from an older `gen` exits on its next poll and the new waiter takes the lock within 1.5 s.
- Local backlog first: a notice in `spool/` wakes the agent even when the home store is down.
- An offer whose invocation was cancelled or failed wakes the agent again, at most three times per message.
- Routine notices wait 3 s to batch; a chat message or an urgent notice wakes at once.
- Outbox drain and home store fetch with 1 s to 60 s backoff, without exiting, on a thread of their own: a home store that hangs delays neither the local wake nor `beat`.
- `beat` touched every 5 s; `qd seat status` reports `up`, `down`, `unconfirmed` or `restarting`, and while `down` names the command that brings the waiter back in `recovery`.

## How to get to it (user POV)

The agent starts `qd seat arm` as a background task once per turn, first, before it composes or sends a reply. The `PreInvocation` reminder tells it to, or the `Stop` hook's `{"decision":"continue","reason":"Start background qd seat arm once before idling."}`. A person looks at `qd seat status`.

## Driving it with the `qd` command

```sh
qd seat hook SessionStart <<< '{}'
qd seat arm --poll-s 0.1 > /tmp/waiter.out & waiter=$!
qd seat status
qd seat arm
qd seat enqueue --kind fleet_notice --id n-1 --text "Decision needed" --urgent
wait "$waiter"; cat /tmp/waiter.out
```

Proof: the first status shows `"waiter":"up"` and `"lock":{"current_gen":true,...}`; the second `arm` prints `ALREADY_ARMED`; the waiter output is exactly `qd: 1 new (1 urgent)`. For recovery: start a waiter, `kill -9` it, and `qd seat status` must show `"waiter":"down"` while `waiter.lock` still exists; a new `qd seat arm` then holds the lock.

## Gotchas

- At startup, with no `owner` file or a dead owner process, the waiter takes the live runtime it runs under as owner and bumps `gen`. With no live runtime it prints `OWNER_STALE` on standard error and exits `2`. An armed waiter whose owner dies later exits `0` and prints nothing. Run `SessionStart` or `PreInvocation` first.
- Pending items already offered in the current `gen` do not wake the waiter again, unless that invocation ended in `inv_failed`; then the waiter wakes for it until the message has been fenced three times. Use a new message id for each wake you want to see.
- `--coalesce-s` and `--poll-s` exist for tests; the defaults are 3 s and 1 s.
- A waiter that cannot take the lock within 1.5 s exits `75` and prints nothing on standard output.
- `qd seat grace --seconds 45` writes `grace` and bumps `gen`; status then says `restarting` until the time passes or `qd seat grace --clear` runs.
