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
