# Plane A seat runtime: TLA+ model to code mapping

Files in this directory:

| File | Purpose |
| --- | --- |
| `SpoolWaiterReceipts.tla` | Model of the Plane A spool, waiter, receipt and reply protocol (spec Sections 6.1, 6.2, 6.5). |
| `SpoolWaiterReceipts.cfg` | Bounds, 7 required invariants (plus `TypeOK` and `GraceHeldUntilLock`), 1 action property (`NoOfferPastCap`), 2 liveness properties. |
| `SpoolWaiterReceiptsCap.cfg` | Same model and properties with `MaxFail = 2` and `MaxFaults = 3`, bounds at which an offer past the fence cap is reachable. Run on demand (Section 5). |
| `SpoolWaiterReceiptsBroken.tla` | Full standalone copy with one deliberate bug in the reply path. |
| `SpoolWaiterReceiptsBroken.cfg` | Same bounds and invariants as `SpoolWaiterReceipts.cfg`, no action or liveness property. TLC must fail on `OwedClearedOnlyWithDurableReply`. |

The `.tla` and `.cfg` files carry no comments by repo rule. All explanation lives here.
Python names below are relative to `packages/qd-cli/`.

The home store boundary: `receipt`, `owed` and `homeReplies` are state of the Quarterdeck home server,
which is not in this repository. `qd_cli/home.py` holds only the transport. `HomeStore` is the two call
protocol (`fetch`, `send`). `DirHomeStore` lists `to-seat/*.json` and writes each sent envelope to
`from-seat/<sha256(id)>.json`; it keeps no receipt, no `owed` set and no reply state, and applies
nothing. `HomeSend` and the home half of `OutboxFlush` are therefore assumptions about the server.
The only code that plays them is the test double `tests/support.py`: `HomeModel`.

## 1. Variables

| TLA+ variable | Meaning | Implementation |
| --- | --- | --- |
| `receipt` | Home store receipt per `captain_chat` id: `None`, `Sent`, `Delivered`, `Read`. | Home server, not in this repository. Test double: `tests/support.py`: `HomeModel.receipts`. The seat only emits the receipt envelopes (`qd_cli/envelope.py`: `receipt_envelope`). |
| `owed` | Home store set of chats still owed a reply. Orthogonal to `receipt`. | Home server, not in this repository. Test double: `HomeModel.owed` (a reply clears the ids named in `answers[]`). The seat's own view is `qd_cli/delivery.py`: `owed_ids`. |
| `homeReplies` | Replies durably saved by the home store. Each element is the `answers[]` set of one reply. | Home server, not in this repository. Test double: `HomeModel.replies`. With `DirHomeStore` the saved form is the file in `from-seat/`. |
| `receiptMax` | History variable: highest receipt the home store ever showed per chat. Used only by `MonotonicReceipts`. | None (proof device). |
| `spool` | Ids of published, not yet collected files in `spool/`. | `qd_cli/seat_dir.py`: `SeatDir.publish_spool`, `atomic_publish`. Collected by `qd_cli/delivery.py`: `gc_spool`. |
| `published` | History variable: every id ever published into `spool/`. Used by `NoLostMessage` and the liveness properties. | None (proof device). |
| `outbox` | Durable `outbox/` content: `delivered` receipts, `read` receipts, `reply` envelopes (each reply is its `answers[]` set). | `qd_cli/seat_dir.py`: `SeatDir.publish_outbox`, `atomic_publish`. Drained by `qd_cli/delivery.py`: `flush_outbox`. |
| `journal` | Journal records as five sets: `offer <<gen, inv, msg>>`, `failed <<gen, inv, reason>>`, `read <<gen, msg>>`, `done <<gen, msg>>`, `answer <<gen, msg>>`. | `qd_cli/journal.py`: `Journal.append`, `Journal.append_many`, `Journal.load`, `JournalState`. The real journal also holds `turn_open`, `turn_close`, `inv_ok` (see `outcome`), `fence` (see `fences`) and `reply` (the contents a client id is bound to, deviation 23). |
| `gen` | Content of the `gen` file. | `qd_cli/seat_dir.py`: `SeatDir.bump_gen`. |
| `genMax` | History variable: highest `gen` ever written. Used only by `MonotonicGen`. | None (proof device). |
| `owner` | Runtime incarnation recorded in the `owner` file (stands for `pid` plus `start_time`). | `qd_cli/seat_dir.py`: `SeatDir.write_owner`. |
| `grace` | The `grace` file exists (planned restart in progress). | `qd_cli/seat_dir.py`: `SeatDir.write_grace`, `SeatDir.clear_grace`. |
| `waiterGen` | Per waiter process slot: the gen it recorded when it acquired the lock, or `-1` when that process is not running. | `qd_cli/waiter.py`: `Waiter.acquire`, `Waiter.step`. Before it acquires, `Waiter.claim_owner` checks the stored owner (deviation 19). |
| `lock` | `waiter.lock`: kernel `flock` holder plus the gen in the metadata the holder wrote. | `qd_cli/waiter.py`: `Waiter.acquire`. Read by `qd_cli/seat_dir.py`: `SeatDir.probe_lock`. |
| `phase` | Runtime control state: `down`, `idle` (between invocations), `running`, `post` (normal completion, confirmation hooks pending), `failed` (abnormal termination, `Stop` pending). | Runtime owned. Observed by `qd_cli/hooks.py`: `session_start`, `pre_invocation`, `post_invocation`, `stop`. |
| `inv` | Invocation number inside the current gen (stands for `inv_id`). | `qd_cli/hooks.py`: `pre_invocation` (`inv_id` is `<turn_id>-i<invocationNum>` from the hook payload). |
| `wake` | A turn trigger is pending: the count-only line `qd: N new (U urgent)` was printed, or the runtime just started. | `qd_cli/waiter.py`: `Waiter.step` (prints and exits). Consumed by the runtime calling `qd_cli/hooks.py`: `pre_invocation`. |
| `confirming` | Program counter of the confirmation code: the chat whose `read` receipt is already in `outbox/` while `read <gen> <msg_id>` is not yet journaled. | `qd_cli/delivery.py`: `confirm_read` (between `SeatDir.publish_outbox` and `Journal.append`), reached from `qd_cli/hooks.py`: `settle_offers` and from `qd_cli/reply.py`: `mark_read`. |
| `replyPend` | Program counter of `qd reply`: the `answers[]` of a reply already in `outbox/` while its `answer` records are not yet journaled. | `qd_cli/reply.py`: `reply` (between `SeatDir.publish_outbox` and `Journal.append`). |
| `transcript` | `(gen, inv)` pairs present in `transcriptPath`. | Runtime owned. Read by `qd_cli/hooks.py`: `transcript_invocations`, which matches the offer marker row `[qd offer gen=G inv=I count=N]` only in `SYSTEM_MESSAGE` rows whose `status` is `DONE` or `COMPLETED` (`FINISHED_STEPS`), and keeps for each pair the ids of the `N` offer rows that follow the marker. A `RUNNING` row, or a row with no `status`, is not in the set. `settle_offers` confirms an offer only when its own id is in that list, so a marker whose row was cut short confirms nothing it does not list. |
| `outcome` | Terminal outcome per `(gen, inv)`: `running`, `ok`, `USER_CANCELED`, `ERROR`. | Runtime owned. `ok` is the journal record `inv_ok <gen> <inv_id>`, written by `qd_cli/hooks.py`: `complete_invocations` from `post_invocation` and from a `stop` whose `terminationReason` is `NO_TOOL_CALL`. Every other ending is `inv_failed`, written by `stop`. `running` is neither record. `qd_cli/journal.py`: `JournalState.handed_off` is true only with `inv_ok` and without `inv_failed`. |
| `handedOff` | Ids whose body entered a normally completed invocation in any gen (what the conversation history durably contains). | Runtime transcript. Read by `qd_cli/hooks.py`: `settle_offers`. In the model it bounds `Replyable` through `Seen(m)`. The code enforces a weaker bound: `qd_cli/reply.py`: `resolve_answers` refuses an id named with `--to` that is neither a chat in `spool/` nor an id with a `read` or `answer` record (deviation 21). |
| `used` | Fault budget spent so far: `crash`, `kill`, `fail`, `restart`. | None (adversary bound). Matches the fault injection points of the Layer D tests. |
| `fences` | Number of fence bumps charged to each id. | Journal records `fence <gen> <msg_id>`, written by `qd_cli/hooks.py`: `reconcile_offers` before it bumps `gen`. Read as `qd_cli/journal.py`: `JournalState.fenced`. |
| `unconfirmed` | Ids that got their final offer: offered once more after the fence cap was reached, and not offered again until a restart (`Wake path unconfirmed`). | `qd_cli/journal.py`: `JournalState.final_offer`, `last_offers`, `capped_ids`. The alarm subset is `wake_unconfirmed` (final offer made and still unfinished). |

Derived operators that correspond to code:

| TLA+ operator | Implementation |
| --- | --- |
| `Backlog` | `qd_cli/waiter.py`: `Waiter.backlog`. `qd_cli/delivery.py`: `wake_items`, `pending_items`. `qd_cli/journal.py`: `JournalState.retry_ids`, `capped_ids`. |
| `Inject` | `qd_cli/hooks.py`: `offer_pending`, which offers a bounded batch of it per invocation (deviation 22). `qd_cli/delivery.py`: `pending_items`, which leaves out `capped_ids`. |
| `Unfinished`, `Confirmable`, `HandoffOk` | `qd_cli/hooks.py`: `settle_offers`. `qd_cli/journal.py`: `JournalState.unsettled`, `handed_off`. |
| `Fenceable` | `qd_cli/hooks.py`: `reconcile_offers`. `qd_cli/journal.py`: `JournalState.fenceable`, `MAX_FENCES`. |
| `Recoverable` | `qd_cli/delivery.py`: `recover_answers`. |
| `Replyable` | The code never checks `Seen(m)`. Without `--to`, `qd_cli/reply.py`: `turn_candidates` lists the unanswered chats in `spool/` that were offered in the open turn of the current gen, and `resolve_answers` uses that list only when it holds exactly one id. With `--to`, `resolve_answers` refuses notices (deviation 18) and refuses with `unknown_chat_id` an id that is neither a chat in `spool/` nor in `JournalState.known_chats` (deviation 21). `qd_cli/delivery.py`: `owed_ids` is the seat's list of unanswered chats in `spool/`. |
| `Stale`, `Live` | `qd_cli/waiter.py`: `Waiter.owner_matches`, called first in `Waiter.step` (1 s owner and gen poll). |

## 2. Actions

| TLA+ action | What it models | Implementation |
| --- | --- | --- |
| `HomeSend` | Home store commits a Captain chat: `Sent`, added to `owed`. | Home server, not in this repository. The seat first sees the chat in `HomeStore.fetch`. Test double: `tests/support.py`: `HomeModel`. |
| `NoticeEnqueue` | `sfleet` publishes a `fleet_notice` straight into `spool/` (`qd seat enqueue`). Not in the requested action list, added so notices have a source. | `qd_cli/seat_dir.py`: `SeatDir.publish_spool`. |
| `SessionStart` | Runtime (re)start: `gen + 1`, new `owner`, first turn pending, `unconfirmed` emptied. Also stands for the `PreInvocation` owner change branch after a resume and for the owner rebind of `qd seat arm`. | `qd_cli/hooks.py`: `session_start`, `sync_owner`. `qd_cli/waiter.py`: `Waiter.claim_owner`. `qd_cli/seat_dir.py`: `SeatDir.bump_gen`, `SeatDir.write_owner`. |
| `WaiterArm` | `flock` acquire and metadata write. Clears `grace` (in the code the restart driver does that with `qd seat grace --clear` once it sees the lock). Second disjunct: loser with a same gen holder is a no-op (`ALREADY_ARMED`). With a stale gen holder the action is disabled until `WaiterStaleExit`. | `qd_cli/waiter.py`: `Waiter.acquire`. `qd_cli/seat_dir.py`: `SeatDir.try_lock`, `SeatDir.write_lock_meta`. `qd_cli/cli.py`: `cmd_grace` (`SeatDir.clear_grace`). |
| `WaiterFetchPublish` | Publish a new chat into `spool/`, then queue the `delivered` receipt in `outbox/`. | `qd_cli/waiter.py`: `Waiter.fetch_home`, `Waiter.queue_delivered`, run off the main loop by `Waiter.pump_home` (`qd_cli/home.py`: `HomeCall`). `qd_cli/seat_dir.py`: `SeatDir.publish_spool`, `SeatDir.publish_outbox`. |
| `WaiterWakeExit` | Local backlog found. One atomic step in the model. The code order is: write the count-only line to stdout and flush it, then release the lock, then exit. While that write blocks on a full stdout pipe the waiter still holds `waiter.lock`, so a second `qd seat arm` of the same gen prints `ALREADY_ARMED` and no other waiter can arm before the line is out. | `qd_cli/waiter.py`: `Waiter.backlog`, `Waiter.check_wake` (write, flush), `Waiter.step`, then the `finally` of `Waiter.run` (`Waiter.release`). |
| `WaiterStaleExit` | Owner or gen mismatch seen on the 1 s poll: silent exit. | `qd_cli/waiter.py`: `Waiter.owner_matches`, `Waiter.step`. |
| `WaiterKill` | `SIGKILL` of the waiter. The kernel releases the `flock`. | None (fault). |
| `OutboxFlush` | Home store applies one outbox item. Receipts only move up. A reply moves every id in `answers[]` to `Read`, clears it from `owed`, and the flush cleanup journals `answer` before the outbox file is deleted. | Seat half: `qd_cli/delivery.py`: `flush_outbox` (send, then `record_reply_answers` inside the seat mutex, then delete), called by `qd_cli/waiter.py`: `Waiter.drain_outbox` and by the inline flush of `qd_cli/reply.py`: `flush_inline`, `flush_reads`. Home half (receipt moves, `owed` cleared): home server, not in this repository; test double `HomeModel.send`. |
| `RecoverAnswers` | `PreInvocation` step 1: journal the missing `answer` records of replies still in `outbox/`. Recovery from an already flushed reply happens inside `OutboxFlush`. | `qd_cli/delivery.py`: `recover_answers`, called first in `qd_cli/hooks.py`: `pre_invocation`. |
| `PreInvocationReconcile` | `PreInvocation` step 3. Finalize normally completed same gen offers (`read` receipt to `outbox/` first, then journal; `done` for notices). Then fence every other unfinished offer that has not had its final offer: charge one fence to each and `gen + 1`. | `qd_cli/hooks.py`: `reconcile_offers`, `settle_offers`. `qd_cli/delivery.py`: `finish_offer`. `qd_cli/journal.py`: `Journal.append_many` (`fence`). `qd_cli/seat_dir.py`: `SeatDir.bump_gen`. |
| `PreInvocationOffer` | `PreInvocation` step 5. In the model: inject every unoffered item that is not capped, journal `offer`, body enters the transcript, invocation starts. The code injects a bounded batch of those items per invocation, urgent first: at most 32 items (`MAX_OFFERS`), stopping before a row that no longer fits in 262144 characters of rows (`MAX_INJECT_CHARS`). The first row always goes, and a row carries at most 65536 characters of text (`MAX_TEXT_CHARS`). An item left out gets no `offer` record and stays eligible for the next `PreInvocation` (deviation 22). An item offered with its fence cap already reached joins `unconfirmed`. Third disjunct: the hook dies after journaling and before body delivery (charged to the crash budget). First disjunct: nothing to inject, the wake is consumed. | `qd_cli/hooks.py`: `pre_invocation`, `open_turn`, `offer_pending`, `offer_row`. |
| `InvocationComplete` | Invocation terminates normally. | Runtime. Recorded as `inv_ok` by `qd_cli/hooks.py`: `complete_invocations`, called from `post_invocation` and `stop`. |
| `InvocationFail` | Invocation terminates with `USER_CANCELED` or `ERROR`. | Runtime. Seen by `qd_cli/hooks.py`: `stop`. |
| `PostInvocationOutboxRead` | Durably publish the idempotent `read` receipt. | `qd_cli/hooks.py`: `post_invocation`, `settle_offers`. `qd_cli/delivery.py`: `confirm_read`. `qd_cli/seat_dir.py`: `SeatDir.publish_outbox`. |
| `PostInvocationJournalRead` | Append `read <gen> <msg_id>`. A crash between the two steps is a reachable state. | `qd_cli/delivery.py`: `confirm_read`, `record`. `qd_cli/journal.py`: `Journal.append`. |
| `NoticeDone` | Append local-only `done <gen> <msg_id>` for a confirmed notice. | `qd_cli/hooks.py`: `settle_offers`. `qd_cli/delivery.py`: `finish_offer`. |
| `StopHook` | After a failure: append `inv_failed <gen> <inv_id> <reason>`. After normal completion: runs once every confirmation is finished. Back to `idle`. | `qd_cli/hooks.py`: `stop`, which runs `end_turn` and `close_turn` inside the seat mutex. After a normal completion it also appends `inv_failed <gen> <inv_id> unconfirmed` for every offer of the turn that `settle_offers` could not confirm, so the item is offered again and counts in the waiter backlog (deviation 5). It asks for the arm turn only when the payload does not say `fullyIdle: false`, and records `arm_failed` only when the payload says `continuationActive: true`. A `Stop` that cannot take the seat mutex within 60 ms (`HOOK_MUTEX_WAIT_S`) writes a pending-stop marker, `.stop-<gen>-<turn_id>.json` in the seat folder, without the mutex (`defer_stop`, `SeatDir.defer_stop`) and then fails as before. `reconcile_stops` finishes it inside the mutex with the same `close_turn`: the next hook of any kind runs it, and so does every waiter step before `check_wake` (`qd_cli/waiter.py`: `Waiter.reconcile_stops`). A marker of another gen, or of a turn that is no longer open, is removed and changes nothing. |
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
| `NoOfferPastCap` | Action property. While an id stays in `unconfirmed`, no step journals a new `offer` for it. Only `SessionStart` and `GraceRestart` empty `unconfirmed`. |
| `EventuallyDelivered` | For every chat: it is infinitely often not `Sent`. With `MonotonicReceipts` this equals `Sent ~> Delivered or Read`. |
| `EventuallyResolvedOrFenced` | For every published id: infinitely often it is completed, or its handoff is confirmed in the current gen (`read`), or it is flagged `unconfirmed`. Because `published` only grows this equals `published ~> (resolved or fenced out)`. |

The two liveness properties are written as `[]<>` formulas because TLC then needs one behavior graph
instead of three. The `~>` forms were checked in a scratch copy of the previous revision of the model
and held there. They were not run again for this revision.

## 4. Fairness assumptions

`Spec == Init /\ [][Next]_vars /\ Fairness`. Every conjunct is weak fairness. No fairness is assumed
for `HomeSend`, `NoticeEnqueue`, `ReplyOutboxCommit` (the agent may stay silent, which the product shows
as `Quiet since`), `SpoolGC`, `WaiterKill`, `InvocationFail`, `RuntimeCrash`, `HookCrash`, `GraceRestart`.

| Conjunct | Why it holds in the implementation |
| --- | --- |
| `WF_vars(SessionStart)` | Environment assumption. A runtime that is down is relaunched: `sfleet ops restart` step 4 does it, and after a crash the `Waiter down` signal carries the recovery command. `session_start` runs synchronously at launch and does only local file writes. |
| `WF_vars(\E w \in Waiters : WaiterArm(w))` | With the runtime up and the lock free, an arm attempt always follows: `stop` returns `continue` once, `pre_invocation` appends the arm reminder after `SeatDir.probe_lock`, and the omp extension respawns the lock holder. `SeatDir.try_lock` is a non-blocking `flock`, so an attempt on a free lock succeeds. A refusal to arm is surfaced as `arm_failed` (`qd_cli/hooks.py`: `stop`, on `continuationActive: true`), outside this model. An arm attempt whose stored owner is dead and that has no live runtime above it exits 2 with `OWNER_STALE` (`Waiter.claim_owner`), also outside this model. |
| `WF_vars(\E w \in Waiters, m \in Chat : WaiterFetchPublish(w, m))` | `Waiter.pump_home` starts `Waiter.home_cycle` on its own thread whenever none is in flight and a backoff is due. `Waiter.run` has no idle timeout, and `fetch_home` retries with 1 s to 60 s backoff without exiting. Assumes the home store is eventually reachable and that a call to it eventually returns: one stalled call blocks later home calls of that waiter, never the local scan. |
| `WF_vars(\E w \in Waiters : WaiterWakeExit(w))` | `Waiter.backlog` is a local scan that runs first on every tick. `Waiter.step` waits at most `WaiterConfig.home_wait_s` (0.25 s) for the home thread, so a stalled home store delays neither the scan nor the 5 s `beat`. |
| `WF_vars(\E w \in Waiters : WaiterStaleExit(w))` | `Waiter.owner_matches` compares `owner` pid, start time and `gen` every 1 s. |
| `WF_vars(OutboxFlush)` | `Waiter.drain_outbox` runs in every `Waiter.home_cycle` while armed. Assumes the home store is eventually reachable and that a call to it eventually returns. |
| `WF_vars(RecoverAnswers)` | First statement of `pre_invocation` after the journal load. Local file I/O only. |
| `WF_vars(PreInvocationReconcile)` | Step 3 of `pre_invocation`. Straight line local code with bounded work. Also assumes the runtime starts an invocation after a wake, which is the Tier A wake contract. |
| `WF_vars(PreInvocationOffer)` | Step 5 of the same hook run. |
| `WF_vars(InvocationComplete)` | Runtime assumption: an invocation terminates. Runtimes enforce invocation and token limits. Every non-normal ending is `InvocationFail` or a crash, both budgeted. |
| `WF_vars(\E m \in Chat : PostInvocationOutboxRead(m))` | `post_invocation` and the zero tool path of `stop` call `settle_offers` for every confirmed offer. Local I/O, under 200 ms. A hook waits at most 60 ms (`HOOK_MUTEX_WAIT_S`) for the seat mutex and then fails with `SeatBusyError`; the next hook run retries, which assumes the mutex is not held forever. |
| `WF_vars(\E m \in Chat : PostInvocationJournalRead(m))` | Next statement of `settle_offers` after the durable publish. |
| `WF_vars(\E m \in Notice : NoticeDone(m))` | Same loop of `settle_offers`, notice branch. |
| `WF_vars(StopHook)` | The runtime calls `Stop` at every turn end. `stop` is local and bounded. A `Stop` that lost the seat mutex leaves its marker, and `reconcile_stops` ends that turn at the next hook or waiter step. |
| `WF_vars(ReplyJournalAnswer)` | `reply` continues to `Journal.append` right after `SeatDir.publish_outbox` returns. |

## 5. Running TLC

TLC resolves `-config` relative to the directory of the `.tla` file, so pass the bare `.cfg` name.
`-metadir /tmp/qd-tlc` puts TLC's scratch files in the container's own temp folder. The pinned
wrapper passes a scratch folder of its own when the flag is left out, and both runs below end the
same way without it; the flag is kept so that another wrapper named by `QD_TLC_RUNNER` gets one.
With the pinned container wrapper `run-tlc` (on the dev host: `/data/poweruser/tools/tla/run-tlc`),
from the repo root:

```
run-tlc formal/SpoolWaiterReceipts.tla -config SpoolWaiterReceipts.cfg -metadir /tmp/qd-tlc
run-tlc formal/SpoolWaiterReceiptsBroken.tla -config SpoolWaiterReceiptsBroken.cfg -metadir /tmp/qd-tlc
```

`python3 -B tools/ci/check_static.py --tlc` runs both lines and requires the first to pass and the
second to fail on `OwedClearedOnlyWithDurableReply`. `QD_TLC_RUNNER` names another wrapper.

The third run reaches past the fence cap. It is not part of `check_static.py`:

```
run-tlc formal/SpoolWaiterReceipts.tla -config SpoolWaiterReceiptsCap.cfg -metadir /tmp/qd-tlc
```

Without the wrapper (TLC 2.19, `tla2tools.jar`), from `formal/`:

```
java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -config SpoolWaiterReceipts.cfg SpoolWaiterReceipts.tla
java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -config SpoolWaiterReceiptsBroken.cfg SpoolWaiterReceiptsBroken.tla
```

Expected for `SpoolWaiterReceipts`: exit code `0`,
`Model checking completed. No error has been found.`,
`449815 states generated, 142762 distinct states found, 0 states left on queue.`, depth 37,
about 17 s inside TLC and about 18 s wall with one worker.

Expected for `SpoolWaiterReceiptsBroken`: exit code `12`,
`Error: Invariant OwedClearedOnlyWithDurableReply is violated.`, a 9 state trace, about 6 s wall.

Expected for `SpoolWaiterReceiptsCap.cfg`: exit code `0`,
`1998097 states generated, 624328 distinct states found, 0 states left on queue.`, depth 44,
about 53 s inside TLC and about 55 s wall with one worker.

Checked bounds (`CONSTANTS` in `SpoolWaiterReceipts.cfg` and `SpoolWaiterReceiptsBroken.cfg`):

| Constant | Value | Bounds |
| --- | --- | --- |
| `NumChat` | 1 | `captain_chat` ids (`c1`). |
| `NumNotice` | 1 | `fleet_notice` ids (`n1`). |
| `NumWaiters` | 2 | Waiter process slots racing for `waiter.lock`. |
| `MaxCrash` | 1 | `RuntimeCrash`, `HookCrash` and the hook death branch of `PreInvocationOffer`, together. |
| `MaxKill` | 1 | `WaiterKill`. |
| `MaxFail` | 1 | `InvocationFail`. `SpoolWaiterReceiptsCap.cfg`: 2. |
| `MaxRestart` | 1 | `GraceRestart`. |
| `MaxFence` | 2 | Fence bumps charged to an id before its next offer is the final one (the code value, `MAX_FENCES`, is 3). |
| `MaxFaults` | 2 | Total faults of all four kinds in one behavior. `SpoolWaiterReceiptsCap.cfg`: 3. |

What the checked fence cap does and does not cover:

- The checked cap is 2, not the code's 3. A cap of 3 was not checked.
- In `SpoolWaiterReceipts.cfg` every pair of faults is explored. Two faults on the same id spend both
  fences, so the `gen + 1` redelivery branch is reached twice and the final offer is made. There is no
  third fault left, so in this run the final offer always completes and nothing is ever offered past
  the cap. `NoOfferPastCap` holds there without being exercised: with `Inject` changed to ignore
  `unconfirmed`, this run still passes (Section 7).
- `SpoolWaiterReceiptsCap.cfg` adds a third fault. There the final offer can fail too, the id stays
  `unconfirmed` while the other id keeps bumping `gen`, and the same change to `Inject` breaks
  `NoOfferPastCap` on a 20 state trace. All invariants and all three properties hold in that run.
- A scratch run with `MaxFence = 1` and the other bounds of `SpoolWaiterReceipts.cfg` also passes
  (432,798 states generated, 137,088 distinct, depth 37) and catches the same change to `Inject` on a
  14 state trace.

TLC action coverage showed every action taken at least once at the previous revision of the model.
Coverage was not collected again for this revision.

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
breadth first search. Two further checks were made on the previous revision of the broken variant and
were not run again for this one: with `MaxFaults = 0` the same invariant failed on an 11 state trace
with no fault at all, and with the invariant weakened to tolerate a live `qd reply` process
(`f[2] \in replyPend`) TLC still failed on a trace ending with `ReplyJournalAnswer` followed by
`RuntimeCrash`.

## 7. Sanity checks that the properties are not vacuous

Each row is a one line mutation of a scratch copy of the correct model at this revision, run with the
bounds of `SpoolWaiterReceipts.cfg` unless the row says otherwise. TLC reports a liveness failure as
`Temporal properties were violated` without naming the property, so the liveness rows say only that.

| Mutation | TLC result |
| --- | --- |
| `HandoffOk` ignores the invocation outcome (Read after `USER_CANCELED` or `ERROR`). | `NoFalseReadOnFailedInv` violated, 7 states. |
| `WaiterArm` acquires without checking the `flock` holder. | `SingleWaiterPerGen` violated, 4 states. |
| `FlushDelivered` writes `Delivered` unconditionally. | `MonotonicReceipts` violated, 10 states. |
| `SpoolGC` removes handed off but unanswered items. | `NoLostMessage` violated, 6 states. |
| `Inject` re-offers items already offered in the gen. | `NoDuplicateConfirmedInGen` violated, 11 states. |
| `BumpGen` rewinds `gen` to 1. | `MonotonicGen` violated, 3 states. |
| `FlushRead` clears `owed`. | `OwedClearedOnlyWithDurableReply` violated, 9 states. |
| `WF_vars(OutboxFlush)` removed. | Temporal properties violated. |
| `WF_vars(WaiterWakeExit)` removed. | Temporal properties violated. |
| `Backlog` no longer wakes on `inv_failed` offers. | Temporal properties violated. |
| Fencing disabled. | Temporal properties violated. |
| `Inject` ignores `unconfirmed`, bounds of `SpoolWaiterReceipts.cfg`. | No error. The bounds cannot reach an offer past the cap. |
| `Inject` ignores `unconfirmed`, bounds of `SpoolWaiterReceiptsCap.cfg`. | `NoOfferPastCap` violated, 20 states. |
| `Inject` ignores `unconfirmed`, `MaxFence = 1`. | `NoOfferPastCap` violated, 14 states. |

## 8. Deviations from the spec

1. Checked instance is 1 chat plus 1 notice. With 2 chats plus 1 notice the full fault budget does not
   finish in minutes. A fault free instance (`NumChat = 2`, `MaxFaults = 0`) was checked in a scratch
   run of the previous revision of the model and passed. It was not run again for this revision.
2. Generation scoped history is projected away. On every gen bump the model drops `offer`,
   `inv_failed` and `read` records and the `transcript` and `outcome` entries of older gens, because
   R3 forbids any reader from using them. `done` and `answer` are kept forever. The real journal is
   append-only. The consequence is that the model cannot express a bug that matches an offer against
   an older generation. Without this projection the state space is about 8 times larger.
3. `handedOff` keeps the one cross generation fact that still matters: which ids already entered a
   normally completed invocation. It justifies home `Read` after a later gen bump and, in the model
   only, bounds what a reply can name (deviation 21).
4. Normal completion needs positive evidence. `PreInvocationReconcile` finalizes an offer only when
   its `(gen, inv)` is in the transcript and `outcome` is `ok`. An offer with neither `inv_failed` nor
   a recorded normal completion (for example `Stop` died before appending anything) is fenced.
   The spec text only names the two clear cases. In `qd_cli` the evidence is three facts together: the
   offer marker in a finished transcript row (`status` `DONE` or `COMPLETED`), an `inv_ok` record, and
   no `inv_failed` record. A marker in a `RUNNING` row, or a marker with no `inv_ok` because
   `PostInvocation` and `Stop` never ran, is not a handoff: the offer is fenced and offered again.
   The model has no separate step for the `inv_ok` append. It is folded into `InvocationComplete`.
5. The waiter backlog also counts an item whose current gen offer is marked `inv_failed`, until the
   item has had its final offer. This is what makes a failed offer heal without a manual turn and
   keeps the wake loop bounded. Spec 6.2 step 3 is ambiguous on this point. The code does the same in
   `JournalState.retry_ids`. A normal `Stop` that leaves an offer unconfirmed marks its invocation
   `inv_failed <gen> <inv_id> unconfirmed` (`qd_cli/hooks.py`: `stop`), so that offer heals the same
   way instead of waiting for the next turn somebody else starts. The item may be handed over twice
   when the first handoff did reach the model and only its evidence was missing; `MAX_FENCES` bounds
   the repeats. `qd seat status` counts these items in `spool.pending` and `spool.urgent`
   (`qd_cli/status.py`, from `wake_items`).
6. `turn_open` and `turn_close` are not modeled. In the model `qd reply` always names explicit ids
   (`--to` semantics), so the auto population rule is out of scope. Replies with `answers: []` are not
   modeled. In the model `inv` only grows inside a gen. The runtime's `inv_id` can repeat: a new
   run of the same gen starts again at `invocationNum` 0. `qd_cli/hooks.py`: `open_turn` closes the
   open turn and opens a new one when the `inv_id` it would build already has an `offer`, `inv_ok`
   or `inv_failed` record in this gen (`JournalState.used_invocations`), or when `invocationNum` is
   0 and the open turn already has such a record. A stale `inv_ok` therefore never vouches for a
   later offer.
7. `phase = "idle"` means between invocations. `qd reply` runs there. The zero tool `Stop`
   confirmation and `PostInvocation` share the same three confirmation actions. `StopHook` after a
   normal completion only ends the invocation bracket.
8. `SessionStart` stands for both a cold start and the `PreInvocation` owner change after a resume.
   A graceful restart therefore costs two gen bumps (`GraceRestart`, then `SessionStart`).
9. `WaiterFetchPublish` is one atomic step. The window between the spool publish and the `delivered`
   receipt enqueue is not modeled. The omp extension queues that receipt only for a chat it
   publishes itself (`SeatBridge.spoolArrived`), so a chat already in `spool/` after a restart gets no
   second one; a crash inside the window leaves that chat without `Delivered` until its `Read`.
10. `OutboxFlush` of a reply applies it at the home store, journals `answer` and deletes the outbox
    file in one step. In the model a flush needs a running waiter. The code also flushes inline from
    `qd reply` and `qd read` (`qd_cli/reply.py`: `flush_inline`, `flush_reads`), outside the seat
    mutex. That flush sends its items one after another (`qd_cli/delivery.py`: `flush_outbox`),
    takes the mutex only to journal the answers of a reply it sent (`record_reply_answers`), and
    waits at most 2 s (`INLINE_FLUSH_S`) for each send (`qd_cli/home.py`: `send_within`), not 2 s
    for the whole flush. `qd reply` flushes only its own reply, which is one send. `qd read`
    flushes at most one `read` receipt per id it names, so it can wait up to 2 s times the number
    of ids. The first send that fails or runs out of time ends the flush; that item and the ones
    after it stay in `outbox/` for the waiter. That inline flush is not modeled. A home store
    outage, or a home call that never returns, is only visible as a period without flush or fetch
    steps.
11. `MaxFence` is 2 in the checked instance, the code cap (`MAX_FENCES`) is 3. The cap is per id. A
    fence bump is charged to every unfinished item it covers. In the model `fences` is a counter; in
    the code it is the set of gens that carry a `fence <gen> <msg_id>` record, so a restart, a grace
    bump or an owner rebind spends no fence. After the cap the next offer is the final one. The id is
    then left out of `Inject` and `Backlog` for as long as every later gen bump is a fence bump for
    another id. A restart (`SessionStart`, `GraceRestart`, owner rebind) allows one more offer, in the
    model by emptying `unconfirmed` and in the code because `JournalState.last_offers` requires every
    gen since the final offer to be a fence gen.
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
18. `qd reply --to` refuses an id that names a `fleet_notice` in `spool/`, and an id with a `done`
    record, which is how a notice is still known after `gc_spool` removed it. The model only lets a
    reply name chats.
19. `qd seat arm` checks the stored owner before it takes the lock (`Waiter.claim_owner`). A live
    owner is kept. A dead or missing owner is replaced by the live runtime above the command, with
    `gen + 1`, under the seat mutex; in the model that is one `SessionStart`. With no live runtime the
    command prints `OWNER_STALE` on stderr and exits 2 without touching the lock. That exit is not
    modeled: the model's `WaiterArm` is only enabled while the runtime is up.
20. The omp extension (`omp-quarterdeck/quarterdeck.ts`) keeps its own TypeScript copy of the offer
    and fence logic. It writes and reads the same `fence <gen> <msg_id>` records
    (`SeatBridge.fence`, `SeatJournal.finalOffer`) and leaves a capped id out of its offers and
    wakes (`SeatJournal.capped`, `SeatBridge.pending`) under the rule of deviation 11. It fences
    only offers whose invocation it marked `inv_failed`. It writes no `inv_ok`: it confirms a
    handoff in process, from an admitted inbox aside and a completed run, and it skips journal
    verbs it does not know. What it shares with the Python runtime since this revision:
    - The seat mutex. Every read of `gen` and `owner` that leads to a write, and every journal,
      `outbox/` and `spool/` write, runs inside `withSeatMutex`, a `flock` on the seat directory,
      the same lock `SeatDir.mutex` takes. `SeatBridge.fenced` runs its step only while
      `SeatBridge.ownsSeat` finds its own bridge id, pid and start time in `owner` and its own gen
      in `gen`. The bridge id is a random UUID made once per bridge and stored as `bridge_id` in
      `owner`, so two bridges of one process are told apart. A bridge follows a higher `gen` only
      while `owner` still names its bridge id. A superseded bridge writes nothing and stops.
    - The backlog of deviation 5. `SeatJournal.retryable` is the TypeScript `retry_ids`, and
      `SeatBridge.wake` asks for a turn for such an item once its pause (`redeliverAt`) is over. A
      host with no receipt API cannot prove a handoff, so `deliverAside` reports `indeterminate`
      and `SeatBridge.closeTurn` marks the invocation `inv_failed <gen> <inv_id> unconfirmed`.
      On such a host a wake is unconfirmed too: `SeatBridge.awaitWakeAck` keeps its ids, and
      `SeatBridge.expireWakeAck` offers them for a wake again when no turn opened within 10
      seconds (`SEAT_WAKE_ACK_MS`), at most 4 wakes per id (`SEAT_MAX_WAKE_ATTEMPTS`) until a turn
      opens. `SeatBridge.openTurn` is the acknowledgment and renews that allowance.
    - The torn tail rule. `SeatJournal.append` seals a last line with no newline with ` ~` and a
      newline before it appends, as `Journal.append_many` does.
    - `WaiterFetchPublish`. `SeatBridge.fetchHome` reads `<QD_HOME_DIR>/to-seat` and leaves the
      home store file in place. `SeatBridge.fetch` starts that read off the poll and outside the
      seat mutex, one read at a time, so a home store that does not answer delays neither the
      wake nor the outbox nor the beat. `SeatBridge.spoolArrived` then publishes each valid chat that is
      neither answered nor already spooled to `spool/` and queues its `delivered` receipt, inside
      the mutex and the owner check.
    - `WaiterFetchPublish` on a socket or hosted home. With no `QD_HOME_DIR`, `SeatBridge.sync`
      runs `qd seat sync` (`qd_cli/receipts.py`: `sync`) once per poll, one run at a time, off the
      poll. It tries again after 1 s to 60 s while the command exits non-zero
      (`SeatBridge.homeAnswered`). `sync` fetches the home's chats, publishes the new ones to
      `spool/` (`spool_new`), queues a `delivered` receipt only for those (`queue_delivered`), and
      then sends `outbox/` and `queue/` under the queue lock (`flush`).
    - The outbox rule of deviation 23. `seatOutboxItem` accepts only a valid reply or a valid
      receipt of this seat (`seatReply`, `validSeatReceipt`); any other file reserves no id and is
      neither sent nor removed.
    - The `reply` binding of deviation 23. `SeatBridge.recordReply` writes
      `reply <gen> <client_id> <digest>` (`replyDigest`) and the missing `answer` lines for a reply
      found in `outbox/`, before the file is removed, so `qd reply` replays or refuses that client
      id the same way after either runtime flushed it.
    - The owed reminder. `SeatBridge.remindOwed` sends one `quarterdeck.seat-owed` aside for the
      chats that were read in this gen and are not answered, at the end of a turn and then once
      per 10 minutes per chat. It needs no mail configuration.
21. The model lets a reply name only `Replyable` chats: in `spool/`, `Seen(m)` (handed off, or
    offered in an invocation that is in the transcript), not answered and not already queued. The
    code enforces a weaker rule for explicit ids. `qd reply --to <id>` (`qd_cli/reply.py`:
    `resolve_answers`) refuses an id that is a `fleet_notice` in `spool/` or has a `done` record
    (deviation 18), and refuses with `unknown_chat_id` an id that is neither a chat in `spool/`
    nor an id with a `read` or `answer` record (`JournalState.known_chats`). Nothing is written
    on a refusal. So a reply can no longer record an `answer` for a chat the seat does not hold
    and never held, which is what let `Waiter.fetch_home` drop that chat unseen when it arrived
    later. It still does not check for an offer or an invocation: a chat that is in `spool/` and
    was never offered can be named, and it is then collected without being offered. With `Seen(m)`
    removed from `Replyable` in a scratch copy of the model, bounds of `SpoolWaiterReceipts.cfg`,
    TLC finds no error (546,237 states generated, 173,520 distinct, depth 37), so no checked
    invariant or property depends on `Seen(m)`; that run was not repeated for this revision.
    What the model assumes and the code does not enforce is that an answered chat was seen
    first. That holds only while the agent names ids it was offered. Without `--to` the reply
    names the single `turn_candidates` id, which has an `offer` record in the open turn; the
    transcript is not checked there either.
22. `Inject` is the whole set of eligible items and `PreInvocationOffer` offers all of it in one
    step. `qd_cli/hooks.py`: `offer_pending` offers a bounded batch per invocation. It sorts the
    eligible items urgent first, keeps the first 32 (`MAX_OFFERS`), and adds rows until the next
    one would not fit in the 262144 character budget (`MAX_INJECT_CHARS`). The first row is always
    added, so an invocation with any eligible item offers at least one. `offer_row` cuts a text
    to 65536 characters (`MAX_TEXT_CHARS`) and marks that row `truncated`. An item left out gets
    no `offer` record in that invocation: it stays in `pending_items` for the next `PreInvocation`
    of the gen and in the waiter backlog (`wake_items`). The model does not check this batching,
    and the checked instance of one chat and one notice could not reach it.
23. The model has no client id: a `ReplyOutboxCommit` cannot be repeated with other contents. In
    the code the outbox file of a reply is named by its client id, and a publish to an existing
    name is refused. `qd_cli/reply.py`: `reply` therefore binds a client id to its contents before
    it journals the answers: `reply <gen> <client_id> <digest>`, where the digest is the sha256 of
    the canonical `{body, seat_id}` (`qd_cli/envelope.py`: `reply_digest`). A second
    `qd reply --client-id <id>` with the same body, and with either no `--to` or the same
    `--to` set, is a replay: it writes nothing and returns the stored answers
    (`replayed_answers`). Any other contents under a used client id are refused with
    `client_id_conflict` before any write. `qd_cli/delivery.py`: `record_reply_answers` writes
    the same binding when it recovers the answers of a reply found in `outbox/`. An empty body,
    or one that is not well-formed text, is refused before the mutex is taken.
    `qd_cli/seat_dir.py`: `SeatDir.list_outbox` lists only the envelopes whose `seat_id` is this
    seat's, so a reply or a receipt of another seat left in `outbox/` counts as invalid and is
    never recovered or flushed.

# Hosted ledgers and hold tokens: TLA+ models to code mapping

Two more models sit in this directory. They cover the hosted side that Component 4 added to this
repository (`apps/server/qd-web`, `apps/server/qd-local`), the uplink that Component 2 added
(`packages/qd-cli/qd_cli/uplink.py`) and the `sfleet` writer they talk to.

| File | Purpose |
| --- | --- |
| `HoldTokensAndOffline.tla` | One `one_way` ask, two card revisions, one Hosted request key and one competing local key: hold tokens, signed commands, void-only fences and receipts across an outage. |
| `HoldTokensAndOffline.cfg` | 4 invariants (`NoOneWayWithoutFreshAuthorizedClick`, `NoApplyAfterVoidFence`, `IdempotentReceiptReplay`, `NoOfflineApprovalQueued`) and 1 liveness property (`EveryInFlightCommandEventuallySettles`). Deadlock checking is off. |
| `HoldTokensAndOfflineBroken.tla` | Extends the model with one deliberate bug: an absent-key fence replies `voided` without committing the tombstone. |
| `HoldTokensAndOfflineBroken.cfg` | Checks `NoApplyAfterVoidFence` only. TLC must fail on it. |
| `CrossMachineLedger.tla` | Two sibling ledgers on one machine: which machine owns a ledger, snapshot ordering, projection rebuild, restart grace and one handoff. |
| `CrossMachineLedger.cfg` | 5 invariants (`ExclusiveOwnerOrClaimedTwice`, `NoSilentRewindAccepted`, `NoDivergentDigestAccepted`, `ProjectionRebuildPreservesTerminalReceipts`, `SiblingLedgerIndependence`) and 1 liveness property (`HealthyProjectionEventuallyCatchesUp`). Deadlock checking is off. |
| `CrossMachineLedgerBroken.tla` | Extends the model with one deliberate bug: the older-position fast path runs before the owner check. |
| `CrossMachineLedgerBroken.cfg` | Checks `ExclusiveOwnerOrClaimedTwice` only. TLC must fail on it. |

## 9. How to read the anchors

The models follow the Master Spec (`quarterdeck-sfleet-spec.md`, Consolidation Rule 5 and Sections 5.1
to 5.4, 8.1 and 8.2), which is not in this repository. Neither model runs the production code. Both
broken modules inherit the base module's state, actions and fairness, and each changes one branch.

Every row below cites `path:line`, the symbol on that line, and a substring quoted from that exact
line. The substring is there so that an anchor can be found again after the file is reformatted.

| Mark | Repository | Paths are relative to | Line numbers are those of |
| --- | --- | --- | --- |
| QD | Quarterdeck, this repository | the repository root | the commit that last changed this section |
| SF | `sfleet` | the `sfleet` repository root | commit `f6ae8794f6516063ed0caad06451e5040f7f339f` (branch `feat/comp3-engine-signing-holds`) |

Two names differ from the Master Spec text. The Quarterdeck refusal classes end in `Error`
(`StoreRefusedError`, `RouteRefusedError`, `RefusedError`). The `sfleet` receipt logic is in
`sfleet/db.py`; `sfleet/writer.py` only authenticates and dispatches.

The hosted uplink, the client that carries snapshots, commands and receipts between `sfleet` and
`qd-web`, is `qd uplink run` in `packages/qd-cli/qd_cli/uplink.py`. Every row that the Master Spec
gives to `qd uplink` cites that file. Section 13 lists what the code still lacks.

## 10. Model notes

The `.tla` and `.cfg` files carry no comments by repo rule. These notes replace them.

`HoldTokensAndOffline`:

- A signature value denotes successful verification of the intact typed bytes, not possession of a
  private key. The hold token is attached outside those bytes.
- `Resolve` and `Fence` each abstract one single-writer `BEGIN IMMEDIATE` transaction.
- `ObserveResolve` reads the proposed commit and the pre-state. It does not authorize the commit. An
  old `applied` receipt returned to a replay is not a commit.
- `Fence`: a reconnect sends the stored fence even before the primary expires. Live-link recovery
  sends it at expiry. No fence branch can apply a decision.
- `HoldTokensAndOfflineBroken` has a single fault: an absent-key fence replies `voided` without
  committing the tombstone, so a delayed signed primary can still see an absent key.

`CrossMachineLedger`:

- Ledgers A and B both start on machine `m1`. A exercises the snapshot faults and one handoff,
  including a fenced same-UID restore. B is the healthy sibling. Stamps stand for canonical `fleet/1`
  bytes with validated digests.
- `Retired`: sender authentication supplies `machine_uid`. Fenced losing machines, and copies from
  the acknowledged predecessor of a completed move, are retired.
- `Receive`: `checkOwnerFirst` is `FALSE` only in the mutation control. Even there the independent
  incident observer sees the authenticated competing claim.
- `AdvanceA`: a normal stream update can install at once, or crash after the durable high-water
  commit, which leaves exactly the previous projection until a resync.
- `ProbeSnapshots`: one representative input from each ordered compare case. The lower owner packet
  is either late in the active nonce or the first after a rotation.
- `UpdateLink`: server-clock phases abstract the 45 s and 180 s limits and the SSE grace tests. Faults
  affect the shared `m1`; `m2` also opens a fresh SSE link when it takes ownership.
- `CrossMachineLedgerBroken` has a single fault: the older-position fast path runs before the owner
  check and drops a bound ledger's lower-sequence claim from a second machine.

## 11. `HoldTokensAndOffline`

### 11.1 Variables

| TLA+ name | Repo | `path:line` | Symbol | Unique substring | What it does |
| --- | --- | --- | --- | --- | --- |
| `card` (hold token) | SF | `sfleet/db.py:48` | `asks` table column | `hold_token TEXT,` | Stores the live hold token per ask. |
| `card` (mint) | SF | `sfleet/engine.py:87` | `mint_hold_token` | `def mint_hold_token` | Issues `"ht_" + 48 hex`. |
| `card` (mint) | SF | `sfleet/engine.py:107` | `hold` | `a.state, a.worker_state, a.hold_token = "blocked"` | Mints a fresh token each time an ask is held. |
| `card` (rev, offer_hash, token) | SF | `sfleet/projection.py:614` | `current_offer` | `def current_offer(conn` | Builds the live offer: card rev, `offer_hash` and token. |
| `card.hold_token` | SF | `sfleet/projection.py:630` | `current_offer` | `hold_token = ask["hold_token"]` | Reads the live token from the ask row. |
| `card.offer_hash` | SF | `sfleet/projection.py:581` | `offer_hash` | `def offer_hash(public_card` | Hashes effect, options, proof, risk and what_changed. |
| `card` (public/private split) | SF | `sfleet/projection.py:884` | `publish` | `_write_private(directory, TOKENS_FILE` | Writes the private 0600 `hold-tokens.json`. |
| `card` (public/private split) | SF | `sfleet/projection.py:885` | `publish` | `_write_private(directory, PUBLIC_FILE` | Writes the public `fleet-1.json` (no token). |
| `card` (moved) | SF | `sfleet/projection.py:881` | `publish` | `"tokens": [] if public["lifecycle"] == "moved"` | Blanks all tokens once the ledger is `moved`. |
| `card.outcome` | SF | `sfleet/db.py:1217` | `_apply_card_resolve` | `result = cards.resolve_card_option(` | Performs the hold mutation. |
| `card.outcome` | SF | `sfleet/db.py:1221` | `_apply_card_resolve` | `w.log_event(ask_id, "card_resolved", **marker)` | Records the resolution. |
| `card.outcome` (read back) | SF | `sfleet/db.py:1113` | `_resolution_of` | `def _resolution_of` | Finds the prior resolver, for `already_resolved`. |
| `card` (local token read) | QD | `apps/server/qd-local/fleetbridge.py:433` | `hold_token` | `def hold_token(fleet_dir` | Local desk reads the token for (raw_card_id, rev, offer_hash). |
| `card` (local token read) | QD | `apps/server/qd-local/fleetbridge.py:436` | `hold_token` | `read_plain("hold-tokens.json"` | Reads `projection/hold-tokens.json` through a plain-file check. |
| `card` (qd-web copy) | QD | `apps/server/qd-web/v2_store.py:182` | `PROJECTION_SCHEMA` (`fleet_cards`) | `rev INTEGER NOT NULL, offer_hash TEXT NOT NULL` | qd-web keeps rev and `offer_hash` only. It never holds a token. |
| `now` (host) | SF | `sfleet/db.py:1249` | `_stale_command` | `now_utc, expires = time.time()` | Host clock for the expiry test. |
| `now` (invalid clock is `-1`) | SF | `sfleet/db.py:1251` | `_stale_command` | `now_utc < MIN_HOST_CLOCK or expires <= now_utc` | A clock before 2020-09 or `expires <= now` returns `expired`. |
| `now` (constant) | SF | `sfleet/db.py:925` | `MIN_HOST_CLOCK` | `MIN_HOST_CLOCK = 1_600_000_000` | Floor for a valid host clock. |
| `now` (local TTL) | SF | `sfleet/cli.py:776` | `_resolve_option` | `expires_at_unix=int(time.time()) + 30` | Local resolve signs a 30 s expiry. |
| `now` (hosted TTL) | QD | `apps/server/qd-web/captain_v2.py:251` | `CaptainRoutes._send` | `int(self._clock()) + v2_store.COMMAND_TTL` | Hosted expiry is server time plus 30 s. |
| `now` (hosted TTL) | QD | `apps/server/qd-web/v2_store.py:46` | `COMMAND_TTL` | `COMMAND_TTL = 30` | The TTL constant. |
| `now` (server clock) | QD | `apps/server/qd-web/v2_store.py:640` | `V2Store._now` | `def _now(self) -> int:` | Server clock used by all store writes. |
| `now` (expiry bound) | SF | `sfleet/projection.py:52` | `MAX_EXPIRY_AHEAD_SECONDS` | `MAX_EXPIRY_AHEAD_SECONDS = 3600` | Envelopes expiring more than 1 h ahead are refused. |
| `ledgerState` | QD | `apps/server/qd-web/v2_store.py:23` | `LEDGER_STATES` | `LEDGER_STATES = (` | The state vocabulary. |
| `ledgerState` | QD | `apps/server/qd-web/v2_store.py:404` | `ledger_state` | `def ledger_state(` | Computes the state with a fixed precedence. |
| `ledgerState` | QD | `apps/server/qd-web/v2_store.py:1187` | `V2Store.ledger_status` | `def ledger_status(self, ledger_id` | Reads the binding, machine state and projection, then calls `ledger_state`. |
| `ledgerState` (machine) | QD | `apps/server/qd-web/v2_store.py:364` | `machine_state` | `def machine_state(` | Gives connected, syncing, stale or offline. |
| `ledgerState` (local twin) | QD | `apps/server/qd-local/fleetbridge.py:149` | `ledger_state` | `def ledger_state(facts` | Local desk's own, smaller state function. |
| `pending` | QD | `apps/server/qd-web/v2_store.py:143` | `STATE_SCHEMA` (`pending_commands`) | `"CREATE TABLE IF NOT EXISTS pending_commands(` | Durable row per request key. |
| `pending.fence_sig` | QD | `apps/server/qd-web/v2_store.py:148` | `pending_commands` | `"fence_sig TEXT, expires_at_unix INTEGER NOT NULL` | Stores the fence signature and the primary's expiry. |
| `pending` (written) | QD | `apps/server/qd-web/v2_store.py:1570` | `V2Store.record_command` | `"INSERT INTO pending_commands VALUES(` | Commits primary and fence in one transaction. |
| `pending.fence_sig` (written) | QD | `apps/server/qd-web/v2_store.py:1566` | `V2Store.record_command` | `fence_sig = None if fence is None else as_text(fence["signature_hex"])` | Splits the fence signature out of its envelope. |
| `pending` (signing) | QD | `apps/server/qd-web/signer.py:519` | `CommandSigner.sign_pair` | `def sign_pair(` | Signs the primary and a void-only fence together. |
| `pending` (fence has no expiry) | QD | `apps/server/qd-web/signer.py:549` | `CommandSigner.sign_pair` | `None,` | Fence header `expires_at_unix` is `None`. |
| `pending` (fence key) | QD | `apps/server/qd-web/signer.py:333` | `fence_request_key` | `def fence_request_key(` | Fence header key is `fence-<target key>`. |
| `pending.mintedFrom` | none | none | none | none | Proof-only (section 13). |
| `request_receipts` | SF | `sfleet/db.py:108` | `_SCHEMA` (`request_receipts`) | `CREATE TABLE IF NOT EXISTS request_receipts (` | Durable per-key outcome. Columns are `payload_sha256`, `outcome` and `detail_json`. |
| `request_receipts` (key) | SF | `sfleet/db.py:109` | `request_receipts` | `request_key TEXT PRIMARY KEY,` | One row per key. |
| `request_receipts` (read) | SF | `sfleet/db.py:1267` | `_run_receipt_command` | `SELECT * FROM request_receipts WHERE request_key = ?` | Looks up the key first. |
| `request_receipts` (write) | SF | `sfleet/db.py:1290` | `_run_receipt_command` | `"INSERT INTO request_receipts(request_key` | Inserts the receipt in the same transaction as the hold change. |
| `request_receipts` (QD side) | none | none | none | none | No QD counterpart. qd-web's store is `answer_receipts`. |
| `reply` | SF | `sfleet/writer.py:1261` | `_serve_locked` | `reply = db.wire_reply(reply)` | Every signed op gets a result word. |
| `reply` (sent) | SF | `sfleet/writer.py:1263` | `_serve_locked` | `peer.sendall(client._encode(reply))` | Sends the reply after commit. A dead client loses it. |
| `reply` (lost, local) | QD | `apps/server/qd-local/fleetbridge.py:421` | `sock_call` | `the fleet socket did not answer` | A lost reply becomes `SockFailedError`. |
| `reply` (hosted carrier) | QD | `packages/qd-cli/qd_cli/uplink.py:811` | `Uplink.settle` | `reply = self.ask(fleet, socket_request(command, hold_token, note))` | The uplink reads the writer's result word off the fleet socket. |
| `reply` (hosted carrier, receipt) | QD | `packages/qd-cli/qd_cli/uplink.py:1096` | `HttpUplinkServer.post_answer_receipt` | `self._post_json("/bot/fleet/answer-receipt", receipt)` | Posts the result to qd-web as the receipt that `answer_receipt` built (line 589). |
| `answer_receipts` | QD | `apps/server/qd-web/v2_store.py:152` | `STATE_SCHEMA` (`answer_receipts`) | `"CREATE TABLE IF NOT EXISTS answer_receipts(` | Durable terminal answer per key. |
| `answer_receipts` (first wins) | QD | `apps/server/qd-web/v2_store.py:1602` | `V2Store._settle` | `"INSERT OR IGNORE INTO answer_receipts` | A later receipt cannot replace a terminal one. Only an `unverifiable` receipt gives way, to a terminal receipt from the ledger's owner (line 1675). |
| `answer_receipts` (read) | QD | `apps/server/qd-web/v2_store.py:1516` | `V2Store.receipt` | `def receipt(self, request_key` | Reads a receipt by key. |
| `Unknown` / `answerState` | QD | `apps/server/qd-web/captain_v2.py:220` | `CaptainRoutes._outcome` | `"answerState": "unknown",` | A pending row with no receipt reports `unknown`. |
| `voidedFences` | none | none | none | none | Proof-only (section 13). |
| `applyCount` | none | none | none | none | Proof-only (section 13). |
| `auditFailures` | none | none | none | none | Proof-only (section 13). |

### 11.2 Actions and invariants

| TLA+ name | Repo | `path:line` | Symbol | Unique substring | What it does |
| --- | --- | --- | --- | --- | --- |
| `Init` | none | none | none | none | Initial condition only. QD's empty `pending_commands` and `answer_receipts` come from `_open` (`v2_store.py:581`). |
| `MintRemote` | QD | `apps/server/qd-web/captain_v2.py:21` | `CARD_ANSWER` | `CARD_ANSWER = re.compile(` | Hosted route is `/captain/cards/fleet:{ledger}:{epoch}:{card}/answer`. |
| `MintRemote` (auth) | QD | `apps/server/qd-web/captain_v2.py:413` | `CaptainRoutes._post` | `owner = self._authorized(request, document, fresh=True)` | Needs a session, CSRF and fresh sign-in. |
| `MintRemote` (auth) | QD | `apps/server/qd-web/captain_v2.py:185` | `CaptainRoutes._authorized` | `fresh_until(owner) <= self._clock()` | A stale sign-in raises the step-up error. |
| `MintRemote` (gate) | QD | `apps/server/captain-app/auth_bridge.py:158` | `SocketApprovalGate.authorize_post` | `def authorize_post(` | Session and CSRF check over the auth socket. |
| `MintRemote` (gate) | QD | `apps/server/captain-app/auth_bridge.py:165` | `SocketApprovalGate.authorize_post` | `"operation": "authorize-post",` | The socket call. |
| `MintRemote` (gate) | QD | `apps/server/qd-web/server.py:396` | `main` | `gate = auth_bridge.SocketApprovalGate(` | Builds the gate and passes it to qd-web. |
| `MintRemote` (needs `current`) | QD | `apps/server/qd-web/captain_v2.py:224` | `CaptainRoutes._current` | `def _current(self, ledger_id` | Refuses unless the ledger is `current`. |
| `MintRemote` (needs `current`) | QD | `apps/server/qd-web/captain_v2.py:229` | `_current` | `if state != "current":` | The writable test. Every non-current state refuses. |
| `MintRemote` (sign and store) | QD | `apps/server/qd-web/captain_v2.py:245` | `CaptainRoutes._send` | `primary, fence = self._signer.sign_pair(` | Signs the pair. |
| `MintRemote` (sign and store) | QD | `apps/server/qd-web/captain_v2.py:254` | `_send` | `pending = self.store.record_command(` | Stores both envelopes. |
| `MintRemote` (push) | QD | `apps/server/qd-web/captain_v2.py:255` | `_send` | `self._dispatch(machine_uid, {"command": primary.envelope()` | Pushes the primary on the SSE hub. |
| `MintRemote` (rev check) | QD | `apps/server/qd-web/captain_v2.py:324` | `CaptainRoutes._answer` | `if rev != card["rev"] or offer != card["offer_hash"]:` | A stale rev or offer returns `409 hold_superseded` before signing. |
| `MintRemote` (read-only) | QD | `apps/server/qd-web/captain_v2.py:243` | `_send` | `read_only_decisions` | Without a signing key, `403 read_only_decisions`. |
| `Outage` | QD | `apps/server/qd-web/v2_store.py:381` | `machine_state` | `now - stream_closed_at > STREAM_GRACE` | Stream closed for 10 s means `offline`. |
| `Outage` | QD | `apps/server/qd-web/v2_store.py:379` | `machine_state` | `if silent > OFFLINE_AFTER:` | 180 s of silence means `offline`. |
| `Outage` (stream close) | QD | `apps/server/qd-web/v2_store.py:824` | `V2Store.stream_closed` | `def stream_closed(self, machine_uid` | Records the close time. |
| `Outage` (stream close) | QD | `apps/server/qd-web/v2_live.py:158` | `CommandHub.frames` | `closed()` | Runs on stream end. |
| `LoseReply` | SF | `sfleet/writer.py:1263` | `_serve_locked` | `peer.sendall(client._encode(reply))` | The receipt is committed before the send, so a lost reply leaves it intact. |
| `LoseReply` | QD | `apps/server/qd-local/fleetbridge.py:421` | `sock_call` | `the fleet socket did not answer` | Local analogue. |
| `LoseReply` (hosted) | QD | `packages/qd-cli/qd_cli/uplink.py:808` | `Uplink.ask` | `raise SocketDownError(type(error).__name__) from error` | A fleet socket that fails or stays silent loses the reply. `Uplink.execute` counts `socket_down` and posts no receipt. It keeps a fence for another try (line 854) and does not send a primary again. |
| `Reconnect` | QD | `apps/server/qd-web/v2_store.py:816` | `V2Store.stream_opened` | `def stream_opened(self, machine_uid` | Opening the stream marks the machine reachable. |
| `Reconnect` | QD | `apps/server/qd-web/v2_live.py:135` | `CommandHub.frames` | `opened()` | Runs on stream start. |
| `Reconnect` | QD | `apps/server/qd-web/v2_store.py:377` | `machine_state` | `if not stream_open and session_active and silent < STALE_AFTER:` | A live session without a stream is `syncing`. |
| `Reconnect` (fences back) | QD | `apps/server/qd-web/v2_store.py:1016` | `ingest_snapshot` | `fences = self._due_fences(state, ledger_id, now, new_session)` | The snapshot ACK returns due fences. |
| `Reconnect` (fences back) | QD | `apps/server/qd-web/v2_store.py:1059` | `_due_fences` | `due = [row for row in rows if new_session` | On a new session every stored fence is due. |
| `FinishSync` | QD | `apps/server/qd-web/v2_store.py:425` | `ledger_state` | `if not installed or fences_pending:` | `syncing` lasts while a fence is outstanding. |
| `FinishSync` | QD | `apps/server/qd-web/v2_store.py:1172` | `_ledger_facts` | `SELECT 1 FROM pending_commands WHERE ledger_id = ? AND fence_dispatched_at IS NOT NULL` | `fences_pending` means a dispatched fence still has a pending row. |
| `FinishSync` (clears) | QD | `apps/server/qd-web/v2_store.py:1618` | `_settle` | `"DELETE FROM pending_commands WHERE request_key = ?"` | A receipt removes the pending row. |
| `Tick` | none | none | none | none | Clock abstraction. Code reads wall time at SF `sfleet/db.py:1249` and QD `v2_store.py:640`. |
| `RotateCard` | SF | `sfleet/engine.py:107` | `hold` | `a.state, a.worker_state, a.hold_token = "blocked"` | A new hold mints a new token. |
| `RotateCard` (rev up) | SF | `sfleet/cards.py:1460` | card revision code | `"revision": ledger["revision"] + 1` | Bumps the card revision. A second increment is at line 1545. |
| `RotateCard` (republish) | SF | `sfleet/writer.py:1108` | `_serve_locked` | `projection.publish(conn, locations["root"], fleet, cfg, writer_up=writer_up)` | Republishes the offer and tokens. |
| `RotateCard` (live values at commit) | SF | `sfleet/db.py:1154` | `_apply_card_resolve` | `offer = projection.current_offer(conn, ask_id)` | The commit reads the live offer, not the snapshot. |
| `DeliverPrimary` (token compare) | SF | `sfleet/db.py:1176` | `_apply_card_resolve` | `req["rev"] != card["rev"] or req["offer_hash"] != card["offer_hash"] or req["hold_token"] != offer["hold_token"]` | Stale rev, offer or token gives `hold_superseded`. |
| `DeliverPrimary` (token is outside the signature) | SF | `sfleet/db.py:1077` | `_parse_command` | `cmd.get("local_hold_token")` | Reads the token from the request, not the signed payload. |
| `DeliverPrimary` (token) | SF | `sfleet/db.py:1099` | `_parse_command` | `hold_token=token,` | Carries the token into the request. |
| `DeliverPrimary` (nested shape) | SF | `sfleet/projection.py:240` | `command_parts` | `def command_parts(` | Accepts the nested `{"command": {header, payload, signature_hex}}` shape qd-web publishes. |
| `DeliverPrimary` (push) | QD | `apps/server/qd-web/v2_live.py:101` | `CommandHub.publish` | `def publish(self, machine_uid` | Pushes to streams open now. |
| `DeliverPrimary` (no replay) | QD | `apps/server/qd-web/v2_live.py:107` | `CommandHub.publish` | `stream.put(text)` | No stream means the command is dropped. Nothing re-sends the stored envelope. |
| `DeliverPrimary` (stream client) | QD | `packages/qd-cli/qd_cli/uplink.py:1054` | `HttpUplinkServer.open_commands` | `parts = urllib.parse.urlsplit(f"{self.base_url}/bot/fleet/commands")` | The uplink holds the SSE stream open. `SseStream` (line 1014) yields each frame and `Uplink.drain` hands it to `Uplink.handle` (line 940). |
| `DeliverPrimary` (verify) | QD | `packages/qd-cli/qd_cli/uplink.py:513` | `verify_command` | `if not command_verify.signature_hex_valid(pinned.alg, signature) or not command_verify.verify_signature(` | Checks the signature with the algorithm of the pinned key, the RFC 10073 composite or Ed25519, before anything reaches the socket. A frame for another machine is refused (line 521). |
| `DeliverPrimary` (token attach) | QD | `packages/qd-cli/qd_cli/uplink.py:821` | `Uplink.card_resolve` | `return self.settle(fleet, command, read_hold_token(fleet.root, command.payload), note)` | Reads the token for this card, rev and offer from `projection/hold-tokens.json` (`read_hold_token`, line 392). A missing or stale token goes on as `None`. |
| `DeliverPrimary` (forward) | QD | `packages/qd-cli/qd_cli/uplink.py:568` | `socket_request` | `"local_hold_token": hold_token,` | Puts the token beside the signed envelope, outside the signed bytes, in the request to the fleet's `s.sock`. |
| `DeliverPrimary` (token never uploaded) | QD | `packages/qd-cli/qd_cli/uplink.py:282` | `load_snapshot` | `carries a hold token and is never uploaded` | A snapshot that names or holds a token is not sent to qd-web. |
| `TryLocal` (peer class) | SF | `sfleet/writer.py:323` | `_stamp_actor` | `def _stamp_actor(` | Classifies the caller from kernel facts. |
| `TryLocal` (peer class) | SF | `sfleet/writer.py:1172` | `_serve_locked` | `actor = _stamp_actor(conn, pins, actor_config, _peer_pid(peer))` | Runs at socket accept. |
| `TryLocal` (peer class) | SF | `sfleet/writer.py:132` | `_peer_pid` | `def _peer_pid(` | Reads the peer pid. |
| `TryLocal` (classes) | SF | `sfleet/db.py:923` | `ACTOR_CLASSES` | `ACTOR_CLASSES = ("worker", "commander", "uplink", "web", "human_tty", "unknown")` | The model's `Callers`. |
| `TryLocal` (human_tty) | SF | `sfleet/writer.py:354` | `_stamp_actor` | `elif _human_tty(chain):` | Real-terminal test. |
| `TryLocal` (refusals) | SF | `sfleet/db.py:938` | `actor_refusal` | `def actor_refusal(` | Refuses unknown callers and unsigned uplink. It also refuses a commander on fence ops. |
| `TryLocal` (refusals) | SF | `sfleet/db.py:946` | `actor_refusal` | `(caller == "uplink" and op not in SIGNED_OPS)` | Uplink may only send signed op kinds. |
| `TryLocal` (worker refused) | SF | `sfleet/writer.py:1178` | `_serve_locked` | `denied = db.actor_refusal("worker", op)` | A worker is refused before signature work. |
| `TryLocal` (commander on one-way) | SF | `sfleet/db.py:975` | `_commander_refusal` | `if caller == "commander" and dq.hold_door(conn, ask_id) == "one_way":` | The commander cannot resolve one-way holds. |
| `TryLocal` (commander on one-way) | SF | `sfleet/db.py:1263` | `_run_receipt_command` | `refused = _commander_refusal(conn, caller, req["ask_id"])` | Applied before the transaction. |
| `TryLocal` (signature or pinned key) | SF | `sfleet/writer.py:381` | `_authenticate` | `def _authenticate(cmd` | Signature gate for signed ops. |
| `TryLocal` (signature or pinned key) | SF | `sfleet/writer.py:394` | `_authenticate` | `"error": "signature_required"` | With keys pinned, any unsigned signed-kind op is refused, whatever the caller. |
| `TryLocal` (web bridge) | SF | `sfleet/writer.py:1184` | `_serve_locked` | `reply = {"ok": False, "error": "signature_required", "actor": "web"}` | A `web` caller needs a signature once keys are pinned. |
| `TryLocal` (human confirm) | SF | `sfleet/ops.py:284` | `require_human_confirmation` | `def require_human_confirmation(` | TTY-only typed confirmation. |
| `TryLocal` (human confirm) | SF | `sfleet/cli.py:738` | `_confirm_one_way` | `passed, _ = ops.require_human_confirmation(fleet, "resolve", [summary])` | `sfleet` CLI uses it before a one-way resolve. |
| `TryLocal` (local resolver) | SF | `sfleet/cli.py:743` | `_resolve_option` | `def _resolve_option(` | CLI builds the local request with the token and a 30 s expiry. |
| `TryLocal` (local resolver) | SF | `sfleet/cli.py:784` | `_resolve_option` | `"local_hold_token": offer["hold_token"],` | Passes the token from the local ledger. |
| `TryLocal` (QD local desk) | QD | `apps/server/qd-local/fleetdesk.py:417` | `FleetDesk._answer_fleet` | `def _answer_fleet(` | Local Captain answer path. |
| `TryLocal` (QD local desk) | QD | `apps/server/qd-local/fleetdesk.py:458` | `_answer_fleet` | `token = fleetbridge.hold_token(` | Reads the local token. |
| `TryLocal` (QD local desk) | QD | `apps/server/qd-local/fleetdesk.py:464` | `_answer_fleet` | `"op": "card_resolve",` | Builds the flat, unsigned, expiry-less request. |
| `TryLocal` (QD local desk) | QD | `apps/server/qd-local/fleetdesk.py:478` | `_answer_fleet` | `outcome = fleetbridge.command(self._transport, ledger.directory, request)` | Sends it to `s.sock`. |
| `TryLocal` (payload conflict) | SF | `sfleet/db.py:1270` | `_run_receipt_command` | `if row["outcome"] != "voided" and kind not in FENCE_OPS and conflict:` | The same key with another payload gives `409 key_conflict`. |
| `TryLocal` (payload conflict) | SF | `sfleet/db.py:1272` | `_run_receipt_command` | `"key_conflict", "status": 409` | The conflict reply. |
| `TryLocal` (not the drain path) | SF | `sfleet/writer.py:851` | `_drain` | `actor={"class": "unknown"}` | The spool fallback runs as `unknown`, so privileged ops are refused. |
| `Resolve` (signature before lock) | SF | `sfleet/writer.py:1180` | `_serve_locked` | `denied = _authenticate(cmd, op, actor, pins["keys"]` | Verifies before any DB write. |
| `Resolve` (signature before lock) | SF | `sfleet/writer.py:396` | `_authenticate` | `checked = projection.verify_command_envelope(` | Calls the Ed25519 check. |
| `Resolve` (signature before lock) | SF | `sfleet/projection.py:323` | `verify_command_envelope` | `if not ed25519_verify(public_key, signed_bytes` | Pure-Python verify. |
| `Resolve` (route to receipts) | SF | `sfleet/db.py:2001` | `apply_command` | `if op in RECEIPT_OPS:` | Sends card_resolve and the fence to the receipt path. |
| `Resolve` (route to receipts) | SF | `sfleet/db.py:2002` | `apply_command` | `return _run_receipt_command(conn, w, cmd, op, caller)` | The route. |
| `Resolve` (transaction) | SF | `sfleet/db.py:1266` | `_run_receipt_command` | `with txn(w):` | Opens the transaction. |
| `Resolve` (BEGIN) | SF | `sfleet/engine.py:35` | `txn` | `w.conn.execute("BEGIN IMMEDIATE")` | The single-writer lock. `def txn` is at line 31. |
| `Resolve` (receipt first) | SF | `sfleet/db.py:1268` | `_run_receipt_command` | `if row is not None:` | A known key replays and never re-evaluates. |
| `Resolve` (receipt first) | SF | `sfleet/db.py:1274` | `_run_receipt_command` | `_receipt_reply(conn, row, replayed=True)` | Returns the stored outcome. |
| `Resolve` (ledger id) | SF | `sfleet/db.py:1275` | `_run_receipt_command` | `req["ledger_id"] != ensure_ledger_id(conn)` | A wrong ledger returns `ledger_mismatch` and records nothing. |
| `Resolve` (expiry then epoch) | SF | `sfleet/db.py:1277` | `_run_receipt_command` | `stale = None if kind in FENCE_OPS else _stale_command(conn, req)` | Fences skip expiry and epoch checks. |
| `Resolve` (expiry then epoch) | SF | `sfleet/db.py:1252` | `_stale_command` | `return "expired", {"expires_at_unix": expires}` | Expiry check. |
| `Resolve` (expiry then epoch) | SF | `sfleet/db.py:1254` | `_stale_command` | `"reason": "epoch_mismatch"` | A recorded rejection. |
| `Resolve` (apply) | SF | `sfleet/db.py:1283` | `_run_receipt_command` | `outcome, detail = _apply_card_resolve(conn, w, req, caller)` | Applies the hold change. |
| `Resolve` (already resolved) | SF | `sfleet/db.py:1155` | `_apply_card_resolve` | `if offer is None or offer["card"]["raw_card_id"] != raw:` | A different current card gives `already_resolved` or `hold_superseded`. |
| `Resolve` (already resolved) | SF | `sfleet/db.py:1158` | `_apply_card_resolve` | `return "already_resolved", prior` | Returns the prior resolver. |
| `Resolve` (superseded) | SF | `sfleet/db.py:1177` | `_apply_card_resolve` | `return "hold_superseded", {"current_rev": card["rev"]` | Returned when the rev, offer or token differs. |
| `Resolve` (cleanup intent) | SF | `sfleet/db.py:1190` | `_apply_card_resolve` | `if action == "redispatch":` | Cleanup intent is inserted in the same transaction. |
| `Resolve` (receipt insert) | SF | `sfleet/db.py:1290` | `_run_receipt_command` | `"INSERT INTO request_receipts(request_key` | Inserts the receipt in the same transaction. |
| `Resolve` (after commit) | SF | `sfleet/db.py:1296` | `_run_receipt_command` | `after_commit(w)` | Cleanup and restart run after the commit. |
| `Fence` (void-only payload) | SF | `sfleet/db.py:1071` | `_parse_command` | `if payload["void_if_absent"] is not True` | Rejects any fence that is not void-only. |
| `Fence` (key maps to target) | SF | `sfleet/db.py:1073` | `_parse_command` | `req["request_key"] = payload["target_request_key"]` | The tombstone key is the target key. |
| `Fence` (replay existing) | SF | `sfleet/db.py:1274` | `_run_receipt_command` | `_receipt_reply(conn, row, replayed=True)` | An existing receipt is returned unchanged. |
| `Fence` (void) | SF | `sfleet/db.py:1278` | `_run_receipt_command` | `if kind in FENCE_OPS:` | The fence branch. |
| `Fence` (void) | SF | `sfleet/db.py:1279` | `_run_receipt_command` | `outcome, detail = "voided", {"target_request_key": request_key}` | An absent key gets `voided`. |
| `Fence` (tombstone insert) | SF | `sfleet/db.py:1290` | `_run_receipt_command` | `"INSERT INTO request_receipts(request_key` | The same insert as every outcome, so the tombstone persists. |
| `Fence` (broken variant) | SF | `sfleet/db.py:1290` | `_run_receipt_command` | `"INSERT INTO request_receipts(request_key` | The planted bug has no code. It is "reply `voided`, skip this INSERT". Here the INSERT is unconditional. |
| `Fence` (expiry dispatch) | QD | `apps/server/qd-web/v2_store.py:1693` | `V2Store.expired_fences` | `def expired_fences(self)` | Selects fences whose primary has expired. |
| `Fence` (expiry dispatch) | QD | `apps/server/qd-web/v2_store.py:1702` | `expired_fences` | `AND p.expires_at_unix <= ? AND m.stream_open > 0` | Only for a live stream. |
| `Fence` (expiry dispatch) | QD | `apps/server/qd-web/bot_routes.py:385` | `BotRoutes.sweep` | `self.hub.publish(machine_uid, "fence", fence)` | Pushes the stored fence. |
| `Fence` (reconnect) | QD | `apps/server/qd-web/v2_store.py:1047` | `_due_fences` | `def _due_fences(` | Returns fences in the snapshot ACK. |
| `Fence` (reconnect) | QD | `apps/server/qd-web/v2_store.py:1062` | `_due_fences` | `"UPDATE pending_commands SET fence_dispatched_at = ?` | Marks the fence dispatched. |
| `Fence` (local twin) | QD | `apps/server/qd-local/fleetbridge.py:500` | `fence` | `def fence(transport` | Sends an unsigned `card_resolve_fence`. |
| `Fence` (local twin) | QD | `apps/server/qd-local/fleetbridge.py:497` | `command` | `return fence(transport, fleet_dir, str(request["request_key"]))` | A dead socket falls back to a fence. |
| `Fence` (uplink, from the stream) | QD | `packages/qd-cli/qd_cli/uplink.py:990` | `HANDLERS` | `FENCE: Uplink.forward,` | A fence frame is verified like any command and forwarded with no token and no note. |
| `Fence` (uplink, from the snapshot ACK) | QD | `packages/qd-cli/qd_cli/uplink.py:716` | `Uplink.adopt_fences` | `command = verify_command(raw, self.keys, self.config.machine_uid)` | Each fence the ACK lists is verified, checked to be a fence for that fleet's ledger (line 717) and queued. |
| `Fence` (uplink, void only) | QD | `packages/qd-cli/qd_cli/uplink.py:532` | `verify_command` | `raise CommandRejectedError("fence_not_void_only")` | A fence that is not `void_if_absent` is refused. |
| `Fence` (uplink, request) | QD | `packages/qd-cli/qd_cli/uplink.py:550` | `socket_request` | `"op": FENCE,` | Sends `card_resolve_fence` with the signed envelope to the fleet socket. |
| `Fence` (uplink, retry) | QD | `packages/qd-cli/qd_cli/uplink.py:854` | `Uplink.execute` | `self.keep_fence(fleet, command)` | A fence the socket did not take stays in `Fleet.fences`. `Uplink.push` tries it again with backoff through `push_fences` (line 761). |
| `RecordAnswer` | QD | `apps/server/qd-web/bot_routes.py:195` | `BotRoutes._answer` | `def _answer(self, credential` | Route `POST /bot/fleet/answer-receipt`. |
| `RecordAnswer` | QD | `apps/server/qd-web/bot_routes.py:200` | `_answer` | `receipt = self.store.record_receipt(machine_uid, document)` | Hands the receipt to the store. |
| `RecordAnswer` | QD | `apps/server/qd-web/v2_store.py:1632` | `V2Store.record_receipt` | `def record_receipt(` | Validates and settles. |
| `RecordAnswer` | QD | `apps/server/qd-web/v2_store.py:1639` | `record_receipt` | `or answer_state not in SETTLING_STATES` | Only a settling state is accepted. |
| `RecordAnswer` (owner) | QD | `apps/server/qd-web/v2_store.py:1655` | `record_receipt` | `or pending.machine_uid != machine_uid` | Only the owning machine may settle. |
| `RecordAnswer` (settle) | QD | `apps/server/qd-web/v2_store.py:1660` | `record_receipt` | `self._settle(state, pending, answer_state` | Writes the receipt and deletes the pending row. |
| `RecordAnswer` (terminal set) | QD | `apps/server/qd-web/v2_store.py:33` | `TERMINAL_STATES` | `TERMINAL_STATES = frozenset(` | Adds `rejected` to the model's list. |
| `NoOneWayWithoutFreshAuthorizedClick` | QD | `apps/server/qd-web/captain_v2.py:413` | `_post` | `fresh=True` | Hosted: a fresh sign-in is required before signing. |
| `NoOneWayWithoutFreshAuthorizedClick` | SF | `sfleet/db.py:1176` | `_apply_card_resolve` | `req["hold_token"] != offer["hold_token"]` | A live token is required to apply. |
| `NoOneWayWithoutFreshAuthorizedClick` | SF | `sfleet/db.py:1251` | `_stale_command` | `expires <= now_utc` | An expired command never applies. |
| `NoOneWayWithoutFreshAuthorizedClick` | SF | `sfleet/db.py:975` | `_commander_refusal` | `dq.hold_door(conn, ask_id) == "one_way"` | The commander cannot apply a one-way hold. |
| `NoOneWayWithoutFreshAuthorizedClick` | SF | `sfleet/writer.py:394` | `_authenticate` | `"error": "signature_required"` | An unsigned command never applies once keys are pinned. |
| `NoApplyAfterVoidFence` | SF | `sfleet/db.py:1267` | `_run_receipt_command` | `SELECT * FROM request_receipts WHERE request_key = ?` | The tombstone is read before any apply. |
| `NoApplyAfterVoidFence` | SF | `sfleet/db.py:1270` | `_run_receipt_command` | `row["outcome"] != "voided"` | A voided key ignores payload differences and replays `voided`. |
| `NoApplyAfterVoidFence` | SF | `tests/test_comp3_commands.py:223` | test | `test_fence_writes_a_voided_tombstone_and_the_late_command_can_never_apply` | Test for the property. |
| `IdempotentReceiptReplay` | SF | `sfleet/db.py:109` | `request_receipts` | `request_key TEXT PRIMARY KEY,` | One row per key means one apply. |
| `IdempotentReceiptReplay` | SF | `sfleet/db.py:1274` | `_run_receipt_command` | `_receipt_reply(conn, row, replayed=True)` | Exact outcome replay. |
| `IdempotentReceiptReplay` | SF | `tests/test_comp3_commands.py:57` | test | `test_card_resolve_applies_once_and_replays_the_recorded_receipt` | Test for the property. |
| `IdempotentReceiptReplay` | QD | `apps/server/qd-web/captain_v2.py:272` | `_replay` | `def _replay(` | Hosted replay of a stored outcome. |
| `IdempotentReceiptReplay` | QD | `apps/server/qd-web/captain_v2.py:283` | `_replay` | `raise v2_live.RouteRefusedError(409, "key_conflict")` | Hosted conflict. |
| `IdempotentReceiptReplay` | QD | `apps/server/qd-local/fleetdesk.py:425` | `_answer_fleet` | `raise RefusedError(409, "key_conflict")` | Local conflict. |
| `NoOfflineApprovalQueued` | QD | `apps/server/qd-web/captain_v2.py:230` | `_current` | `"ledger_not_current", {"ledgerState": state}` | Refuses minting while not `current`. |
| `NoOfflineApprovalQueued` | QD | `apps/server/qd-web/captain_v2.py:244` | `_send` | `machine_uid = self._current(ledger_id)` | Second check, just before signing. |
| `NoOfflineApprovalQueued` | QD | `apps/server/qd-web/captain_v2.py:254` | `_send` | `pending = self.store.record_command(` | Not in the same transaction as the check (see section 14). |
| `EveryInFlightCommandEventuallySettles` | QD | `apps/server/qd-web/bot_routes.py:383` | `BotRoutes.sweep` | `def sweep(self)` | Expiry fences go out each sweep. |
| `EveryInFlightCommandEventuallySettles` | QD | `apps/server/qd-web/v2_http.py:422` | `Hosted._run` | `while not self._stop.wait(SWEEP_SECONDS):` | Sweeps once a second. |
| `EveryInFlightCommandEventuallySettles` | QD | `apps/server/qd-web/v2_http.py:35` | `SWEEP_SECONDS` | `SWEEP_SECONDS = 1.0` | Sweep period. |
| `EveryInFlightCommandEventuallySettles` | QD | `packages/qd-cli/qd_cli/uplink.py:815` | `Uplink.settle` | `self.server.post_answer_receipt(receipt)` | The settling side. A delivered command is answered once. A fence the socket did not take is tried again until it settles (line 794). |
| `WF_vars(Tick)` / `WF_vars(Fence(TRUE))` / `SF_vars(RecordAnswer)` | QD | `apps/server/qd-web/v2_http.py:422` | `Hosted._run` | `self._stop.wait(SWEEP_SECONDS)` | qd-web's only retry loop is the 1 s sweep. |
| `WF_vars(Fence(TRUE))` (uplink) | QD | `packages/qd-cli/qd_cli/uplink.py:794` | `Uplink.push` | `if fleet.fences and not fleet.settling and self.clock() >= fleet.retry_at:` | The uplink's retry loop: each 1 s tick tries the kept fences again once their backoff has passed. |

### 11.3 Fairness and scope

- `WF_vars(Tick)`: the bounded expiry clock cannot stall forever while it can advance. The real TTL is
  30 seconds. The small clock keeps two possible signing times and the inclusive expiry threshold.
- `WF_vars(Fence(writeTombstone))`: after a reconnect or a live expiry, a continuously dispatchable
  pending fence with an empty reply slot cannot be ignored forever. This stands for the retry duty of
  `qd-web` and of the uplink.
- `SF_vars(RecordAnswer)`: if valid terminal replies repeatedly become persistable, one is eventually
  persisted. `WF_` alone would allow an endless run of transient replies, each lost just before it is
  persisted.
- `EveryInFlightCommandEventuallySettles` is conditional on a link that eventually stays online. No
  fairness is imposed on reconnect, click, primary delivery or link failure.
- One Hosted key and one local key contend over one `one_way` card across two revisions. Signature
  successes are symbolic and bound to their modeled operation and bytes. This is not a proof of
  the signature algorithms, of OS isolation or against a hostile process of the same UID.
- Rank edits, proof media and loss of the durable database are outside this model. Terminal states
  and physical inactivity may stutter; the temporal property, not TLC deadlock checking, tests the
  progress duty of a pending command.

## 12. `CrossMachineLedger`

### 12.1 Variables

| TLA+ name | Repo | `path:line` | Symbol | Unique substring | What it does |
| --- | --- | --- | --- | --- | --- |
| `ledger_bindings` | QD | `apps/server/qd-web/v2_store.py:124` | `STATE_SCHEMA` (`ledger_bindings`) | `"CREATE TABLE IF NOT EXISTS ledger_bindings(` | Owner and highest accepted position. |
| `ledger_bindings` (high water) | QD | `apps/server/qd-web/v2_store.py:126` | `ledger_bindings` | `"highest_seen_epoch INTEGER NOT NULL, highest_seen_seq INTEGER NOT NULL, "` | Epoch and seq. |
| `ledger_bindings` (digest) | QD | `apps/server/qd-web/v2_store.py:127` | `ledger_bindings` | `"highest_seen_digest TEXT NOT NULL, mismatch_reason TEXT, "` | Digest and the `mismatch` latch. |
| `ledger_bindings` (nonce) | QD | `apps/server/qd-web/v2_store.py:128` | `ledger_bindings` | `"session_nonce TEXT, assigned_epoch INTEGER, "` | Per-ledger nonce and an assigned epoch. |
| `ledger_bindings.claimed` | QD | `apps/server/qd-web/v2_store.py:132` | `STATE_SCHEMA` (`ledger_claimers`) | `"CREATE TABLE IF NOT EXISTS ledger_claimers(` | The claim is a separate table, not a column. |
| `ledger_bindings` (read) | QD | `apps/server/qd-web/v2_store.py:186` | `BINDING_SELECT` | `BINDING_SELECT = (` | Joins the earliest claimer. |
| `ledger_bindings` (row type) | QD | `apps/server/qd-web/v2_store.py:208` | `Binding` | `class Binding:` | Dataclass (ledger_id, machine_uid, epoch, seq, digest, ...). |
| `ledger_bindings` (SF tuple) | SF | `sfleet/projection.py:700` | `build_snapshot` | `ledger_id, epoch = ledger_identity(conn)` | Source of `ledger_id` and `epoch`. |
| `ledger_bindings` (SF seq) | SF | `sfleet/projection.py:782` | `finalize_public` | `doc["seq"] = int(seq)` | Stamps `seq`. |
| `ledger_bindings` (SF digest) | SF | `sfleet/projection.py:784` | `finalize_public` | `doc["digest"] = sha256_hex(doc)` | Stamps `digest`. |
| `ledger_bindings` (SF lifecycle) | SF | `sfleet/projection.py:768` | `build_snapshot` | `"grace_until": grace_until,` | Publishes grace. Line 767 is `lifecycle`; line 769 is `moved_to`. |
| `ledger_bindings` (SF seq source) | SF | `sfleet/projection.py:829` | `_advance` | `seq_raw = _kv(conn, "projection_seq")` | The seq counter. |
| `projection` | QD | `apps/server/qd-web/v2_store.py:166` | `PROJECTION_SCHEMA` (`fleet_snapshots`) | `"CREATE TABLE IF NOT EXISTS fleet_snapshots(` | Installed stamp for each ledger. |
| `projection` | QD | `apps/server/qd-web/v2_store.py:173` | `PROJECTION_SCHEMA` (`fleet_asks`) | `"CREATE TABLE IF NOT EXISTS fleet_asks(` | Installed asks. |
| `projection` | QD | `apps/server/qd-web/v2_store.py:179` | `PROJECTION_SCHEMA` (`fleet_cards`) | `"CREATE TABLE IF NOT EXISTS fleet_cards(` | Installed cards. |
| `projection` (install) | QD | `apps/server/qd-web/v2_store.py:1076` | `V2Store._install` | `def _install(self, machine_uid` | Swaps one ledger's rows. |
| `projection` (install) | QD | `apps/server/qd-web/v2_store.py:1084` | `_install` | `"DELETE FROM fleet_snapshots WHERE ledger_id = ?"` | Deletes the old stamp. |
| `projection` (install) | QD | `apps/server/qd-web/v2_store.py:1090` | `_install` | `"INSERT INTO fleet_snapshots VALUES(` | Inserts the new stamp. |
| `projection` (read) | QD | `apps/server/qd-web/v2_store.py:1067` | `_installed` | `def _installed(self, ledger_id` | Reads the installed stamp. |
| `projection` (SF source) | SF | `sfleet/projection.py:885` | `publish` | `_write_private(directory, PUBLIC_FILE` | `fleet-1.json` is the rebuild source. |
| `answer_receipts` | QD | `apps/server/qd-web/v2_store.py:152` | `STATE_SCHEMA` | `"CREATE TABLE IF NOT EXISTS answer_receipts(` | Durable. Lives in `state.db`. |
| `answer_receipts` (write) | QD | `apps/server/qd-web/v2_store.py:1602` | `_settle` | `"INSERT OR IGNORE INTO answer_receipts` | First terminal outcome wins. |
| `answer_receipts` (SF twin) | SF | `sfleet/db.py:108` | `request_receipts` | `CREATE TABLE IF NOT EXISTS request_receipts (` | Writer-side store, a different table. |
| `links` | QD | `apps/server/qd-web/v2_store.py:117` | `STATE_SCHEMA` (`machines`) | `"CREATE TABLE IF NOT EXISTS machines(` | Per-machine session and stream facts. |
| `links` (nonce) | QD | `apps/server/qd-web/v2_store.py:118` | `machines` | `session_nonce TEXT,` | Machine-level nonce. |
| `links` (stream) | QD | `apps/server/qd-web/v2_store.py:120` | `machines` | `"stream_open INTEGER NOT NULL DEFAULT 0, stream_closed_at INTEGER, "` | Stream open count and close time. |
| `links` (mode) | QD | `apps/server/qd-web/v2_store.py:364` | `machine_state` | `def machine_state(` | Computes connected, syncing, stale or offline. |
| `links` (mode) | QD | `apps/server/qd-web/v2_store.py:1134` | `_machine_state` | `def _machine_state(row` | A fenced machine is `offline`. |
| `links` (nonce note) | QD | `apps/server/qd-web/v2_store.py:921` | `_note_session` | `def _note_session(` | Stores the nonce and session start. |
| `links` (restart) | QD | `apps/server/qd-web/v2_http.py:208` | `Hosted.__init__` | `self.store.reset_streams()` | A process restart closes all streams. |
| `links` (timing) | QD | `apps/server/qd-web/v2_store.py:43` | `STALE_AFTER` | `STALE_AFTER = 45` | Stale after 45 s. Offline after 180 s (line 44). |
| `links` (nonce rotation client) | QD | `packages/qd-cli/qd_cli/uplink.py:663` | `Uplink.rotate` | `self.session_nonce = self.nonce()` | A fresh nonce at each session start (line 943) and after a rewound snapshot (line 709). |
| `links` (heartbeat client) | QD | `packages/qd-cli/qd_cli/uplink.py:742` | `Uplink.heartbeat_due` | `return self.monotonic() - fleet.pushed_at >= self.config.heartbeat_seconds` | An unchanged snapshot is posted again every 25 s (`HEARTBEAT_SECONDS`, line 108), inside the 45 s stale limit. |
| `pendingFences` | QD | `apps/server/qd-web/v2_store.py:1172` | `_ledger_facts` | `fence_dispatched_at IS NOT NULL` | Derived: a fence was sent and its pending row still exists. |
| `pendingFences` (returned) | QD | `apps/server/qd-web/v2_store.py:306` | `Ingest.acknowledgement` | `"fences": list(self.fences),` | The snapshot ACK carries them. |
| `pendingFences` (settles) | SF | `sfleet/db.py:1279` | `_run_receipt_command` | `outcome, detail = "voided"` | The writer settles only its own ledger. |
| `resend` | QD | `packages/qd-cli/qd_cli/uplink.py:749` | `Uplink.push_snapshot` | `if fleet.pushed == current and not self.heartbeat_due(fleet):` | No stored set. A fleet owes its snapshot while the latest one differs from `Fleet.pushed` or the heartbeat is due. A refused push backs off (`Fleet.defer`, line 184) and is tried again. |
| `resend` (cleared by rotation) | QD | `packages/qd-cli/qd_cli/uplink.py:666` | `Uplink.rotate` | `fleet.pushed = None` | A new nonce forgets what was sent, so every fleet offers its snapshot again. |
| `handoff` | SF | `sfleet/ops.py:2218` | `mark_source_moved` | `def mark_source_moved(` | Marks the source ledger moved. |
| `handoff` (next epoch) | SF | `sfleet/ops.py:2228` | `mark_source_moved` | `"epoch": old_epoch + 1,` | `moved_to.epoch` is the local epoch plus 1. |
| `handoff` (next epoch) | SF | `sfleet/ops.py:2222` | `mark_source_moved` | `old_epoch = db.ledger_epoch(conn)` | Local epoch, not QD's highest seen. |
| `handoff` (old writer permanently fenced) | SF | `sfleet/ops.py:2233` | `mark_source_moved` | `_write_lifecycle_direct(fleet, {"state": "stopped", "moved_to": moved_info}` | Writes `stopped` and `moved_to` to the source. |
| `handoff` (old writer permanently fenced) | SF | `sfleet/db.py:1408` | `apply_command` | `"error": "ledger_moved"` | A moved ledger refuses every op except `ops_audit`. |
| `handoff` (old writer permanently fenced) | SF | `sfleet/ops.py:1127` | `ops_resume` | `if config.get("moved_to"):` | Resume is refused for a moved fleet. |
| `handoff` (final publish) | SF | `sfleet/ops.py:2235` | `mark_source_moved` | `projection.publish(conn, locations["root"], fleet, config, writer_up=False)` | Publishes the final snapshot. |
| `handoff` (final publish) | SF | `sfleet/projection.py:387` | `public_lifecycle` | `return "moved", None,` | Lifecycle is `moved` and `moved_to` is carried. |
| `handoff` (drain) | SF | `sfleet/ops.py:1825` | `_export_fleet_bundle` | `"state": "migrating", "reason": "export"` | Sets lifecycle to migrating before export. |
| `handoff` (drain) | SF | `sfleet/ops.py:1831` | `_export_fleet_bundle` | `stopped = writer.stop_daemon(fleet)` | Stops the old writer. |
| `handoff` (target epoch) | SF | `sfleet/ops.py:2106` | `_import_fleet_bundle` | `imported_epoch = db.bump_epoch(conn) if cutover else db.ledger_epoch(conn)` | Cutover bumps the epoch. A plain import reuses it. |
| `handoff` (epoch bump) | SF | `sfleet/db.py:265` | `bump_epoch` | `def bump_epoch(` | Local epoch plus 1. |
| `handoff` (QD side) | none | none | none | none | ABSENT as a state. qd-web has no handoff phase. |
| `fencedMachines` | QD | `apps/server/qd-web/v2_store.py:121` | `machines` | `fenced_at INTEGER` | Marks a machine fenced. |
| `fencedMachines` (set) | QD | `apps/server/qd-web/v2_store.py:847` | `fence_machine` | `"UPDATE machines SET fenced_at = ?, stream_open = 0` | Fences the machine and drops its stream. |
| `fencedMachines` (revoke) | QD | `apps/server/qd-web/v2_store.py:851` | `fence_machine` | `"UPDATE bot_credentials SET revoked_at = ? WHERE machine_uid = ?` | Retires the machine's packets by revoking its credentials. |
| `fencedMachines` (revoke) | QD | `apps/server/qd-web/v2_store.py:762` | `authenticate` | `"label FROM bot_credentials WHERE token_sha256 = ?` | The next line, `AND revoked_at IS NULL` (733), rejects a revoked token. |
| `restartExpired` | QD | `apps/server/qd-web/v2_store.py:421` | `ledger_state` | `if lifecycle == "restarting":` | Restart branch. |
| `restartExpired` | QD | `apps/server/qd-web/v2_store.py:389` | `restart_grace` | `return lifecycle == "restarting" and grace_until is not None and now < grace_until` | `restarting` until the grace time. |
| `restartExpired` | QD | `apps/server/qd-web/v2_store.py:422` | `ledger_state` | `return "restarting" if restart_grace(lifecycle, grace_until, now) else "down"` | After grace, `down`. This is derived from the clock, not latched. |
| `restartExpired` (SF) | SF | `sfleet/projection.py:381` | `public_lifecycle` | `def public_lifecycle(` | Publishes `grace_until`. |
| `incidents` | none | none | none | none | Proof-only (section 13). |
| `bindingHistory` | none | none | none | none | Proof-only (section 13). |
| `receiptHistory` | none | none | none | none | Proof-only (section 13). |

### 12.2 Actions and invariants

| TLA+ name | Repo | `path:line` | Symbol | Unique substring | What it does |
| --- | --- | --- | --- | --- | --- |
| `Init` | QD | `apps/server/qd-web/v2_store.py:439` | `ingest_decision` | `return Decision("bind")` | First snapshot binds the ledger to its sender. |
| `Init` | QD | `apps/server/qd-web/v2_store.py:987` | `ingest_snapshot` | `"INSERT INTO ledger_bindings VALUES(` | Writes the first binding. |
| `Receive` (route) | QD | `apps/server/qd-web/bot_routes.py:183` | `BotRoutes._snapshot` | `def _snapshot(self, credential` | `POST /bot/fleet/snapshot`. Takes the sender from the machine credential. |
| `Receive` (sender) | QD | `apps/server/qd-web/bot_routes.py:190` | `_snapshot` | `ingest = self.store.ingest_snapshot(machine_uid, nonce, snapshot)` | Authenticated `machine_uid`. |
| `Receive` (entry) | QD | `apps/server/qd-web/v2_store.py:959` | `ingest_snapshot` | `def ingest_snapshot(` | Whole accept path. |
| `Receive` (format and digest) | QD | `apps/server/qd-web/v2_store.py:521` | `snapshot_problem` | `def snapshot_problem(` | Format and shape check. |
| `Receive` (format and digest) | QD | `apps/server/qd-web/v2_store.py:549` | `snapshot_problem` | `digest != snapshot_digest(snapshot)` | A digest mismatch is a 400, not a binding change. |
| `Receive` (decision) | QD | `apps/server/qd-web/v2_store.py:982` | `ingest_snapshot` | `decision = ingest_decision(binding, machine_uid, session_nonce, epoch, seq, digest)` | One decision per snapshot. |
| `Receive` (owner first) | QD | `apps/server/qd-web/v2_store.py:440` | `ingest_decision` | `if binding.machine_uid != machine_uid:` | Owner check precedes every position compare. |
| `Receive` (foreign) | QD | `apps/server/qd-web/v2_store.py:441` | `ingest_decision` | `return Decision("claimed_twice", "second_machine")` | A foreign sender at any position is a claim. |
| `Receive` (claim write) | QD | `apps/server/qd-web/v2_store.py:992` | `ingest_snapshot` | `"INSERT OR IGNORE INTO ledger_claimers VALUES(?,?,?)"` | Records the claimer. |
| `Receive` (awaiting fence) | QD | `apps/server/qd-web/v2_store.py:443` | `ingest_decision` | `return Decision("claimed_twice", "awaiting_fence")` | Stays claimed until fenced. |
| `Receive` (rewind) | QD | `apps/server/qd-web/v2_store.py:451` | `ingest_decision` | `if seen < high:` | Older position. |
| `Receive` (rewind) | QD | `apps/server/qd-web/v2_store.py:452` | `ingest_decision` | `if binding.session_nonce != session_nonce:` | Different nonce. |
| `Receive` (rewind) | QD | `apps/server/qd-web/v2_store.py:453` | `ingest_decision` | `return Decision("mismatch", REWOUND)` | Rewind in a new session latches `mismatch`. |
| `Receive` (late) | QD | `apps/server/qd-web/v2_store.py:454` | `ingest_decision` | `return Decision("late")` | Same nonce, older position: ignored. |
| `Receive` (divergence) | QD | `apps/server/qd-web/v2_store.py:455` | `ingest_decision` | `if seen == high:` | Same position. |
| `Receive` (divergence) | QD | `apps/server/qd-web/v2_store.py:457` | `ingest_decision` | `return Decision("mismatch", DIVERGED)` | Another digest at that position latches `mismatch`. |
| `Receive` (equal match) | QD | `apps/server/qd-web/v2_store.py:458` | `ingest_decision` | `return Decision("refresh")` | Equal stamp: refresh. |
| `Receive` (higher) | QD | `apps/server/qd-web/v2_store.py:459` | `ingest_decision` | `return Decision("advance")` | Higher position: advance. |
| `Receive` (mismatch write) | QD | `apps/server/qd-web/v2_store.py:997` | `ingest_snapshot` | `"UPDATE ledger_bindings SET mismatch_reason = ?, updated_at = ? WHERE ledger_id = ?"` | Latches `mismatch`. |
| `Receive` (refresh write) | QD | `apps/server/qd-web/v2_store.py:1002` | `ingest_snapshot` | `"UPDATE ledger_bindings SET session_nonce = ?, "` | Stores the nonce and clears the mismatch (line 1003). |
| `Receive` (advance write) | QD | `apps/server/qd-web/v2_store.py:1008` | `ingest_snapshot` | `"UPDATE ledger_bindings SET highest_seen_epoch = ?, "` | Commits the higher stamp to `state.db`. |
| `Receive` (install after commit) | QD | `apps/server/qd-web/v2_store.py:1017` | `ingest_snapshot` | `installing = decision.outcome in ("bind", "advance") or (` | Install runs after the state transaction closes. |
| `Receive` (install after commit) | QD | `apps/server/qd-web/v2_store.py:1021` | `ingest_snapshot` | `self._install(machine_uid, snapshot, now)` | Swaps only this ledger. |
| `Receive` (lag repair) | QD | `apps/server/qd-web/v2_store.py:1018` | `ingest_snapshot` | `decision.outcome == "refresh" and self._installed(ledger_id) != (machine_uid, epoch, seq, digest)` | An equal stamp reinstalls if the installed row is absent, different, or from another machine. |
| `Receive` (unsupported format) | QD | `apps/server/qd-web/v2_store.py:930` | `_flag_unsupported` | `def _flag_unsupported(` | Foreign sender becomes a claimer. The owner gets `mismatch(unsupported_format)`. |
| `Receive` (broken variant) | QD | `apps/server/qd-web/v2_store.py:440` | `ingest_decision` | `if binding.machine_uid != machine_uid:` | The planted bug has no code. It would be the lower-position check (line 451) running before this owner check. The order here is correct. |
| `OfferMatching` | QD | `packages/qd-cli/qd_cli/uplink.py:752` | `Uplink.push_snapshot` | `ack = self.server.post_snapshot(self.session_nonce, document)` | Offers the latest `fleet/1` bytes with the session nonce. |
| `OfferMatching` (sender) | QD | `packages/qd-cli/qd_cli/uplink.py:1086` | `HttpUplinkServer.post_snapshot` | `self._post_json("/bot/fleet/snapshot", body)` | `POST /bot/fleet/snapshot`. A `claimed_twice` or `mismatch` answer is a refusal (line 1091). |
| `OfferMatching` (latest bytes) | QD | `packages/qd-cli/qd_cli/uplink.py:288` | `load_snapshot` | `if digest != snapshot_digest(document):` | Only a `fleet/1` file that matches its own digest is offered. |
| `OfferMatching` (SF latest bytes) | SF | `sfleet/writer.py:1108` | `_serve_locked` | `projection.publish(conn, locations["root"], fleet, cfg, writer_up=writer_up)` | The writer keeps the latest bytes current. |
| `InstallMatching` | QD | `apps/server/qd-web/v2_store.py:1000` | `ingest_snapshot` | `elif decision.outcome == "refresh":` | Equal-stamp acceptance. |
| `InstallMatching` | QD | `apps/server/qd-web/v2_store.py:1018` | `ingest_snapshot` | `self._installed(ledger_id) != (machine_uid, epoch, seq, digest)` | Reinstall for that ledger only. |
| `AdvanceA` (SF side) | SF | `sfleet/projection.py:825` | `_advance` | `def _advance(` | Increments `projection_seq` when content changes. |
| `AdvanceA` (SF side) | SF | `sfleet/projection.py:857` | `publish` | `def publish(` | Writes the new stamp. |
| `AdvanceA` (QD side) | QD | `apps/server/qd-web/v2_store.py:1006` | `ingest_snapshot` | `elif decision.outcome == "advance":` | Advances high water. |
| `AdvanceA` (crash between commits) | QD | `apps/server/qd-web/v2_store.py:663` | `_write_state` | `def _write_state(self)` | State commit closes first. |
| `AdvanceA` (crash between commits) | QD | `apps/server/qd-web/v2_store.py:674` | `_write_projection` | `def _write_projection(self)` | A separate transaction then writes `projection.db`. |
| `ProbeSnapshots` | QD | `apps/server/qd-web/v2_store.py:440` | `ingest_decision` | `if binding.machine_uid != machine_uid:` | Foreign claim at any position. |
| `ProbeSnapshots` | QD | `apps/server/qd-web/v2_store.py:451` | `ingest_decision` | `if seen < high:` | Lower position, split by nonce. |
| `ProbeSnapshots` | QD | `apps/server/qd-web/v2_store.py:455` | `ingest_decision` | `if seen == high:` | Equal coordinates with a different digest. |
| `ProbeSnapshots` | QD | `apps/server/qd-web/v2_store.py:523` | `snapshot_problem` | `return UNSUPPORTED` | Unsupported format. |
| `ChangeLink` / `UpdateLink` | QD | `apps/server/qd-web/v2_store.py:371` | `machine_state` | `if heard_at is None:` | Start of the mode computation. |
| `ChangeLink` / `UpdateLink` | QD | `apps/server/qd-web/v2_store.py:383` | `machine_state` | `if silent >= STALE_AFTER:` | The stale mode. |
| `ChangeLink` / `UpdateLink` | QD | `apps/server/qd-web/v2_store.py:385` | `machine_state` | `return "connected" if stream_open else "syncing"` | Connected only while a stream is open. |
| `ChangeLink` / `UpdateLink` | QD | `apps/server/qd-web/v2_store.py:816` | `stream_opened` | `def stream_opened(self, machine_uid` | Stream opens at once, with no wait on any snapshot. |
| `ChangeLink` / `UpdateLink` | QD | `apps/server/qd-web/bot_routes.py:379` | `BotRoutes.commands` | `opened=lambda: store.stream_opened(machine_uid),` | Binds the stream hooks. |
| `ChangeLink` / `UpdateLink` (nonce) | QD | `apps/server/qd-web/v2_store.py:983` | `ingest_snapshot` | `self._note_session(state, machine_uid, session_nonce, now)` | Records the nonce on each snapshot. |
| `ChangeLink` / `UpdateLink` (nonce rotation) | QD | `packages/qd-cli/qd_cli/uplink.py:943` | `Uplink.session` | `self.rotate()` | Each new stream session starts with a new nonce. |
| `ChangeLink` / `UpdateLink` (reconnect) | QD | `packages/qd-cli/qd_cli/uplink.py:965` | `Uplink.run` | `self.rest(stop, self.backoff)` | A lost link ends the session. The uplink waits 1 s to 60 s and opens a new one. |
| `ExpireRestart` | QD | `apps/server/qd-web/v2_store.py:389` | `restart_grace` | `return lifecycle == "restarting" and grace_until is not None and now < grace_until` | Server time past `grace_until` turns `restarting` into `down`. |
| `RebuildProjection` | QD | `apps/server/qd-web/v2_store.py:692` | `V2Store.drop_projection` | `def drop_projection(self)` | Deletes `projection.db` and recreates it empty. Only tests call it. |
| `RebuildProjection` | QD | `apps/server/qd-web/v2_store.py:698` | `drop_projection` | `self._projection = _open(self.projection_path, PROJECTION_SCHEMA)` | `state.db` is untouched. |
| `RebuildProjection` | QD | `apps/server/qd-web/v2_http.py:30` | `PROJECTION_FILE` | `PROJECTION_FILE = "projection.db"` | A separate file from `state.db` (line 29). |
| `RecordAnswer` | QD | `apps/server/qd-web/bot_routes.py:195` | `_answer` | `def _answer(self, credential` | Route `POST /bot/fleet/answer-receipt`. |
| `RecordAnswer` | QD | `apps/server/qd-web/v2_store.py:1602` | `_settle` | `"INSERT OR IGNORE INTO answer_receipts` | Writes `state.db.answer_receipts`. |
| `ChangeFencePending` (add) | QD | `apps/server/qd-web/v2_store.py:1570` | `record_command` | `"INSERT INTO pending_commands VALUES(` | A pending fence appears with the command. |
| `ChangeFencePending` (add) | QD | `apps/server/qd-web/v2_store.py:1708` | `expired_fences` | `"UPDATE pending_commands SET fence_dispatched_at = ? WHERE request_key = ?"` | A fence becomes active when dispatched (also at line 1062). |
| `ChangeFencePending` (remove) | QD | `apps/server/qd-web/v2_store.py:1618` | `_settle` | `"DELETE FROM pending_commands WHERE request_key = ?"` | A receipt from the owner removes it. |
| `ChangeFencePending` (writes re-enabled) | QD | `apps/server/qd-web/v2_store.py:425` | `ledger_state` | `if not installed or fences_pending:` | Writes return when no dispatched fence remains. |
| `DrainAndFence(to)` | SF | `sfleet/ops.py:4163` | `ops_move` | `def ops_move(` | Move entry point. |
| `DrainAndFence(to)` | SF | `sfleet/ops.py:4217` | `ops_move` | `require_human_confirmation(fleet, "move --cutover", summary)` | Cutover needs a human at a terminal. |
| `DrainAndFence(to)` | SF | `sfleet/ops.py:1825` | `_export_fleet_bundle` | `"state": "migrating", "reason": "export"` | Drain step. |
| `DrainAndFence(to)` | SF | `sfleet/ops.py:1831` | `_export_fleet_bundle` | `stopped = writer.stop_daemon(fleet)` | Stops the writer. |
| `DrainAndFence(to)` (next epoch) | SF | `sfleet/ops.py:2228` | `mark_source_moved` | `"epoch": old_epoch + 1,` | The next epoch is the local epoch plus 1. |
| `DrainAndFence(to)` (next epoch) | QD | `apps/server/qd-web/v2_store.py:896` | `assign_epoch` | `assigned = max(int(row[0]), int(row[1] or 0)) + 1` | The QD-side form: max(highest_seen, assigned) + 1. |
| `DrainAndFence(to)` (next epoch) | QD | `apps/server/qd-web/captain_v2.py:435` | `CaptainRoutes._post` | `assigned = self.store.assign_epoch(epoch.group(1))` | Captain route `POST /captain/api/ledgers/{id}/assign-epoch`. |
| `PublishFinal` | SF | `sfleet/ops.py:2235` | `mark_source_moved` | `projection.publish(conn, locations["root"], fleet, config, writer_up=False)` | Publishes the final snapshot. |
| `PublishFinal` | SF | `sfleet/projection.py:387` | `public_lifecycle` | `return "moved", None,` | Carries `lifecycle = moved` and `moved_to`. |
| `PublishFinal` (QD) | QD | `apps/server/qd-web/v2_store.py:1006` | `ingest_snapshot` | `elif decision.outcome == "advance":` | The final snapshot is an ordinary advance. |
| `PublishFinal` (QD) | QD | `apps/server/qd-web/v2_store.py:21` | `DOWN_LIFECYCLES` | `DOWN_LIFECYCLES = frozenset({"down", "paused", "moved"})` | `moved` shows as `down`. |
| `CompleteHandoff` | QD | `apps/server/qd-web/v2_store.py:862` | `fence_machine` | `"UPDATE ledger_bindings SET machine_uid = ?, "` | The only code that changes the owner. It is the heir branch of a Captain fence. |
| `CompleteHandoff` | QD | `apps/server/qd-web/v2_store.py:863` | `fence_machine` | `"session_nonce = NULL, updated_at = ? WHERE ledger_id = ?"` | Clears the nonce for the heir. |
| `CompleteHandoff` | none | none | none | none | ABSENT as a handoff confirmation. See section 13. |
| `PublishSuccessor` | QD | `apps/server/qd-web/v2_store.py:441` | `ingest_decision` | `return Decision("claimed_twice", "second_machine")` | The successor is a second machine until the Captain fences the old owner. |
| `PublishSuccessor` | QD | `apps/server/qd-web/v2_store.py:447` | `ingest_decision` | `return Decision("advance", "epoch_assigned")` | After a mismatch, a snapshot at the assigned epoch or later advances. |
| `PublishSuccessor` | SF | `sfleet/ops.py:2106` | `_import_fleet_bundle` | `imported_epoch = db.bump_epoch(conn) if cutover else db.ledger_epoch(conn)` | The target's epoch under cutover. |
| `CaptainFence` | QD | `apps/server/qd-web/captain_v2.py:26` | `MACHINE_FENCE` | `MACHINE_FENCE = re.compile(` | Route `POST /captain/api/machines/{uid}/fence`. |
| `CaptainFence` | QD | `apps/server/qd-web/captain_v2.py:432` | `_post` | `result = self.store.fence_machine(fence.group(1))` | Calls the store. Needs a fresh sign-in (line 429). |
| `CaptainFence` | QD | `apps/server/qd-web/captain_v2.py:433` | `_post` | `self._disconnect(fence.group(1))` | Drops the machine's streams. |
| `CaptainFence` | QD | `apps/server/qd-web/v2_store.py:839` | `fence_machine` | `def fence_machine(self, machine_uid` | Whole fence. |
| `CaptainFence` (claim cleared) | QD | `apps/server/qd-web/v2_store.py:877` | `fence_machine` | `state.execute("DELETE FROM ledger_claimers WHERE machine_uid = ?"` | Clears the fenced machine's claims. |
| `CaptainFence` (no timeout) | QD | `apps/server/qd-web/v2_store.py:443` | `ingest_decision` | `return Decision("claimed_twice", "awaiting_fence")` | No timeout releases a claim. |
| `ExclusiveOwnerOrClaimedTwice` | QD | `apps/server/qd-web/v2_store.py:415` | `ledger_state` | `if claimed_twice:` | A claim gives `claimed_twice`, first in precedence. |
| `ExclusiveOwnerOrClaimedTwice` | QD | `apps/server/qd-web/v2_store.py:440` | `ingest_decision` | `if binding.machine_uid != machine_uid:` | Owner first. |
| `ExclusiveOwnerOrClaimedTwice` | QD | `apps/server/qd-web/v2_store.py:135` | `ledger_claimers` | `"PRIMARY KEY(ledger_id, machine_uid)) STRICT"` | One claim row per machine. |
| `ExclusiveOwnerOrClaimedTwice` (writable) | QD | `apps/server/qd-web/captain_v2.py:229` | `_current` | `if state != "current":` | A claimed ledger refuses writes. |
| `MismatchDisables` | QD | `apps/server/qd-web/v2_store.py:417` | `ledger_state` | `if mismatch:` | `mismatch` is second in precedence. |
| `MismatchDisables` | QD | `apps/server/qd-web/v2_store.py:444` | `ingest_decision` | `if binding.mismatch_reason not in (None, UNSUPPORTED):` | A latched mismatch stays until an assigned epoch arrives. |
| `NoSilentRewindAccepted` | QD | `apps/server/qd-web/v2_store.py:453` | `ingest_decision` | `return Decision("mismatch", REWOUND)` | A rewind is flagged. |
| `NoSilentRewindAccepted` | QD | `apps/server/qd-web/v2_store.py:997` | `ingest_snapshot` | `"UPDATE ledger_bindings SET mismatch_reason = ?` | The flag is written. |
| `NoDivergentDigestAccepted` | QD | `apps/server/qd-web/v2_store.py:457` | `ingest_decision` | `return Decision("mismatch", DIVERGED)` | A divergent digest is flagged. |
| `ProjectionRebuildPreservesTerminalReceipts` | QD | `apps/server/qd-web/v2_http.py:207` | `Hosted.__init__` | `self.store = v2_store.V2Store(root / STATE_FILE, root / PROJECTION_FILE` | Two files, two connections. |
| `ProjectionRebuildPreservesTerminalReceipts` | QD | `apps/server/qd-web/v2_store.py:627` | `V2Store.__init__` | `self._projection = _open(self.projection_path, PROJECTION_SCHEMA)` | Separate schema. |
| `ProjectionRebuildPreservesTerminalReceipts` | QD | `apps/server/qd-web/v2_store.py:692` | `drop_projection` | `def drop_projection(self)` | Touches only `projection.db`. |
| `ProjectionRebuildPreservesTerminalReceipts` | QD | `apps/server/qd-web/tests/test_v2_store.py:274` | test | `self.store.drop_projection()` | Test. Lines 284 and 294 are further uses. |
| `SiblingLedgerIndependence` | QD | `apps/server/qd-web/v2_store.py:1145` | `_ledger_facts` | `def _ledger_facts(self, binding` | State is computed per ledger from that ledger's rows. |
| `SiblingLedgerIndependence` | QD | `apps/server/qd-web/v2_store.py:1258` | `V2Store.fleets` | `def fleets(self, seat_cards` | Loops ledgers independently. |
| `SiblingLedgerIndependence` | QD | `apps/server/qd-web/v2_store.py:1172` | `_ledger_facts` | `WHERE ledger_id = ? AND fence_dispatched_at IS NOT NULL` | Fences are scoped to one ledger. |
| `HealthyProjectionEventuallyCatchesUp` | QD | `apps/server/qd-web/v2_store.py:1018` | `ingest_snapshot` | `self._installed(ledger_id) != (machine_uid, epoch, seq, digest)` | An equal-stamp snapshot repairs a missing or lagging projection, or one a former owner installed. |
| `Fairness` (`WF` on Offer and Install) | none | none | none | none | No code. Offer is the uplink's 1 s tick (`Uplink.push`, `packages/qd-cli/qd_cli/uplink.py:790`). Install runs when a snapshot arrives. |
| `LedgerState(l)` | QD | `apps/server/qd-web/v2_store.py:404` | `ledger_state` | `def ledger_state(` | The model's `LedgerState`. |
| `LedgerState(l)` precedence | QD | `apps/server/qd-web/v2_store.py:415` | `ledger_state` | `if claimed_twice:` | 1. `claimed_twice`. |
| `LedgerState(l)` precedence | QD | `apps/server/qd-web/v2_store.py:417` | `ledger_state` | `if mismatch:` | 2. `mismatch`. |
| `LedgerState(l)` precedence | QD | `apps/server/qd-web/v2_store.py:419` | `ledger_state` | `if lifecycle in DOWN_LIFECYCLES:` | 3. `down`. |
| `LedgerState(l)` precedence | QD | `apps/server/qd-web/v2_store.py:421` | `ledger_state` | `if lifecycle == "restarting":` | 4. `restarting`. |
| `LedgerState(l)` precedence | QD | `apps/server/qd-web/v2_store.py:423` | `ledger_state` | `if machine != "connected":` | 5. Machine state (offline, stale or syncing). |
| `LedgerState(l)` precedence | QD | `apps/server/qd-web/v2_store.py:425` | `ledger_state` | `if not installed or fences_pending:` | 6. `syncing`. |
| `LedgerState(l)` precedence | QD | `apps/server/qd-web/v2_store.py:427` | `ledger_state` | `return "current" if lifecycle == "running" else "mismatch"` | 7. `current`. |
| `LedgerState(l)` (feeder) | QD | `apps/server/qd-web/v2_store.py:1175` | `_ledger_facts` | `state = ledger_state(` | Call site. |
| `LedgerState(l)` (feeder) | QD | `apps/server/qd-web/v2_store.py:1147` | `_ledger_facts` | `"SELECT epoch, seq, digest, fleet, lifecycle, grace_until, "` | Lifecycle and grace come from `projection.db`. |
| `LedgerState(l)` (local twin) | QD | `apps/server/qd-local/fleetbridge.py:149` | `ledger_state` | `def ledger_state(facts` | Local twin with fewer states. |
| `Writable(l)` / `409 ledger_not_current` | QD | `apps/server/qd-web/captain_v2.py:224` | `CaptainRoutes._current` | `def _current(self, ledger_id` | Writable check for hosted writes. |
| `Writable(l)` / `409 ledger_not_current` | QD | `apps/server/qd-web/captain_v2.py:228` | `_current` | `state = self.store.ledger_status(ledger_id)` | Reads the state. |
| `Writable(l)` / `409 ledger_not_current` | QD | `apps/server/qd-web/captain_v2.py:229` | `_current` | `if state != "current":` | Only `current` is writable. |
| `Writable(l)` / `409 ledger_not_current` | QD | `apps/server/qd-web/captain_v2.py:230` | `_current` | `RouteRefusedError(409, "ledger_not_current", {"ledgerState": state})` | The refusal, with `ledgerState` in the body. |
| `Writable(l)` / `409 ledger_not_current` (local) | QD | `apps/server/qd-local/fleetdesk.py:282` | `FleetDesk._current` | `def _current(self, ledger_id` | Same guard on the local desk. |
| `Writable(l)` / `409 ledger_not_current` (local) | QD | `apps/server/qd-local/fleetdesk.py:289` | `_current` | `raise RefusedError(409, "ledger_not_current", extra=extra)` | Local refusal. |
| `Writable(l)` / `409 ledger_not_current` (contract) | QD | `apps/server/api/home-v2/contract.json:84` | contract | `"ledger_not_current": 409,` | Contract entry. |
| `Writable(l)` / `409 ledger_not_current` (doc) | QD | `apps/server/qd-web/README.md:177` | doc | `409 `ledger_not_current` with `ledgerState`` | Documents the refusal. |
| `Writable(l)` (tests) | QD | `apps/server/qd-web/tests/test_v2_routes.py:494` | test | `"ledger_not_current", "ledgerState": "claimed_twice"` | Test. Line 598 has the `syncing` case. |

### 12.3 Fairness and scope

- `WF_vars(OfferMatching(l))` for each ledger: once its authorized producer has a matching snapshot
  and can continuously send it to repair a missing or lagging projection, the uplink eventually offers
  it. No fairness is imposed on recovery of the other ledger.
- `WF_vars(InstallMatching(l))` for each ledger: a continuously deliverable offered matching snapshot
  eventually runs `qd-web` snapshot acceptance and the swap. A newer high water or a nonce rotation can
  invalidate an offer; with a stable healthy owner the latest snapshot can be offered again. A rebuild
  does not cancel an offered packet.
- `HealthyProjectionEventuallyCatchesUp` checks every projection gap, including after a rebuild or a
  split durable and projection commit, provided that ledger eventually stays healthy.
- The finite model bounds high-water changes and reconnects. It does not assume recovery of a down
  writer, a Captain fence, or reconciliation of every pending hold to prove projection catch-up.
- Clock and grace predicates are abstract phases, and digests are symbolic content identities.
- A fresh-ledger restore is a different lineage and is not modeled. The manual disaster-recovery path
  without a published old-writer fence is not modeled as a successful move.
- `Next`, `Spec` and `BrokenSpec` compose the mapped actions. None is a separate production dispatch
  path. TLC deadlock checking is off, because an offline ledger may stutter.

## 13. Absent and proof-only

### Absent from the code

| Item | What was searched | Result |
| --- | --- | --- |
| Replay of a primary the stream missed | `v2_live.py:107` drops a command when no stream is open. `packages/qd-cli/qd_cli/uplink.py` asks for no replay: `Uplink.handle` (`:793`) takes only what the stream sends. | ABSENT on both sides. The command stays `unknown` until its fence settles it. |
| A durable uplink queue | `Fleet.pushed` and `Fleet.fences` are fields in memory (`packages/qd-cli/qd_cli/uplink.py:179`, `:177`). | ABSENT. A restart opens a new session: every snapshot goes out again and qd-web returns the due fences (`v2_store.py:1059`). |
| `qd-local` "registered daemon" | `grep bridge_register|bridge_pid|whoami` over QD: none. `bridge_register` is SF `sfleet/writer.py:1195`. `qd-local/seatsock.py:142` `_register` is chat seat registration. | ABSENT. |
| `require_human_confirmation` in `qd-local` | `grep require_human_confirmation|human_tty` over `apps/server`: none. | ABSENT in QD. It is SF `sfleet/ops.py:284`. |
| `CompleteHandoff` as "confirm final `moved_to`, rotate successor nonce" | `grep moved_to` in `apps/server/qd-web`: only `v2_store.py:68` (`SNAPSHOT_KEYS`) and test support. `moved_to` is never read. | ABSENT. The nearest code is the owner-change in `fence_machine` (`v2_store.py:862`). |
| `handoff` state, `Retired` rule for the old machine after handoff | Same search. | ABSENT. Only revoked credentials retire a machine (`v2_store.py:851`). |
| "Settings → Machines & Sources" UI | `grep "Machines & Sources"` over QD: none. The API route is `captain_v2.py:26`. | ABSENT as UI. The API exists. |
| Same-ledger restore with a fresh epoch | `grep restore|epoch_reuse` in `sfleet/ops.py` and `sfleet/cli.py`: none. | ABSENT. `ops move --import` without `--cutover` keeps the epoch (`ops.py:2106`). |
| Planted bug in `HoldTokensAndOfflineBroken` (fence replies `voided` without writing the tombstone) | `sfleet/db.py:1290` inserts unconditionally. | No code counterpart. It is a mutation of the INSERT at line 1290. |
| Planted bug in `CrossMachineLedgerBroken` (lower-position check before owner check) | `v2_store.py:440` owner check precedes `:451`. | No code counterpart. It is a reorder of lines 440 and 451. |
| `drop_projection` as a production path | Callers found only in tests. `README.md:161` says an operator may delete the file. | Production trigger ABSENT. |

### Proof-only, with no code counterpart by design

- `HoldTokensAndOffline`: `pending.mintedFrom`, `voidedFences`, `applyCount`, `auditFailures`, and `Tick` and `now` as a bounded clock. Also the observer `ObserveResolve`, the `Offer`/`Token` abstractions, and `Unknown` as a derived predicate.
- `CrossMachineLedger`: `incidents`, `bindingHistory`, `receiptHistory`, `DurableView`. `Digest` and `Stamp` are symbolic stand-ins for the canonical digest at `v2_store.py:320`. The `Healthy` and `CaughtUp` predicates are derived in `_ledger_facts`, with no variable of their own.
- Fairness clauses (`WF_vars`, `SF_vars`) have no code. The nearest are the 1 s sweep at `v2_http.py:422` and the uplink's 1 s tick at `packages/qd-cli/qd_cli/uplink.py:790`.

## 14. Where the code differs from the models

The models follow the Master Spec. The code at the two commits named in section 9 differs from it in
these places. Each item states what the models or the Master Spec say, then what the code does.

1. **A `qd uplink` exists.** The Master Spec anchors `DeliverPrimary`, `Reconnect`, `RecordAnswer`, `Fence` and `OfferMatching` on it. The code agrees: `qd uplink run` (`packages/qd-cli/qd_cli/cli.py:347`, `cmd_uplink_run`) runs `Uplink.run` (`packages/qd-cli/qd_cli/uplink.py:889`). The item keeps its number so that the others keep theirs.
2. **Hold token attached by the uplink from a local-only file.** The code agrees. The uplink reads that file (`uplink.py:754`, `read_hold_token`), as the local desk does (`fleetbridge.py:436`, `fleetdesk.py:458`). qd-web publishes `{"command", "note"}` with no token (`captain_v2.py:255`).
3. **Uplink "always forwards `card_resolve`, including retry after token lookup misses".**
   - The uplink forwards a missing or stale token as `None` (`uplink.py:392`, `read_hold_token`). It makes one socket call for each delivered command (`uplink.py:744`) and does not look the token up again.
   - The local desk forwards a missing token file as `local_hold_token = None`: `fleetbridge.py:437-438`, by line count.
   - The local desk does not forward an unsafe token file on a one-way card (`fleetdesk.py:460-461`, `raise RefusedError(503, "unavailable")`).
4. **Route `POST /captain/cards/{id}/answer` for hosted cards.** The hosted fleet route is `/captain/cards/fleet:{ledger}:{epoch}:{card}/answer` (`captain_v2.py:21`). The generic `{id}` route is the legacy seat-card route (`application.py:230`, `webapp.py:16`).
5. **"The route checks `SocketApprovalGate` and `ledgerState`" as one action.** The gate (`auth_bridge.py:158`) checks session and CSRF. Freshness is `captain_v2.py:185`. The ledger-state check is separate (`captain_v2.py:224-230`).
6. **"Envelope bytes remain available for delayed/replayed delivery" and the primary is pushed on SSE.** `CommandHub.publish` drops the command when no stream is open (`v2_live.py:106-107`, `stream.put(text)`). Nothing re-sends the stored envelope. Only fences are redelivered (`v2_store.py:1047`).
7. **"`qd-local` registered daemon, `require_human_confirmation` for `human_tty`".** Neither exists in `qd-local` (section 13). The local desk is classified by kernel facts like any caller (`sfleet/writer.py:323`).
8. **Local keys expire (model gives them `now+1`).** The `qd-local` request carries no expiry (`fleetdesk.py:464-474`, no `expires_at_unix`). The writer stores `"expires_at_unix": None` (`sfleet/db.py:1062`). Only the `sfleet` CLI sets a 30 s expiry (`cli.py:776`).
9. **`web` and `human_tty` unsigned commands are accepted (model `SocketAccepted`).** Once keys are pinned, every unsigned signed-kind command is refused for every caller (`sfleet/writer.py:394`, `:1184`). The model is looser than the code.
10. **Identity mismatches collapse to `superseded`.** A wrong `ledger_id` is unrecorded (`sfleet/db.py:1275-1276`; test at `tests/test_comp3_commands.py:164`). A wrong epoch is a recorded rejection (`db.py:1253-1254`). `machine_uid` is checked before the transaction (`writer.py:400`, `machine_mismatch`).
11. **Terminal outcomes are applied, superseded, already_resolved, expired, voided.** The store also settles `rejected` (`v2_store.py:33`) and `unverifiable` (`:34`). `unverifiable` is not final: a terminal receipt from the ledger's owner replaces it (`:1669-1678`).
12. **`RecordAnswer` needs `Online`.** `record_receipt` checks the owner and pending row only (`v2_store.py:1654-1656`). It does not check stream or ledger state.
13. **`NoOfflineApprovalQueued` holds at mint time.** The check (`captain_v2.py:244`) and the insert (`:254`) are separate transactions. A state change between them could queue a command.
14. **`ledger_bindings` carries the fault latches.**
    - The claim is its own table (`v2_store.py:132`).
    - `mismatch` is a column (`:127`).
    - `restartExpired` is not stored. It is computed from the clock (`:388-389`, `:421-422`).
15. **`LedgerState` takes lifecycle from the durable binding digest.** `ledger_state` takes lifecycle and grace from `projection.db` (`v2_store.py:1147`). An empty projection gives `syncing`, not `down`.
16. **`mismatch` clears only on handoff.**
    - `unsupported_format` clears on the next valid snapshot (`v2_store.py:1002-1013`).
    - Other mismatches clear on `assign_epoch` plus a snapshot at that epoch or later (`:445-447`, `:888-898`).
17. **`CompleteHandoff` confirms the final `moved_to` and rotates the successor nonce.** No such code. The owner changes only in `fence_machine` (`v2_store.py:862-863`). The ledger then stays `syncing` until the new owner's own snapshot is installed (`:1165`). A `moved` lifecycle shows as `down` (`:21`, `:419`).
18. **"Only Captain fence or completed handoff retires a claim."** Only `fence_machine` does (`v2_store.py:877`).
19. **`CaptainFence` fences the losing machine only.** It also hands the ledger to the earliest claimer when the owner is fenced (`v2_store.py:857-870`). It then settles that ledger's pending commands as `unverifiable` with reason `owner_fenced` (`:870`, `:1627`), because the fenced owner can no longer report them. A terminal receipt from the new owner replaces that record (`:1669-1678`).
20. **`ops move` allocates `highest_seen_epoch + 1`.** `sfleet` uses its own ledger epoch plus 1 (`ops.py:2222`, `:2228`; `db.py:265`). It never sees QD's high water. The QD allocation is `assign_epoch` (`v2_store.py:896`), reachable by the Captain route (`captain_v2.py:435`) and used only for mismatch recovery (`:437-439`).
21. **Same-ledger restore is a fenced, fresh-epoch move.** No restore command exists. An import without `--cutover` reuses the epoch (`ops.py:2106`).
22. **`ChangeFencePending` clears only when reachable, caught up and running.** `record_receipt` has no such condition (`v2_store.py:1632-1691`). A pending fence also counts only once dispatched (`:1172`).
23. **`Retired` filters packets from fenced machines.** QD revokes the machine's credentials (`v2_store.py:851`, `:763`). It does not filter packets.
24. **Retiring the old machine after a completed handoff.** No code. The old machine would be a claimer again.
25. **`RebuildProjection` is a QD action.** Only tests call `drop_projection`. In production an operator deletes the file (`README.md:161`).
26. **"Settings → Machines & Sources" is the fence UI.** Only the API route exists (`captain_v2.py:26`, `:432`).
27. **`writer.py` runs the `card_resolve` transaction and receipt logic.** The logic is in `sfleet/db.py:1258` (`_run_receipt_command`). `writer.py` only authenticates and dispatches (`:1180`, `:1260`).

## 15. Running TLC on these models

From the repo root, with the wrapper of section 5:

```
run-tlc formal/HoldTokensAndOffline.tla -config HoldTokensAndOffline.cfg -metadir /tmp/qd-tlc
run-tlc formal/HoldTokensAndOfflineBroken.tla -config HoldTokensAndOfflineBroken.cfg -metadir /tmp/qd-tlc
run-tlc formal/CrossMachineLedger.tla -config CrossMachineLedger.cfg -metadir /tmp/qd-tlc
run-tlc formal/CrossMachineLedgerBroken.tla -config CrossMachineLedgerBroken.cfg -metadir /tmp/qd-tlc
```

These four runs are not part of `check_static.py`. Results with TLC 2.19:

| Config | Exit | Generated | Distinct | Depth | TLC result |
| --- | ---: | ---: | ---: | ---: | --- |
| `HoldTokensAndOffline.cfg` | 0 | 721051 | 9635 | 11 | `Model checking completed. No error has been found.` |
| `HoldTokensAndOfflineBroken.cfg` | 12 | varies with the worker count | varies | 7 | `Invariant NoApplyAfterVoidFence is violated.` |
| `CrossMachineLedger.cfg` | 0 | 555757 | 66672 | 20 | `Model checking completed. No error has been found.` |
| `CrossMachineLedgerBroken.cfg` | 12 | 14 | 11 | 2 | `Invariant ExclusiveOwnerOrClaimedTwice is violated.` |

A broken run stops at the first violation it finds, so its state counts depend on how many workers
TLC starts. The two passing counts do not.
