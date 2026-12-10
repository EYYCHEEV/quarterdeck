---------------------------- MODULE SpoolWaiterReceipts ----------------------------
EXTENDS Integers, FiniteSets

CONSTANTS NumChat, NumNotice, NumWaiters,
          MaxCrash, MaxKill, MaxFail, MaxRestart, MaxFence, MaxFaults

ASSUME /\ NumChat \in 1..3
       /\ NumNotice \in 1..2
       /\ NumWaiters \in 1..3
       /\ MaxCrash \in Nat
       /\ MaxKill \in Nat
       /\ MaxFail \in Nat
       /\ MaxRestart \in Nat
       /\ MaxFence \in Nat
       /\ MaxFaults \in Nat

VARIABLES receipt, owed, homeReplies, receiptMax,
          spool, published, outbox, journal,
          gen, genMax, owner, grace,
          waiterGen, lock,
          phase, inv, wake, confirming, replyPend,
          transcript, outcome, handedOff,
          used, fences, unconfirmed

homeVars == <<receipt, owed, homeReplies, receiptMax>>
spoolVars == <<spool, published>>
waiterVars == <<waiterGen, lock>>
rtVars == <<phase, inv, wake, confirming, replyPend>>
txVars == <<transcript, outcome, handedOff>>
fenceVars == <<fences, unconfirmed>>

vars == <<receipt, owed, homeReplies, receiptMax,
          spool, published, outbox, journal,
          gen, genMax, owner, grace,
          waiterGen, lock,
          phase, inv, wake, confirming, replyPend,
          transcript, outcome, handedOff,
          used, fences, unconfirmed>>

ChatName == <<"c1", "c2", "c3">>
NoticeName == <<"n1", "n2">>
Chat == {ChatName[i] : i \in 1..NumChat}
Notice == {NoticeName[i] : i \in 1..NumNotice}
Msgs == Chat \cup Notice
Waiters == 1..NumWaiters
NoMsg == "none"
NoWaiter == 0
NotArmed == -1
Reasons == {"USER_CANCELED", "ERROR"}
ReceiptStates == {"None", "Sent", "Delivered", "Read"}
Phases == {"down", "idle", "running", "post", "failed"}
NoOutcome == [k \in {} |-> "running"]
EmptyOutbox == [delivered |-> {}, read |-> {}, reply |-> {}]

Rank(s) == CASE s = "None" -> 0
             [] s = "Sent" -> 1
             [] s = "Delivered" -> 2
             [] s = "Read" -> 3

Higher(a, b) == IF Rank(a) >= Rank(b) THEN a ELSE b

Answered(m) == \E f \in journal.answer : f[2] = m
DoneAny(m) == \E f \in journal.done : f[2] = m
Completed(m) == IF m \in Chat THEN Answered(m) ELSE DoneAny(m)

OfferInvs(m) == {f[2] : f \in {x \in journal.offer : x[1] = gen /\ x[3] = m}}
OfferedInGen(m) == OfferInvs(m) # {}
ConfirmedInGen(m) == <<gen, m>> \in journal.read \cup journal.done
OutcomeIs(g, i, o) == <<g, i>> \in DOMAIN outcome /\ outcome[<<g, i>>] = o
MarkedFailed(g, i) == \E r \in Reasons : <<g, i, r>> \in journal.failed
HandoffOk(g, i) == /\ <<g, i>> \in transcript
                   /\ OutcomeIs(g, i, "ok")
                   /\ ~MarkedFailed(g, i)

Unfinished == {m \in spool : OfferedInGen(m) /\ ~ConfirmedInGen(m) /\ ~Completed(m)}
Confirmable == {m \in Unfinished : \E i \in OfferInvs(m) : HandoffOk(gen, i)}
Fenceable == (Unfinished \ Confirmable) \ unconfirmed
Inject == {m \in spool : ~Completed(m) /\ ~OfferedInGen(m)}
Backlog == {m \in spool :
              /\ ~Completed(m)
              /\ \/ ~OfferedInGen(m)
                 \/ /\ m \notin unconfirmed
                    /\ \E i \in OfferInvs(m) : MarkedFailed(gen, i)}

Seen(m) == m \in handedOff \/ \E f \in journal.offer : f[3] = m /\ <<f[1], f[2]>> \in transcript
QueuedAnswers == UNION outbox.reply
Recoverable == {m \in QueuedAnswers : ~Answered(m)}
Replyable == {m \in Chat \cap spool : Seen(m) /\ ~Answered(m) /\ m \notin QueuedAnswers}

Armed(w) == waiterGen[w] # NotArmed
Stale(w) == waiterGen[w] # gen \/ phase = "down"
Live(w) == Armed(w) /\ ~Stale(w)

FaultsUsed == used.crash + used.kill + used.fail + used.restart
CanCrash == used.crash < MaxCrash /\ FaultsUsed < MaxFaults
CanKill == used.kill < MaxKill /\ FaultsUsed < MaxFaults
CanFail == used.fail < MaxFail /\ FaultsUsed < MaxFaults
CanRestart == used.restart < MaxRestart /\ FaultsUsed < MaxFaults

BumpGen ==
  /\ gen' = gen + 1
  /\ genMax' = IF gen + 1 > genMax THEN gen + 1 ELSE genMax
  /\ inv' = 0
  /\ journal' = [journal EXCEPT !.offer = {}, !.failed = {}, !.read = {}]
  /\ transcript' = {}
  /\ outcome' = NoOutcome

TrackReceiptMax == receiptMax' = [m \in Chat |-> Higher(receiptMax[m], receipt'[m])]

Release(w) == /\ waiterGen' = [waiterGen EXCEPT ![w] = NotArmed]
              /\ lock' = IF lock.holder = w THEN [lock EXCEPT !.holder = NoWaiter] ELSE lock

AnswerFacts(a) == {<<gen, m>> : m \in {x \in a : ~Answered(x)}}

Init ==
  /\ receipt = [m \in Chat |-> "None"]
  /\ owed = {}
  /\ homeReplies = {}
  /\ receiptMax = [m \in Chat |-> "None"]
  /\ spool = {}
  /\ published = {}
  /\ outbox = EmptyOutbox
  /\ journal = [offer |-> {}, failed |-> {}, read |-> {}, done |-> {}, answer |-> {}]
  /\ gen = 0
  /\ genMax = 0
  /\ owner = 0
  /\ grace = FALSE
  /\ waiterGen = [w \in Waiters |-> NotArmed]
  /\ lock = [holder |-> NoWaiter, gen |-> 0]
  /\ phase = "down"
  /\ inv = 0
  /\ wake = FALSE
  /\ confirming = NoMsg
  /\ replyPend = {}
  /\ transcript = {}
  /\ outcome = NoOutcome
  /\ handedOff = {}
  /\ used = [crash |-> 0, kill |-> 0, fail |-> 0, restart |-> 0]
  /\ fences = [m \in Msgs |-> 0]
  /\ unconfirmed = {}

HomeSend(i) ==
  /\ i \in 1..NumChat
  /\ receipt[ChatName[i]] = "None"
  /\ \A j \in 1..(i - 1) : receipt[ChatName[j]] # "None"
  /\ receipt' = [receipt EXCEPT ![ChatName[i]] = "Sent"]
  /\ TrackReceiptMax
  /\ owed' = owed \cup {ChatName[i]}
  /\ UNCHANGED <<homeReplies, spoolVars, outbox, journal, gen, genMax, owner, grace,
                 waiterVars, rtVars, txVars, used, fenceVars>>

NoticeEnqueue(m) ==
  /\ m \in Notice \ published
  /\ spool' = spool \cup {m}
  /\ published' = published \cup {m}
  /\ UNCHANGED <<homeVars, outbox, journal, gen, genMax, owner, grace,
                 waiterVars, rtVars, txVars, used, fenceVars>>

SessionStart ==
  /\ phase = "down"
  /\ BumpGen
  /\ owner' = owner + 1
  /\ phase' = "idle"
  /\ wake' = TRUE
  /\ UNCHANGED <<homeVars, spoolVars, outbox, grace, waiterVars,
                 confirming, replyPend, handedOff, used, fenceVars>>

WaiterArm(w) ==
  /\ phase = "idle"
  /\ ~Armed(w)
  /\ \A v \in 1..(w - 1) : Armed(v)
  /\ \/ /\ lock.holder = NoWaiter
        /\ waiterGen' = [waiterGen EXCEPT ![w] = gen]
        /\ lock' = [holder |-> w, gen |-> gen]
        /\ grace' = FALSE
        /\ UNCHANGED <<homeVars, spoolVars, outbox, journal, gen, genMax, owner,
                       rtVars, txVars, used, fenceVars>>
     \/ /\ lock.holder # NoWaiter
        /\ lock.gen = gen
        /\ UNCHANGED vars

WaiterFetchPublish(w, m) ==
  /\ Live(w)
  /\ m \in Chat
  /\ receipt[m] = "Sent"
  /\ m \notin outbox.delivered
  /\ spool' = spool \cup {m}
  /\ published' = published \cup {m}
  /\ outbox' = [outbox EXCEPT !.delivered = @ \cup {m}]
  /\ UNCHANGED <<homeVars, journal, gen, genMax, owner, grace, waiterVars,
                 rtVars, txVars, used, fenceVars>>

WaiterWakeExit(w) ==
  /\ Live(w)
  /\ Backlog # {}
  /\ Release(w)
  /\ wake' = TRUE
  /\ UNCHANGED <<homeVars, spoolVars, outbox, journal, gen, genMax, owner, grace,
                 phase, inv, confirming, replyPend, txVars, used, fenceVars>>

WaiterStaleExit(w) ==
  /\ Armed(w)
  /\ Stale(w)
  /\ Release(w)
  /\ UNCHANGED <<homeVars, spoolVars, outbox, journal, gen, genMax, owner, grace,
                 rtVars, txVars, used, fenceVars>>

WaiterKill(w) ==
  /\ Armed(w)
  /\ CanKill
  /\ Release(w)
  /\ used' = [used EXCEPT !.kill = @ + 1]
  /\ UNCHANGED <<homeVars, spoolVars, outbox, journal, gen, genMax, owner, grace,
                 rtVars, txVars, fenceVars>>

FlushDelivered(m) ==
  /\ m \in outbox.delivered
  /\ receipt' = [receipt EXCEPT ![m] = Higher(@, "Delivered")]
  /\ outbox' = [outbox EXCEPT !.delivered = @ \ {m}]
  /\ UNCHANGED <<owed, homeReplies, journal>>

FlushRead(m) ==
  /\ m \in outbox.read
  /\ receipt' = [receipt EXCEPT ![m] = Higher(@, "Read")]
  /\ outbox' = [outbox EXCEPT !.read = @ \ {m}]
  /\ UNCHANGED <<owed, homeReplies, journal>>

FlushReply(a) ==
  /\ a \in outbox.reply
  /\ receipt' = [m \in Chat |-> IF m \in a THEN Higher(receipt[m], "Read") ELSE receipt[m]]
  /\ owed' = owed \ a
  /\ homeReplies' = homeReplies \cup {a}
  /\ journal' = [journal EXCEPT !.answer = @ \cup AnswerFacts(a)]
  /\ outbox' = [outbox EXCEPT !.reply = @ \ {a}]

OutboxFlush ==
  /\ \E w \in Waiters : Armed(w)
  /\ \/ \E m \in Chat : FlushDelivered(m)
     \/ \E m \in Chat : FlushRead(m)
     \/ \E a \in outbox.reply : FlushReply(a)
  /\ TrackReceiptMax
  /\ UNCHANGED <<spoolVars, gen, genMax, owner, grace, waiterVars, rtVars, txVars,
                 used, fenceVars>>

PreHookReady ==
  /\ phase = "idle"
  /\ wake
  /\ replyPend = {}

RecoverAnswers ==
  /\ PreHookReady
  /\ confirming = NoMsg
  /\ Recoverable # {}
  /\ journal' = [journal EXCEPT !.answer = @ \cup AnswerFacts(Recoverable)]
  /\ UNCHANGED <<homeVars, spoolVars, outbox, gen, genMax, owner, grace, waiterVars,
                 rtVars, txVars, used, fenceVars>>

ConfirmOutboxRead(m) ==
  /\ confirming = NoMsg
  /\ m \in Chat \cap Confirmable
  /\ outbox' = [outbox EXCEPT !.read = @ \cup {m}]
  /\ confirming' = m
  /\ UNCHANGED <<homeVars, spoolVars, journal, gen, genMax, owner, grace, waiterVars,
                 phase, inv, wake, replyPend, txVars, used, fenceVars>>

ConfirmJournalRead(m) ==
  /\ confirming = m
  /\ journal' = [journal EXCEPT !.read = @ \cup {<<gen, m>>}]
  /\ confirming' = NoMsg
  /\ UNCHANGED <<homeVars, spoolVars, outbox, gen, genMax, owner, grace, waiterVars,
                 phase, inv, wake, replyPend, txVars, used, fenceVars>>

ConfirmDone(m) ==
  /\ confirming = NoMsg
  /\ m \in Notice \cap Confirmable
  /\ journal' = [journal EXCEPT !.done = @ \cup {<<gen, m>>}]
  /\ UNCHANGED <<homeVars, spoolVars, outbox, gen, genMax, owner, grace, waiterVars,
                 rtVars, txVars, used, fenceVars>>

FenceOffers ==
  /\ confirming = NoMsg
  /\ Confirmable = {}
  /\ Fenceable # {}
  /\ IF \E m \in Fenceable : fences[m] < MaxFence
       THEN BumpGen
       ELSE UNCHANGED <<gen, genMax, inv, journal, transcript, outcome>>
  /\ fences' = [m \in Msgs |-> IF m \in Fenceable /\ fences[m] < MaxFence
                                 THEN fences[m] + 1
                                 ELSE fences[m]]
  /\ unconfirmed' = unconfirmed \cup {m \in Fenceable : fences[m] >= MaxFence}
  /\ UNCHANGED <<homeVars, spoolVars, outbox, owner, grace, waiterVars,
                 phase, wake, confirming, replyPend, handedOff, used>>

PreInvocationReconcile ==
  /\ PreHookReady
  /\ Recoverable = {}
  /\ \/ \E m \in Chat : ConfirmOutboxRead(m)
     \/ \E m \in Chat : ConfirmJournalRead(m)
     \/ \E m \in Notice : ConfirmDone(m)
     \/ FenceOffers

PreInvocationOffer ==
  /\ PreHookReady
  /\ Recoverable = {}
  /\ confirming = NoMsg
  /\ Confirmable = {}
  /\ Fenceable = {}
  /\ LET n == inv + 1
         offers == {<<gen, n, m>> : m \in Inject} IN
       \/ /\ Inject = {}
          /\ wake' = FALSE
          /\ UNCHANGED <<inv, journal, transcript, outcome, phase, used>>
       \/ /\ Inject # {}
          /\ inv' = n
          /\ journal' = [journal EXCEPT !.offer = @ \cup offers]
          /\ transcript' = transcript \cup {<<gen, n>>}
          /\ outcome' = [k \in DOMAIN outcome \cup {<<gen, n>>} |->
                           IF k = <<gen, n>> THEN "running" ELSE outcome[k]]
          /\ phase' = "running"
          /\ wake' = FALSE
          /\ UNCHANGED used
       \/ /\ Inject # {}
          /\ CanCrash
          /\ inv' = n
          /\ journal' = [journal EXCEPT !.offer = @ \cup offers]
          /\ used' = [used EXCEPT !.crash = @ + 1]
          /\ UNCHANGED <<transcript, outcome, phase, wake>>
  /\ UNCHANGED <<homeVars, spoolVars, outbox, gen, genMax, owner, grace, waiterVars,
                 confirming, replyPend, handedOff, fenceVars>>

InvocationComplete ==
  /\ phase = "running"
  /\ outcome' = [outcome EXCEPT ![<<gen, inv>>] = "ok"]
  /\ handedOff' = handedOff \cup {f[3] : f \in {x \in journal.offer : x[1] = gen /\ x[2] = inv}}
  /\ phase' = "post"
  /\ UNCHANGED <<homeVars, spoolVars, outbox, journal, gen, genMax, owner, grace,
                 waiterVars, inv, wake, confirming, replyPend, transcript, used, fenceVars>>

InvocationFail(r) ==
  /\ phase = "running"
  /\ CanFail
  /\ outcome' = [outcome EXCEPT ![<<gen, inv>>] = r]
  /\ phase' = "failed"
  /\ used' = [used EXCEPT !.fail = @ + 1]
  /\ UNCHANGED <<homeVars, spoolVars, outbox, journal, gen, genMax, owner, grace,
                 waiterVars, inv, wake, confirming, replyPend, transcript, handedOff,
                 fenceVars>>

PostInvocationOutboxRead(m) ==
  /\ phase = "post"
  /\ ConfirmOutboxRead(m)

PostInvocationJournalRead(m) ==
  /\ phase = "post"
  /\ ConfirmJournalRead(m)

NoticeDone(m) ==
  /\ phase = "post"
  /\ ConfirmDone(m)

StopHook ==
  /\ \/ /\ phase = "post"
        /\ confirming = NoMsg
        /\ Confirmable = {}
        /\ UNCHANGED journal
     \/ /\ phase = "failed"
        /\ journal' = [journal EXCEPT !.failed = @ \cup {<<gen, inv, outcome[<<gen, inv>>]>>}]
  /\ phase' = "idle"
  /\ UNCHANGED <<homeVars, spoolVars, outbox, gen, genMax, owner, grace, waiterVars,
                 inv, wake, confirming, replyPend, txVars, used, fenceVars>>

ReplyOutboxCommit ==
  /\ phase = "idle"
  /\ replyPend = {}
  /\ confirming = NoMsg
  /\ \E a \in (SUBSET Replyable) \ {{}} :
       /\ outbox' = [outbox EXCEPT !.reply = @ \cup {a}]
       /\ replyPend' = a
  /\ UNCHANGED <<homeVars, spoolVars, journal, gen, genMax, owner, grace, waiterVars,
                 phase, inv, wake, confirming, txVars, used, fenceVars>>

ReplyJournalAnswer ==
  /\ replyPend # {}
  /\ journal' = [journal EXCEPT !.answer = @ \cup AnswerFacts(replyPend)]
  /\ replyPend' = {}
  /\ UNCHANGED <<homeVars, spoolVars, outbox, gen, genMax, owner, grace, waiterVars,
                 phase, inv, wake, confirming, txVars, used, fenceVars>>

RuntimeCrash ==
  /\ phase # "down"
  /\ CanCrash
  /\ phase' = "down"
  /\ wake' = FALSE
  /\ confirming' = NoMsg
  /\ replyPend' = {}
  /\ used' = [used EXCEPT !.crash = @ + 1]
  /\ UNCHANGED <<homeVars, spoolVars, outbox, journal, gen, genMax, owner, grace,
                 waiterVars, inv, txVars, fenceVars>>

HookCrash ==
  /\ phase \in {"idle", "post", "failed"}
  /\ phase # "idle" \/ confirming # NoMsg \/ replyPend # {}
  /\ CanCrash
  /\ phase' = "idle"
  /\ wake' = (wake \/ phase # "idle")
  /\ confirming' = NoMsg
  /\ replyPend' = {}
  /\ used' = [used EXCEPT !.crash = @ + 1]
  /\ UNCHANGED <<homeVars, spoolVars, outbox, journal, gen, genMax, owner, grace,
                 waiterVars, inv, txVars, fenceVars>>

GraceRestart ==
  /\ phase = "idle"
  /\ confirming = NoMsg
  /\ replyPend = {}
  /\ CanRestart
  /\ grace' = TRUE
  /\ BumpGen
  /\ phase' = "down"
  /\ wake' = FALSE
  /\ waiterGen' = [w \in Waiters |-> NotArmed]
  /\ lock' = [lock EXCEPT !.holder = NoWaiter]
  /\ used' = [used EXCEPT !.restart = @ + 1]
  /\ UNCHANGED <<homeVars, spoolVars, outbox, owner, confirming, replyPend,
                 handedOff, fenceVars>>

SpoolGC ==
  /\ \E m \in spool : Completed(m)
  /\ spool' = {m \in spool : ~Completed(m)}
  /\ UNCHANGED <<homeVars, published, outbox, journal, gen, genMax, owner, grace,
                 waiterVars, rtVars, txVars, used, fenceVars>>

Quiescent ==
  /\ \A m \in Chat : receipt[m] # "None"
  /\ Msgs \subseteq published
  /\ \A m \in spool : ~Completed(m)
  /\ Backlog = {}
  /\ outbox = EmptyOutbox
  /\ phase = "idle"
  /\ ~wake
  /\ confirming = NoMsg
  /\ replyPend = {}

Done ==
  /\ Quiescent
  /\ UNCHANGED vars

Next ==
  \/ \E i \in 1..NumChat : HomeSend(i)
  \/ \E m \in Notice : NoticeEnqueue(m)
  \/ SessionStart
  \/ \E w \in Waiters : WaiterArm(w)
  \/ \E w \in Waiters, m \in Chat : WaiterFetchPublish(w, m)
  \/ \E w \in Waiters : WaiterWakeExit(w)
  \/ \E w \in Waiters : WaiterStaleExit(w)
  \/ \E w \in Waiters : WaiterKill(w)
  \/ OutboxFlush
  \/ RecoverAnswers
  \/ PreInvocationReconcile
  \/ PreInvocationOffer
  \/ InvocationComplete
  \/ \E r \in Reasons : InvocationFail(r)
  \/ \E m \in Chat : PostInvocationOutboxRead(m)
  \/ \E m \in Chat : PostInvocationJournalRead(m)
  \/ \E m \in Notice : NoticeDone(m)
  \/ StopHook
  \/ ReplyOutboxCommit
  \/ ReplyJournalAnswer
  \/ RuntimeCrash
  \/ HookCrash
  \/ GraceRestart
  \/ SpoolGC
  \/ Done

Fairness ==
  /\ WF_vars(SessionStart)
  /\ WF_vars(\E w \in Waiters : WaiterArm(w))
  /\ WF_vars(\E w \in Waiters, m \in Chat : WaiterFetchPublish(w, m))
  /\ WF_vars(\E w \in Waiters : WaiterWakeExit(w))
  /\ WF_vars(\E w \in Waiters : WaiterStaleExit(w))
  /\ WF_vars(OutboxFlush)
  /\ WF_vars(RecoverAnswers)
  /\ WF_vars(PreInvocationReconcile)
  /\ WF_vars(PreInvocationOffer)
  /\ WF_vars(InvocationComplete)
  /\ WF_vars(\E m \in Chat : PostInvocationOutboxRead(m))
  /\ WF_vars(\E m \in Chat : PostInvocationJournalRead(m))
  /\ WF_vars(\E m \in Notice : NoticeDone(m))
  /\ WF_vars(StopHook)
  /\ WF_vars(ReplyJournalAnswer)

Spec == Init /\ [][Next]_vars /\ Fairness

TypeOK ==
  /\ receipt \in [Chat -> ReceiptStates]
  /\ receiptMax \in [Chat -> ReceiptStates]
  /\ owed \subseteq Chat
  /\ homeReplies \subseteq SUBSET Chat
  /\ spool \subseteq Msgs
  /\ published \subseteq Msgs
  /\ outbox.delivered \subseteq Chat
  /\ outbox.read \subseteq Chat
  /\ outbox.reply \subseteq SUBSET Chat
  /\ \A f \in journal.offer : f[1] \in Nat /\ f[2] \in Nat /\ f[3] \in Msgs
  /\ \A f \in journal.failed : f[1] \in Nat /\ f[2] \in Nat /\ f[3] \in Reasons
  /\ \A f \in journal.read : f[1] \in Nat /\ f[2] \in Chat
  /\ \A f \in journal.done : f[1] \in Nat /\ f[2] \in Notice
  /\ \A f \in journal.answer : f[1] \in Nat /\ f[2] \in Chat
  /\ gen \in Nat
  /\ genMax \in Nat
  /\ owner \in Nat
  /\ grace \in BOOLEAN
  /\ \A w \in Waiters : waiterGen[w] \in Nat \cup {NotArmed}
  /\ lock.holder \in Waiters \cup {NoWaiter}
  /\ lock.gen \in Nat
  /\ phase \in Phases
  /\ inv \in Nat
  /\ wake \in BOOLEAN
  /\ confirming \in Chat \cup {NoMsg}
  /\ replyPend \subseteq Chat
  /\ \A k \in transcript : k[1] \in Nat /\ k[2] \in Nat
  /\ \A k \in DOMAIN outcome : outcome[k] \in {"running", "ok"} \cup Reasons
  /\ handedOff \subseteq Msgs
  /\ used.crash \in 0..MaxCrash
  /\ used.kill \in 0..MaxKill
  /\ used.fail \in 0..MaxFail
  /\ used.restart \in 0..MaxRestart
  /\ FaultsUsed \in 0..MaxFaults
  /\ \A m \in Msgs : fences[m] \in 0..MaxFence
  /\ unconfirmed \subseteq Msgs

SingleWaiterPerGen ==
  /\ \A w1, w2 \in Waiters :
       (Armed(w1) /\ Armed(w2) /\ waiterGen[w1] = waiterGen[w2]) => w1 = w2
  /\ \A w \in Waiters : Armed(w) => (lock.holder = w /\ lock.gen = waiterGen[w])

NoLostMessage ==
  /\ \A m \in published : m \in spool \/ Completed(m)
  /\ \A m \in Chat : (Rank(receipt[m]) >= 2 \/ m \in outbox.delivered) => m \in published

NoDuplicateConfirmedInGen ==
  /\ \A f1, f2 \in journal.offer : (f1[1] = f2[1] /\ f1[3] = f2[3]) => f1[2] = f2[2]
  /\ \A c \in journal.read \cup {d \in journal.done : d[1] = gen} :
       Cardinality({f \in journal.offer :
                      f[1] = c[1] /\ f[3] = c[2] /\ <<f[1], f[2]>> \in transcript}) = 1

ConfirmedHandoff(g, m) ==
  \E f \in journal.offer :
    /\ f[1] = g
    /\ f[3] = m
    /\ HandoffOk(f[1], f[2])

NoFalseReadOnFailedInv ==
  /\ \A c \in journal.read : ConfirmedHandoff(c[1], c[2])
  /\ \A c \in journal.done : c[2] \in handedOff /\ (c[1] = gen => ConfirmedHandoff(c[1], c[2]))
  /\ \A f \in journal.failed : ~OutcomeIs(f[1], f[2], "ok")
  /\ confirming # NoMsg => ConfirmedHandoff(gen, confirming)
  /\ outbox.read \subseteq handedOff
  /\ \A m \in Chat :
       receipt[m] = "Read" => (m \in handedOff \/ \E a \in homeReplies : m \in a)

MonotonicReceipts ==
  \A m \in Chat : Rank(receipt[m]) >= Rank(receiptMax[m])

OwedClearedOnlyWithDurableReply ==
  /\ \A m \in Chat :
       (receipt[m] # "None" /\ m \notin owed) => \E a \in homeReplies : m \in a
  /\ \A f \in journal.answer :
       \E a \in outbox.reply \cup homeReplies : f[2] \in a

MonotonicGen ==
  /\ gen >= genMax
  /\ owner <= gen
  /\ lock.gen <= gen
  /\ \A w \in Waiters : waiterGen[w] <= gen
  /\ \A f \in journal.offer : f[1] = gen
  /\ \A f \in journal.failed : f[1] = gen
  /\ \A f \in journal.read : f[1] = gen
  /\ \A f \in journal.done : f[1] <= gen
  /\ \A f \in journal.answer : f[1] <= gen
  /\ \A k \in transcript : k[1] = gen

GraceHeldUntilLock ==
  grace => \A w \in Waiters : ~Armed(w)

HandoffResolved(m) ==
  \/ Completed(m)
  \/ <<gen, m>> \in journal.read

EventuallyDelivered ==
  \A m \in Chat : []<>(receipt[m] # "Sent")

EventuallyResolvedOrFenced ==
  \A m \in Msgs : []<>(m \notin published \/ HandoffResolved(m) \/ m \in unconfirmed)

=============================================================================
