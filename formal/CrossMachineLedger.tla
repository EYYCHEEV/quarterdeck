--------------------------- MODULE CrossMachineLedger --------------------------
EXTENDS Naturals

VARIABLES ledger_bindings, projection, answer_receipts, links, pendingFences,
          resend, handoff, fencedMachines, restartExpired,
          incidents, bindingHistory, receiptHistory

vars == <<ledger_bindings, projection, answer_receipts, links, pendingFences,
          resend, handoff, fencedMachines, restartExpired,
          incidents, bindingHistory, receiptHistory>>

Ledgers == {"A", "B"}
Machines == {"m1", "m2"}
None == "none"
Digest(lifecycle, content) == <<lifecycle, content>>
Stamp(epoch, seq, digest) == [epoch |-> epoch, seq |-> seq, digest |-> digest]
EmptyProjection == Stamp(0, 0, Digest(None, 0))
InitialStamp == Stamp(1, 1, Digest("running", 0))
Binding(owner, s, nonce) ==
    [machine_uid |-> owner, highest_seen_epoch |-> s.epoch, highest_seen_seq |-> s.seq,
     highest_seen_digest |-> s.digest, session_nonce |-> nonce,
     claimed |-> FALSE, mismatch |-> FALSE]
Packet(owner, stamp, nonce, validFormat) ==
    [machine_uid |-> owner, stamp |-> stamp, session_nonce |-> nonce,
     validFormat |-> validFormat]
EmptyHandoff == [phase |-> "idle", from |-> None, to |-> None,
                 oldEpoch |-> 0, nextEpoch |-> 0]
Link(mode, nonce) == [mode |-> mode, session_nonce |-> nonce]

High(b) == Stamp(b.highest_seen_epoch, b.highest_seen_seq, b.highest_seen_digest)
Older(x, y) == x.epoch < y.epoch \/ (x.epoch = y.epoch /\ x.seq < y.seq)
SamePosition(x, y) == x.epoch = y.epoch /\ x.seq = y.seq
Owner(l) == ledger_bindings[l].machine_uid
Life(l) == ledger_bindings[l].highest_seen_digest[1]
CaughtUp(l) == projection[l] = High(ledger_bindings[l])
Reachable(m) == links[m].mode \in {"syncing", "connected"}
ProducerReady(l) ==
    \/ l # "A"
    \/ /\ handoff.phase # "drained"
       /\ (handoff.phase # "complete" \/ High(ledger_bindings[l]).epoch = handoff.nextEpoch)

LedgerState(l) ==
    LET b == ledger_bindings[l]
        life == Life(l)
        machineState == links[b.machine_uid].mode
    IN IF b.claimed THEN "claimed_twice"
       ELSE IF b.mismatch THEN "mismatch"
       ELSE IF life \in {"down", "paused", "moved"} \/
               (life = "restarting" /\ l \in restartExpired) THEN "down"
       ELSE IF life = "restarting" THEN "restarting"
       ELSE IF machineState # "connected" THEN machineState
       ELSE IF ~CaughtUp(l) \/ l \in pendingFences THEN "syncing"
       ELSE "current"

Writable(l) == LedgerState(l) = "current"
Healthy(l) ==
    /\ ~ledger_bindings[l].claimed /\ ~ledger_bindings[l].mismatch
    /\ Life(l) = "running" /\ links[Owner(l)].mode = "connected"
    /\ ProducerReady(l)

DurableView(bs) == [l \in Ledgers |-> [owner |-> bs[l].machine_uid, high |-> High(bs[l])]]

Init ==
    /\ ledger_bindings = [l \in Ledgers |-> Binding("m1", InitialStamp, 1)]
    /\ projection = [l \in Ledgers |-> InitialStamp]
    /\ answer_receipts = [l \in Ledgers |-> {"first-applied"}]
    /\ links = [m \in Machines |-> Link("connected", 1)]
    /\ pendingFences = {}
    /\ resend = {}
    /\ handoff = EmptyHandoff
    /\ fencedMachines = {}
    /\ restartExpired = {}
    /\ incidents = [l \in Ledgers |-> {}]
    /\ bindingHistory = DurableView(ledger_bindings)
    /\ receiptHistory = answer_receipts

Retired(l, p) ==
    \/ (l = "A" /\ p.machine_uid \in fencedMachines)
    \/ (l = "A" /\ handoff.phase = "complete" /\ p.machine_uid = handoff.from
        /\ p.machine_uid # Owner(l) /\ p.stamp.epoch = handoff.oldEpoch)

AdvanceBinding(b, p) ==
    [b EXCEPT !.highest_seen_epoch = p.stamp.epoch, !.highest_seen_seq = p.stamp.seq,
              !.highest_seen_digest = p.stamp.digest, !.session_nonce = p.session_nonce]

Receive(l, p, installNow, nextHandoff, consumeOffer, checkOwnerFirst) ==
    /\ ~Retired(l, p)
    /\ LET b == ledger_bindings[l]
           high == High(b)
           foreign == p.machine_uid # b.machine_uid
           older == Older(p.stamp, high)
           equal == SamePosition(p.stamp, high)
           rewind == ~foreign /\ p.validFormat /\ older /\ p.session_nonce # b.session_nonce
           divergent == ~foreign /\ p.validFormat /\ equal /\ p.stamp.digest # high.digest
           formatFault == ~foreign /\ ~p.validFormat
           higher == ~foreign /\ p.validFormat /\ ~older /\ ~equal
           matching == ~foreign /\ p.validFormat /\ p.stamp = high
           nextBinding ==
               IF foreign THEN
                   IF checkOwnerFirst \/ ~older THEN [b EXCEPT !.claimed = TRUE] ELSE b
               ELSE IF rewind \/ divergent \/ formatFault THEN [b EXCEPT !.mismatch = TRUE]
               ELSE IF higher THEN AdvanceBinding(b, p)
               ELSE IF matching THEN [b EXCEPT !.session_nonce = p.session_nonce]
               ELSE b
           badReject == ~nextBinding.mismatch \/ High(nextBinding) # high
           observed == IF foreign THEN {"claim"}
                       ELSE IF rewind /\ badReject THEN {"missed_rewind"}
                       ELSE IF divergent /\ badReject THEN {"missed_divergence"} ELSE {}
       IN /\ ledger_bindings' = [ledger_bindings EXCEPT ![l] = nextBinding]
          /\ bindingHistory' = IF higher THEN
                [bindingHistory EXCEPT ![l].high = p.stamp] ELSE bindingHistory
          /\ projection' = IF matching \/ (higher /\ installNow) THEN
                [projection EXCEPT ![l] = p.stamp] ELSE projection
          /\ restartExpired' = IF higher THEN restartExpired \ {l} ELSE restartExpired
          /\ resend' = IF higher \/ consumeOffer THEN resend \ {l} ELSE resend
          /\ incidents' = [incidents EXCEPT ![l] = @ \cup observed]
    /\ handoff' = nextHandoff
    /\ UNCHANGED <<answer_receipts, links, pendingFences, fencedMachines, receiptHistory>>

OfferMatching(l) ==
    /\ Reachable(Owner(l))
    /\ ProducerReady(l)
    /\ ~CaughtUp(l) /\ l \notin resend
    /\ resend' = resend \cup {l}
    /\ UNCHANGED <<ledger_bindings, projection, answer_receipts, links, pendingFences,
                  handoff, fencedMachines, restartExpired, incidents, bindingHistory, receiptHistory>>

InstallMatching(l) ==
    /\ l \in resend /\ Reachable(Owner(l))
    /\ ProducerReady(l)
    /\ LET m == Owner(l)
       IN Receive(l, Packet(m, High(ledger_bindings[l]), links[m].session_nonce, TRUE),
                  TRUE, handoff, TRUE, TRUE)

AdvanceA ==
    LET b == ledger_bindings["A"]
        m == b.machine_uid
    IN /\ Reachable(m) /\ b.highest_seen_seq = 1 /\ Life("A") = "running"
       /\ handoff.phase = "idle"
       /\ ~b.claimed /\ ~b.mismatch
       /\ \E life \in {"running", "paused", "down", "restarting"}, installNow \in BOOLEAN :
            Receive("A", Packet(m, Stamp(b.highest_seen_epoch, 2, Digest(life, 0)),
                                links[m].session_nonce, TRUE), installNow, handoff, FALSE, TRUE)

ProbeSnapshots(checkOwnerFirst) ==
    LET b == ledger_bindings["A"]
        m == b.machine_uid
        n == links[m].session_nonce
        high == High(b)
        low == Stamp(high.epoch, high.seq - 1, Digest("running", 1))
        oldEpoch == Stamp(high.epoch - 1, high.seq + 1, Digest("running", 1))
        divergent == Stamp(high.epoch, high.seq, Digest(Life("A"), 1))
        higher == Stamp(high.epoch + 1, 0, Digest("running", 1))
    IN \/ /\ Reachable(m) /\ handoff.phase \in {"idle", "complete"}
          /\ \E p \in {Packet(m, low, n, TRUE), Packet(m, oldEpoch, n, TRUE),
                         Packet(m, divergent, n, TRUE), Packet(m, high, n, FALSE)} :
                 Receive("A", p, FALSE, handoff, FALSE, checkOwnerFirst)
       \/ \E other \in Machines \ {m}, s \in {low, high, higher} :
            Receive("A", Packet(other, s, links[other].session_nonce, TRUE),
                    FALSE, handoff, FALSE, checkOwnerFirst)

UpdateLink(machine, mode, nonce) ==
    /\ links' = [links EXCEPT ![machine] = Link(mode, nonce)]
    /\ resend' = IF nonce # links[machine].session_nonce THEN
                      {l \in resend : Owner(l) # machine} ELSE resend
    /\ UNCHANGED <<ledger_bindings, projection, answer_receipts, pendingFences,
                  handoff, fencedMachines, restartExpired, incidents, bindingHistory, receiptHistory>>

ChangeLink ==
    LET m == links["m1"]
    IN \/ /\ m.mode = "connected" /\ UpdateLink("m1", "stale", m.session_nonce)
       \/ /\ m.mode \in {"connected", "stale", "syncing"}
          /\ UpdateLink("m1", "offline", m.session_nonce)
       \/ /\ m.mode \in {"connected", "stale", "offline"} /\ m.session_nonce = 1
          /\ UpdateLink("m1", "syncing", 2)
       \/ \E uid \in Machines :
            links[uid].mode = "syncing" /\ UpdateLink(uid, "connected", links[uid].session_nonce)

ExpireRestart ==
    /\ Life("A") = "restarting" /\ "A" \notin restartExpired
    /\ restartExpired' = restartExpired \cup {"A"}
    /\ UNCHANGED <<ledger_bindings, projection, answer_receipts, links, pendingFences,
                  resend, handoff, fencedMachines, incidents, bindingHistory, receiptHistory>>

RebuildProjection ==
    /\ projection' = [l \in Ledgers |-> EmptyProjection]
    /\ UNCHANGED <<ledger_bindings, answer_receipts, links, pendingFences, resend,
                  handoff, fencedMachines, restartExpired, incidents, bindingHistory, receiptHistory>>

RecordAnswer ==
    /\ "later-voided" \notin answer_receipts["A"]
    /\ answer_receipts' = [answer_receipts EXCEPT !["A"] = @ \cup {"later-voided"}]
    /\ receiptHistory' = [receiptHistory EXCEPT !["A"] = @ \cup {"later-voided"}]
    /\ UNCHANGED <<ledger_bindings, projection, links, pendingFences, resend, handoff,
                  fencedMachines, restartExpired, incidents, bindingHistory>>

ChangeFencePending ==
    /\ IF "A" \in pendingFences THEN
           /\ Reachable(Owner("A")) /\ CaughtUp("A") /\ Life("A") = "running"
           /\ pendingFences' = pendingFences \ {"A"}
       ELSE /\ Writable("A")
            /\ pendingFences' = pendingFences \cup {"A"}
    /\ UNCHANGED <<ledger_bindings, projection, answer_receipts, links, resend, handoff,
                  fencedMachines, restartExpired, incidents, bindingHistory, receiptHistory>>

DrainAndFence(to) ==
    LET b == ledger_bindings["A"]
    IN /\ handoff.phase = "idle" /\ Writable("A") /\ to \notin fencedMachines
       /\ handoff' = [phase |-> "drained", from |-> b.machine_uid, to |-> to,
                       oldEpoch |-> b.highest_seen_epoch, nextEpoch |-> b.highest_seen_epoch + 1]
       /\ UNCHANGED <<ledger_bindings, projection, answer_receipts, links, pendingFences,
                     resend, fencedMachines, restartExpired, incidents, bindingHistory, receiptHistory>>

PublishFinal ==
    /\ handoff.phase = "drained" /\ Reachable(handoff.from)
    /\ LET old == High(ledger_bindings["A"])
           final == Stamp(old.epoch, old.seq + 1, Digest("moved", 0))
       IN Receive("A", Packet(handoff.from, final, links[handoff.from].session_nonce, TRUE),
                  TRUE, [handoff EXCEPT !.phase = "published"], FALSE, TRUE)

CompleteHandoff ==
    /\ handoff.phase = "published" /\ handoff.to \notin fencedMachines
    /\ LET b == ledger_bindings["A"]
       IN ledger_bindings' = [ledger_bindings EXCEPT !["A"] =
               [b EXCEPT !.machine_uid = handoff.to, !.session_nonce = 0,
                         !.claimed = FALSE, !.mismatch = FALSE]]
    /\ bindingHistory' = [bindingHistory EXCEPT !["A"].owner = handoff.to]
    /\ incidents' = [incidents EXCEPT !["A"] = @ \ {"claim"}]
    /\ resend' = {l \in resend : l # "A" /\ Owner(l) # handoff.to}
    /\ handoff' = [handoff EXCEPT !.phase = "complete"]
    /\ links' = [links EXCEPT ![handoff.to] = Link("syncing", @.session_nonce + 1)]
    /\ UNCHANGED <<projection, answer_receipts, pendingFences,
                  fencedMachines, restartExpired, receiptHistory>>

PublishSuccessor ==
    /\ handoff.phase = "complete" /\ Reachable(handoff.to)
    /\ ledger_bindings["A"].highest_seen_epoch < handoff.nextEpoch
    /\ Receive("A", Packet(handoff.to, Stamp(handoff.nextEpoch, 1, Digest("running", 0)),
                           links[handoff.to].session_nonce, TRUE), TRUE, handoff, FALSE, TRUE)

CaptainFence ==
    /\ ledger_bindings["A"].claimed
    /\ fencedMachines' = fencedMachines \cup (Machines \ {Owner("A")})
    /\ ledger_bindings' = [ledger_bindings EXCEPT !["A"].claimed = FALSE]
    /\ incidents' = [incidents EXCEPT !["A"] = @ \ {"claim"}]
    /\ UNCHANGED <<projection, answer_receipts, links, pendingFences, resend, handoff,
                  restartExpired, bindingHistory, receiptHistory>>

Next(checkOwnerFirst) ==
    \/ \E l \in Ledgers : OfferMatching(l) \/ InstallMatching(l)
    \/ AdvanceA \/ ProbeSnapshots(checkOwnerFirst) \/ ChangeLink \/ ExpireRestart
    \/ RebuildProjection \/ RecordAnswer \/ ChangeFencePending
    \/ (\E to \in Machines : DrainAndFence(to)) \/ PublishFinal \/ CompleteHandoff
    \/ PublishSuccessor \/ CaptainFence

Fairness == \A l \in Ledgers : WF_vars(OfferMatching(l)) /\ WF_vars(InstallMatching(l))

Spec == Init /\ [][Next(TRUE)]_vars /\ Fairness

ExclusiveOwnerOrClaimedTwice ==
    \A l \in Ledgers : "claim" \in incidents[l] => LedgerState(l) = "claimed_twice" /\ ~Writable(l)

MismatchDisables(l) ==
    ledger_bindings[l].mismatch =>
        ~Writable(l) /\ LedgerState(l) \in {"mismatch", "claimed_twice"}

NoSilentRewindAccepted ==
    \A l \in Ledgers : "missed_rewind" \notin incidents[l] /\ MismatchDisables(l)

NoDivergentDigestAccepted ==
    \A l \in Ledgers : "missed_divergence" \notin incidents[l] /\ MismatchDisables(l)

ProjectionRebuildPreservesTerminalReceipts ==
    /\ answer_receipts = receiptHistory
    /\ DurableView(ledger_bindings) = bindingHistory
    /\ \A l \in Ledgers : projection[l] = EmptyProjection \/ CaughtUp(l) \/
                          Older(projection[l], High(ledger_bindings[l]))

SiblingLedgerIndependence ==
    (Healthy("B") /\ CaughtUp("B") /\ "B" \notin pendingFences) => Writable("B")

HealthyProjectionEventuallyCatchesUp ==
    \A l \in Ledgers : (<>[]Healthy(l)) => (~CaughtUp(l) ~> CaughtUp(l))
=============================================================================
