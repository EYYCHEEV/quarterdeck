# Plane A seat runtime: TLA+ model to code mapping

Files in this directory:

| File | Purpose |
| --- | --- |
| `SpoolWaiterReceipts.tla` | Model of the Plane A spool, waiter, receipt and reply protocol (spec Sections 6.1, 6.2, 6.5). |
| `SpoolWaiterReceipts.cfg` | Bounds, 7 required invariants (plus `TypeOK` and `GraceHeldUntilLock`), 2 liveness properties. |
| `SpoolWaiterReceiptsBroken.tla` | Full standalone copy with one deliberate bug in the reply path. |
| `SpoolWaiterReceiptsBroken.cfg` | Same bounds and invariants, no liveness. TLC must fail on `OwedClearedOnlyWithDurableReply`. |

The `.tla` and `.cfg` files carry no comments by repo rule. All explanation lives here.
Python names below are relative to `packages/qd-cli/`.

## 1. Variables

| TLA+ variable | Meaning | Implementation |
| --- | --- | --- |
| `receipt` | Home store receipt per `captain_chat` id: `None`, `Sent`, `Delivered`, `Read`. | `qd_cli/home.py`: `HomeStore`, `DirHomeStore` (receipt apply). |
| `owed` | Home store set of chats still owed a reply. Orthogonal to `receipt`. | `qd_cli/home.py`: `HomeStore`, `DirHomeStore` (reply apply clears ids named in `answers[]`). |
| `homeReplies` | Replies durably saved by the home store. Each element is the `answers[]` set of one reply. | `qd_cli/home.py`: `HomeStore`, `DirHomeStore`. |
| `receiptMax` | History variable: highest receipt the home store ever showed per chat. Used only by `MonotonicReceipts`. | None (proof device). |
| `spool` | Ids of published, not yet collected files in `spool/`. | `qd_cli/seat_dir.py`: `SeatDir.publish_spool`, `atomic_publish`. Collected by `qd_cli/delivery.py`: `gc_spool`. |
| `published` | History variable: every id ever published into `spool/`. Used by `NoLostMessage` and the liveness properties. | None (proof device). |
| `outbox` | Durable `outbox/` content: `delivered` receipts, `read` receipts, `reply` envelopes (each reply is its `answers[]` set). | `qd_cli/seat_dir.py`: `SeatDir.publish_outbox`, `atomic_publish`. Drained by `qd_cli/waiter.py`: `Waiter.drain_outbox`. |
| `journal` | Journal records as five sets: `offer <<gen, inv, msg>>`, `failed <<gen, inv, reason>>`, `read <<gen, msg>>`, `done <<gen, msg>>`, `answer <<gen, msg>>`. | `qd_cli/journal.py`: `Journal.append`, `Journal.append_many`, `Journal.load`, `JournalState`. |
| `gen` | Content of the `gen` file. | `qd_cli/seat_dir.py`: `SeatDir.bump_gen`. |
| `genMax` | History variable: highest `gen` ever written. Used only by `MonotonicGen`. | None (proof device). |
| `owner` | Runtime incarnation recorded in the `owner` file (stands for `pid` plus `start_time`). | `qd_cli/seat_dir.py`: `SeatDir.write_owner`. |
| `grace` | The `grace` file exists (planned restart in progress). | `qd_cli/seat_dir.py`: `SeatDir.write_grace`, `SeatDir.clear_grace`. |
| `waiterGen` | Per waiter process slot: the gen it recorded when it acquired the lock, or `-1` when that process is not running. | `qd_cli/waiter.py`: `Waiter.acquire`, `Waiter.step`. |
| `lock` | `waiter.lock`: kernel `flock` holder plus the gen in the metadata the holder wrote. | `qd_cli/waiter.py`: `Waiter.acquire`. Read by `qd_cli/seat_dir.py`: `SeatDir.probe_lock`. |
| `phase` | Runtime control state: `down`, `idle` (between invocations), `running`, `post` (normal completion, confirmation hooks pending), `failed` (abnormal termination, `Stop` pending). | Runtime owned. Observed by `qd_cli/hooks.py`: `session_start`, `pre_invocation`, `post_invocation`, `stop`. |
| `inv` | Invocation number inside the current gen (stands for `inv_id`). | `qd_cli/hooks.py`: `pre_invocation` (`inv_id` is `<turn_id>-i<invocationNum>` from the hook payload). |
| `wake` | A turn trigger is pending: the count-only line `qd: N new (U urgent)` was printed, or the runtime just started. | `qd_cli/waiter.py`: `Waiter.step` (prints and exits). Consumed by the runtime calling `qd_cli/hooks.py`: `pre_invocation`. |
| `confirming` | Program counter of the confirmation code: the chat whose `read` receipt is already in `outbox/` while `read <gen> <msg_id>` is not yet journaled. | `qd_cli/delivery.py`: `confirm_read` (between `SeatDir.publish_outbox` and `Journal.append`), reached from `qd_cli/hooks.py`: `settle_offers` and from `qd_cli/reply.py`: `mark_read`. |
| `replyPend` | Program counter of `qd reply`: the `answers[]` of a reply already in `outbox/` while its `answer` records are not yet journaled. | `qd_cli/reply.py`: `reply` (between `SeatDir.publish_outbox` and `Journal.append`). |
| `transcript` | `(gen, inv)` pairs present in `transcriptPath`. | Runtime owned. Read by `qd_cli/hooks.py`: `transcript_invocations`, which matches the offer marker row `[qd offer gen=G inv=I count=N]` in `SYSTEM_MESSAGE` rows only. |
| `outcome` | Terminal outcome per `(gen, inv)`: `running`, `ok`, `USER_CANCELED`, `ERROR`. | Runtime owned. `qd_cli/hooks.py`: `stop` records every ending other than `NO_TOOL_CALL` as `inv_failed`; `settle_offers` treats an invocation as normal when its marker is in the transcript and it has no `inv_failed` record. |
| `handedOff` | Ids whose body entered a normally completed invocation in any gen (what the conversation history durably contains). | Runtime transcript. Read by `qd_cli/hooks.py`: `settle_offers`. Bounds what `qd_cli/reply.py`: `resolve_answers` may name. |
| `used` | Fault budget spent so far: `crash`, `kill`, `fail`, `restart`. | None (adversary bound). Matches the fault injection points of the Layer D tests. |
| `fences` | Number of fence bumps charged to each id. | `qd_cli/hooks.py`: `reconcile_offers`. |
| `unconfirmed` | Ids whose fence cap is exhausted (`Wake path unconfirmed`). | `qd_cli/hooks.py`: `reconcile_offers`. |

Derived operators that correspond to code:

| TLA+ operator | Implementation |
| --- | --- |
| `Backlog` | `qd_cli/waiter.py`: `Waiter.backlog`. `qd_cli/delivery.py`: `wake_items`, `pending_items`. `qd_cli/journal.py`: `JournalState.retry_ids`. |
| `Inject` | `qd_cli/hooks.py`: `offer_pending`. `qd_cli/delivery.py`: `pending_items`. |
| `Unfinished`, `Confirmable`, `HandoffOk` | `qd_cli/hooks.py`: `settle_offers`. |
| `Fenceable` | `qd_cli/hooks.py`: `reconcile_offers`. `qd_cli/journal.py`: `JournalState.fences`, `MAX_FENCES`. |
| `Recoverable` | `qd_cli/delivery.py`: `recover_answers`. |
| `Replyable` | `qd_cli/reply.py`: `turn_candidates`, `resolve_answers`, `owed`. |
| `Stale`, `Live` | `qd_cli/waiter.py`: `Waiter.owner_matches`, called first in `Waiter.step` (1 s owner and gen poll). |

## 2. Actions

| TLA+ action | What it models | Implementation |
| --- | --- | --- |
| `HomeSend` | Home store commits a Captain chat: `Sent`, added to `owed`. | `qd_cli/home.py`: `HomeStore`, `DirHomeStore` (send). |
| `NoticeEnqueue` | `sfleet` publishes a `fleet_notice` straight into `spool/` (`qd seat enqueue`). Not in the requested action list, added so notices have a source. | `qd_cli/seat_dir.py`: `SeatDir.publish_spool`. |
| `SessionStart` | Runtime (re)start: `gen + 1`, new `owner`, first turn pending. Also stands for the `PreInvocation` owner change branch after a resume. | `qd_cli/hooks.py`: `session_start`, `sync_owner`. `qd_cli/seat_dir.py`: `SeatDir.bump_gen`, `SeatDir.write_owner`. |
| `WaiterArm` | `flock` acquire and metadata write. Clears `grace` (in the code the restart driver does that with `qd seat grace --clear` once it sees the lock). Second disjunct: loser with a same gen holder is a no-op (`ALREADY_ARMED`). With a stale gen holder the action is disabled until `WaiterStaleExit`. | `qd_cli/waiter.py`: `Waiter.acquire`. `qd_cli/seat_dir.py`: `SeatDir.try_lock`, `SeatDir.write_lock_meta`. `qd_cli/cli.py`: `cmd_grace` (`SeatDir.clear_grace`). |
| `WaiterFetchPublish` | Publish a new chat into `spool/`, then queue the `delivered` receipt in `outbox/`. | `qd_cli/waiter.py`: `Waiter.fetch_home`, `Waiter.queue_delivered`. `qd_cli/seat_dir.py`: `SeatDir.publish_spool`, `SeatDir.publish_outbox`. |
| `WaiterWakeExit` | Local backlog found: release the lock, print the count-only line, exit. | `qd_cli/waiter.py`: `Waiter.backlog`, `Waiter.check_wake`, `Waiter.step`. |
| `WaiterStaleExit` | Owner or gen mismatch seen on the 1 s poll: silent exit. | `qd_cli/waiter.py`: `Waiter.owner_matches`, `Waiter.step`. |
| `WaiterKill` | `SIGKILL` of the waiter. The kernel releases the `flock`. | None (fault). |
| `OutboxFlush` | Home store applies one outbox item. Receipts only move up. A reply moves every id in `answers[]` to `Read`, clears it from `owed`, and the flush cleanup journals `answer` before the outbox file is deleted. | `qd_cli/waiter.py`: `Waiter.drain_outbox`. `qd_cli/home.py`: `HomeStore`, `DirHomeStore`. `qd_cli/delivery.py`: `record_reply_answers`. |
| `RecoverAnswers` | `PreInvocation` step 1: journal the missing `answer` records of replies still in `outbox/`. Recovery from an already flushed reply happens inside `OutboxFlush`. | `qd_cli/delivery.py`: `recover_answers`, called first in `qd_cli/hooks.py`: `pre_invocation`. |
| `PreInvocationReconcile` | `PreInvocation` step 3. Finalize normally completed same gen offers (`read` receipt to `outbox/` first, then journal; `done` for notices). Then fence every other unfinished offer: `gen + 1` while the per id cap allows, else flag `unconfirmed`. | `qd_cli/hooks.py`: `reconcile_offers`, `settle_offers`. `qd_cli/delivery.py`: `finish_offer`. `qd_cli/seat_dir.py`: `SeatDir.bump_gen`. |
| `PreInvocationOffer` | `PreInvocation` step 5. Inject every unoffered item, journal `offer`, body enters the transcript, invocation starts. Third disjunct: the hook dies after journaling and before body delivery (charged to the crash budget). First disjunct: nothing to inject, the wake is consumed. | `qd_cli/hooks.py`: `pre_invocation`, `open_turn`, `offer_pending`. |
| `InvocationComplete` | Invocation terminates normally. | Runtime. Seen by `qd_cli/hooks.py`: `post_invocation`, `stop`. |
| `InvocationFail` | Invocation terminates with `USER_CANCELED` or `ERROR`. | Runtime. Seen by `qd_cli/hooks.py`: `stop`. |
| `PostInvocationOutboxRead` | Durably publish the idempotent `read` receipt. | `qd_cli/hooks.py`: `post_invocation`, `settle_offers`. `qd_cli/delivery.py`: `confirm_read`. `qd_cli/seat_dir.py`: `SeatDir.publish_outbox`. |
| `PostInvocationJournalRead` | Append `read <gen> <msg_id>`. A crash between the two steps is a reachable state. | `qd_cli/delivery.py`: `confirm_read`, `record`. `qd_cli/journal.py`: `Journal.append`. |
| `NoticeDone` | Append local-only `done <gen> <msg_id>` for a confirmed notice. | `qd_cli/hooks.py`: `settle_offers`. `qd_cli/delivery.py`: `finish_offer`. |
| `StopHook` | After a failure: append `inv_failed <gen> <inv_id> <reason>`. After normal completion: runs once every confirmation is finished. Back to `idle`. | `qd_cli/hooks.py`: `stop`. |
| `ReplyOutboxCommit` | `qd reply` step 1: reply envelope with `answers[]` durably in `outbox/`. | `qd_cli/reply.py`: `reply`, `resolve_answers`. `qd_cli/seat_dir.py`: `SeatDir.publish_outbox`. |
| `ReplyJournalAnswer` | `qd reply` step 2: append `answer <gen> <msg_id> <client_id>`. | `qd_cli/reply.py`: `reply`. `qd_cli/journal.py`: `Journal.append`. |
| `RuntimeCrash` | Runtime process dies. In-flight invocation, hook and reply steps are lost. Every durable file stays. | None (fault). |
| `HookCrash` | A hook or `qd reply` process dies mid-step while the runtime survives. Not in the requested action list, added so the same gen finalize path of `PreInvocationReconcile` is reachable. Shares the crash budget. | None (fault). |
| `GraceRestart` | Spec 6.5 step 1 and 3: write `grace`, `gen + 1`, stop runtime and waiter. Relaunch is `SessionStart`. `grace` is cleared only by `WaiterArm`. | `qd seat grace`: `qd_cli/cli.py`: `cmd_grace`. `qd_cli/seat_dir.py`: `SeatDir.write_grace`, `SeatDir.bump_gen`. Clear: `qd seat grace --clear` (`SeatDir.clear_grace`), run by the restart driver after `qd seat status` shows `lock.current_gen`. |
| `SpoolGC` | Remove `answer`ed chats and `done` notices from `spool/`. | `qd_cli/delivery.py`: `gc_spool`, `resolved`. |
| `Done` | Terminal stuttering step in quiescent states, so TLC reports no deadlock. | None. |

## 3. Invariants and properties

| Name | Statement |
| --- | --- |
| `SingleWaiterPerGen` | No two live waiter processes recorded the same gen, and every live waiter is the `flock` holder with matching metadata. |
| `NoLostMessage` | Every id ever published is still in `spool/` or is completed (`answer` for chat, `done` for notice). The home store shows `Delivered` or higher only for published ids. |
| `NoDuplicateConfirmedInGen` | At most one `offer` per `(gen, msg)`. Every `read` or `done` of the current gen has exactly one transcript appearance in that gen. |
| `NoFalseReadOnFailedInv` | `read`, `done`, a queued `read` receipt, the in-flight confirmation and home `Read` all require an offer whose exact `(gen, inv)` is in the transcript and completed normally (or, for home `Read`, a saved reply naming the id). An `inv_failed` invocation never counts as normal. |
| `MonotonicReceipts` | The home receipt never drops below the highest value it ever had (`receiptMax` history variable). |
| `OwedClearedOnlyWithDurableReply` | Home `owed` is cleared only by a saved reply naming the id. Every journal `answer` has a durable reply naming the id in `outbox/` or in the home store. Stated over durable state only, because a crash may happen at any instant. |
| `MonotonicGen` | `gen` never drops below its highest value (`genMax` history variable). No record, lock metadata or waiter carries a gen above the current one. |
| `EventuallyDelivered` | For every chat: it is infinitely often not `Sent`. With `MonotonicReceipts` this equals `Sent ~> Delivered or Read`. |
| `EventuallyResolvedOrFenced` | For every published id: infinitely often it is completed, or its handoff is confirmed in the current gen (`read`), or it is flagged `unconfirmed`. Because `published` only grows this equals `published ~> (resolved or fenced out)`. |

The two liveness properties are written as `[]<>` formulas because TLC then needs one behavior graph
instead of three. The `~>` forms were also checked in a scratch copy and hold (same 140,266 states, 31 s).

## 4. Fairness assumptions

`Spec == Init /\ [][Next]_vars /\ Fairness`. Every conjunct is weak fairness. No fairness is assumed
for `HomeSend`, `NoticeEnqueue`, `ReplyOutboxCommit` (the agent may stay silent, which the product shows
as `Quiet since`), `SpoolGC`, `WaiterKill`, `InvocationFail`, `RuntimeCrash`, `HookCrash`, `GraceRestart`.

| Conjunct | Why it holds in the implementation |
| --- | --- |
| `WF_vars(SessionStart)` | Environment assumption. A runtime that is down is relaunched: `sfleet ops restart` step 4 does it, and after a crash the `Waiter down` signal carries the recovery command. `session_start` runs synchronously at launch and does only local file writes. |
| `WF_vars(\E w \in Waiters : WaiterArm(w))` | With the runtime up and the lock free, an arm attempt always follows: `stop` returns `continue` once, `pre_invocation` appends the arm reminder after `SeatDir.probe_lock`, and the omp extension respawns the lock holder. `SeatDir.try_lock` is a non-blocking `flock`, so an attempt on a free lock succeeds. A refusal to arm is surfaced as `arm_failed` (`qd_cli/hooks.py`: `stop`, `continuing`), outside this model. |
| `WF_vars(\E w \in Waiters, m \in Chat : WaiterFetchPublish(w, m))` | `Waiter.fetch_home` runs on every tick of `Waiter.run`, which has no idle timeout, and retries with 1 s to 60 s backoff without exiting. Assumes the home store is eventually reachable. |
| `WF_vars(\E w \in Waiters : WaiterWakeExit(w))` | `Waiter.backlog` is a local scan that runs first on every tick and never waits for the home store. |
| `WF_vars(\E w \in Waiters : WaiterStaleExit(w))` | `Waiter.owner_matches` compares `owner` pid, start time and `gen` every 1 s. |
| `WF_vars(OutboxFlush)` | `Waiter.drain_outbox` runs on every tick and on reconnect while armed. Assumes the home store is eventually reachable. |
| `WF_vars(RecoverAnswers)` | First statement of `pre_invocation` after the journal load. Local file I/O only. |
| `WF_vars(PreInvocationReconcile)` | Step 3 of `pre_invocation`. Straight line local code with bounded work. Also assumes the runtime starts an invocation after a wake, which is the Tier A wake contract. |
| `WF_vars(PreInvocationOffer)` | Step 5 of the same hook run. |
| `WF_vars(InvocationComplete)` | Runtime assumption: an invocation terminates. Runtimes enforce invocation and token limits. Every non-normal ending is `InvocationFail` or a crash, both budgeted. |
| `WF_vars(\E m \in Chat : PostInvocationOutboxRead(m))` | `post_invocation` and the zero tool path of `stop` call `settle_offers` for every confirmed offer. Local I/O, under 200 ms. |
| `WF_vars(\E m \in Chat : PostInvocationJournalRead(m))` | Next statement of `settle_offers` after the durable publish. |
| `WF_vars(\E m \in Notice : NoticeDone(m))` | Same loop of `settle_offers`, notice branch. |
| `WF_vars(StopHook)` | The runtime calls `Stop` at every turn end. `stop` is local and bounded. |
| `WF_vars(ReplyJournalAnswer)` | `reply` continues to `Journal.append` right after `SeatDir.publish_outbox` returns. |

## 5. Running TLC

TLC resolves `-config` relative to the directory of the `.tla` file, so pass the bare `.cfg` name.
`-metadir /tmp/qd-tlc` puts TLC's scratch files in the container's own temp folder; without it the
pinned wrapper fails under rootless Docker with `TLC could not make a directory /work/states/...`.
With the pinned container wrapper `run-tlc` (on the dev host: `/data/poweruser/tools/tla/run-tlc`),
from the repo root:

```
run-tlc formal/SpoolWaiterReceipts.tla -config SpoolWaiterReceipts.cfg -metadir /tmp/qd-tlc
run-tlc formal/SpoolWaiterReceiptsBroken.tla -config SpoolWaiterReceiptsBroken.cfg -metadir /tmp/qd-tlc
```

`python3 -B tools/ci/check_static.py --tlc` runs both lines and requires the first to pass and the
second to fail on `OwedClearedOnlyWithDurableReply`. `QD_TLC_RUNNER` names another wrapper.

Without the wrapper (TLC 2.19, `tla2tools.jar`), from `formal/`:

```
java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -config SpoolWaiterReceipts.cfg SpoolWaiterReceipts.tla
java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -config SpoolWaiterReceiptsBroken.cfg SpoolWaiterReceiptsBroken.tla
```

Expected for `SpoolWaiterReceipts`: exit code `0`,
`Model checking completed. No error has been found.`,
`442638 states generated, 140266 distinct states found, 0 states left on queue.`, depth 37,
about 16 s inside TLC and under 18 s wall with one worker.

Expected for `SpoolWaiterReceiptsBroken`: exit code `12`,
`Error: Invariant OwedClearedOnlyWithDurableReply is violated.`, a 9 state trace, about 6 s wall.

Checked bounds (`CONSTANTS` in both `.cfg` files):

| Constant | Value | Bounds |
| --- | --- | --- |
| `NumChat` | 1 | `captain_chat` ids (`c1`). |
| `NumNotice` | 1 | `fleet_notice` ids (`n1`). |
| `NumWaiters` | 2 | Waiter process slots racing for `waiter.lock`. |
| `MaxCrash` | 1 | `RuntimeCrash`, `HookCrash` and the hook death branch of `PreInvocationOffer`, together. |
| `MaxKill` | 1 | `WaiterKill`. |
| `MaxFail` | 1 | `InvocationFail`. |
| `MaxRestart` | 1 | `GraceRestart`. |
| `MaxFence` | 1 | Fence bumps per id before it is flagged `unconfirmed` (spec value is 3). |
| `MaxFaults` | 2 | Total faults of all four kinds in one behavior. |

Every pair of faults is explored. Two failures on the same id exhaust `MaxFence = 1`, so both the
`gen + 1` redelivery branch and the `unconfirmed` cap branch are reachable. TLC action coverage shows
every action taken at least once.

## 6. What the broken variant proves

`SpoolWaiterReceiptsBroken.tla` differs from the model in exactly one place: the two reply steps are
swapped. `ReplyJournalAnswer` runs first and appends `answer` (local debt cleared), `ReplyOutboxCommit`
runs second. Bounds and invariants are identical.

TLC stops at the first state after the early `answer` append: the journal says the chat is answered
while no reply exists in `outbox/` or in the home store. That state is the crash window. The reply
body exists only in process memory (`replyPend`), `RuntimeCrash` and `HookCrash` are both enabled
there, and after either one nothing can ever recreate the reply: `Recoverable` is empty,
the chat is no longer `Replyable`, `SpoolGC` may delete it, and the home store keeps it in `owed`
forever. This shows that `OwedClearedOnlyWithDurableReply` fails exactly when the R2 ordering
(durable `outbox/` commit before `answer`) is violated, and that the invariant in the correct model is
not vacuous.

The `HookCrash` at state 8 of the reported trace is only the shortest route back to `idle` in a
breadth first search. With `MaxFaults = 0` the same invariant fails on an 11 state trace with no
fault at all. With the invariant weakened to tolerate a live `qd reply` process
(`f[2] \in replyPend`), TLC still fails, and the trace then ends with
`ReplyJournalAnswer` followed by `RuntimeCrash`. All other invariants hold in the broken variant
(142,586 distinct states), so the reported violation is always this one.

## 7. Sanity checks that the properties are not vacuous

Each row is a one line mutation of a scratch copy of the correct model, run with the same bounds.

| Mutation | TLC result |
| --- | --- |
| `HandoffOk` ignores the invocation outcome (Read after `USER_CANCELED` or `ERROR`). | `NoFalseReadOnFailedInv` violated, 7 states. |
| `WaiterArm` acquires without checking the `flock` holder. | `SingleWaiterPerGen` violated, 4 states. |
| `FlushDelivered` writes `Delivered` unconditionally. | `MonotonicReceipts` violated, 10 states. |
| `SpoolGC` removes handed off but unanswered items. | `NoLostMessage` violated, 6 states. |
| `Inject` re-offers items already offered in the gen. | `NoDuplicateConfirmedInGen` violated, 12 states. |
| `BumpGen` rewinds `gen` to 1. | `MonotonicGen` violated, 4 states. |
| `FlushRead` clears `owed`. | `OwedClearedOnlyWithDurableReply` violated, 9 states. |
| `WF_vars(OutboxFlush)` removed. | `EventuallyDelivered` violated. |
| `WF_vars(WaiterWakeExit)` removed. | `EventuallyResolvedOrFenced` violated. |
| `Backlog` no longer wakes on `inv_failed` offers. | `EventuallyResolvedOrFenced` violated. |
| Fencing disabled. | `EventuallyResolvedOrFenced` violated. |

## 8. Deviations from the spec

1. Checked instance is 1 chat plus 1 notice. With 2 chats plus 1 notice the full fault budget does not
   finish in minutes (more than 1.6 million states with `MaxFaults = 1`). The fault free instance
   (`NumChat = 2`, `MaxFaults = 0`) was checked in a scratch run: 61,951 distinct states, all
   invariants and both liveness properties hold in 12 s. That run covers replies whose `answers[]`
   names one chat or both.
2. Generation scoped history is projected away. On every gen bump the model drops `offer`,
   `inv_failed` and `read` records and the `transcript` and `outcome` entries of older gens, because
   R3 forbids any reader from using them. `done` and `answer` are kept forever. The real journal is
   append-only. The consequence is that the model cannot express a bug that matches an offer against
   an older generation. Without this projection the state space is about 8 times larger.
3. `handedOff` keeps the one cross generation fact that still matters: which ids already entered a
   normally completed invocation. It justifies home `Read` after a later gen bump and bounds what the
   agent can reply to.
4. Normal completion needs positive evidence. `PreInvocationReconcile` finalizes an offer only when
   its `(gen, inv)` is in the transcript and `outcome` is `ok`. An offer with neither `inv_failed` nor
   a recorded normal completion (for example `Stop` died before appending `inv_failed`) is fenced.
   The spec text only names the two clear cases. In `qd_cli` the durable source is the pair the spec
   names: the offer marker in the transcript and no `inv_failed` record. A `Stop` hook that dies after
   a cancel and before it appends `inv_failed` is therefore a double fault the code does not fence.
5. The waiter backlog also counts an item whose current gen offer is marked `inv_failed`, until the
   item is flagged `unconfirmed`. This is what makes a failed offer heal without a manual turn and
   keeps the wake loop bounded. Spec 6.2 step 3 is ambiguous on this point. The code does the same in
   `JournalState.retry_ids`.
6. `turn_open` and `turn_close` are not modeled. `qd reply` always names explicit ids
   (`--to` semantics), so the auto population rule is out of scope. Replies with `answers: []` are not
   modeled.
7. `phase = "idle"` means between invocations. `qd reply` runs there. The zero tool `Stop`
   confirmation and `PostInvocation` share the same three confirmation actions. `StopHook` after a
   normal completion only ends the invocation bracket.
8. `SessionStart` stands for both a cold start and the `PreInvocation` owner change after a resume.
   A graceful restart therefore costs two gen bumps (`GraceRestart`, then `SessionStart`).
9. `WaiterFetchPublish` is one atomic step. The window between the spool publish and the `delivered`
   receipt enqueue is not modeled.
10. `OutboxFlush` of a reply applies it at the home store, journals `answer` and deletes the outbox
    file in one step. A flush needs a running waiter. The inline flush of `qd reply` and `qd read` is
    not modeled. A home store outage is only visible as a period without flush or fetch steps.
11. `MaxFence` is 1 in the checked instance, the spec cap is 3. The cap is per id. A fence bump is
    charged to every unfinished item it covers.
12. Faults share one total budget (`MaxFaults`) on top of the per kind caps.
13. Symmetry is broken by construction: chats are sent in index order, a new waiter process takes the
    lowest free slot, `WaiterArm` happens between invocations, and `GraceRestart` starts only when no
    hook or reply step is in flight (a forced stop mid-turn is `RuntimeCrash`).
14. A wake with nothing to inject starts no modeled invocation. An invocation without offers has no
    effect on the protocol.
15. Not modeled: `beat`, `arm_failed`, `grace` expiry and all wall clock alarms, urgent versus routine
    coalescing, Tier B and Tier C pulls (`qd inbox`, `qd read`), redelivery counters, the text of the
    count-only line (reduced to the `wake` flag).
16. Liveness covers delivery and handoff. It does not claim that `owed` is eventually cleared, because
    replying is the agent's choice.
17. A chat answered inside its offering invocation is collected from `spool/` at once. The code still
    publishes its `read` receipt and appends `read` when that invocation is confirmed
    (`JournalState.read_due`). The model keeps the chat in `spool/` until `SpoolGC`, so it reaches the
    same records by the ordinary confirmation actions.
18. `qd reply --to` refuses an id that names a `fleet_notice` in `spool/`. The model only lets a reply
    name chats.
