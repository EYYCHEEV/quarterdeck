------------------------- MODULE HoldTokensAndOffline -------------------------
EXTENDS Integers

VARIABLES card, now, ledgerState, pending, request_receipts, reply,
          answer_receipts, voidedFences, applyCount, auditFailures

vars == <<card, now, ledgerState, pending, request_receipts, reply,
          answer_receipts, voidedFences, applyCount, auditFailures>>

None == "none"
Remote == "remote"
Local == "local"
Keys == {Remote, Local}
Callers == {"worker", "commander", "web", "uplink", "human_tty", "unknown"}
PrimarySignature == "verified_card_resolve"
FenceSignature == "verified_void_only"
Terminal == {"applied", "superseded", "already_resolved", "expired", "voided"}

Result(code) == [code |-> code, rev |-> 0, by |-> None, option |-> None, at |-> 0]
EmptyResult == Result(None)
EmptyHash == <<None, None, 0, None, None, None>>
EmptyReceipt == [payload_sha256 |-> EmptyHash, outcome |-> EmptyResult]
Offer(r) == IF r = 1 THEN "offer-1" ELSE "offer-2"
Token(r) == IF r = 1 THEN "token-1" ELSE "token-2"
NewCard(r) == [rev |-> r, offer_hash |-> Offer(r), hold_token |-> Token(r),
               outcome |-> EmptyResult]

Command(actor, r, exp) ==
    [actor |-> actor, captainConfirmed |-> TRUE, command_sig |-> None,
     machine_uid |-> "host", ledger_id |-> "fleet", epoch |-> 1,
     ask_id |-> "ask", raw_card_id |-> "card", rev |-> r, offer_hash |-> Offer(r),
     local_hold_token |-> Token(r), option_key |-> "approve", note_sha256 |-> "note",
     expires_at_unix |-> exp]

PayloadHash(c) == <<c.ask_id, c.raw_card_id, c.rev, c.offer_hash,
                    c.option_key, c.note_sha256>>
EmptyPending == [command |-> Command("uplink", 1, 0), fence_sig |-> None,
                  mintedFrom |-> None]
Unknown == pending # EmptyPending /\ answer_receipts = EmptyResult
Online == ledgerState # "offline"

Init ==
    /\ card = NewCard(1)
    /\ now = 0
    /\ ledgerState = "current"
    /\ pending = EmptyPending
    /\ request_receipts = [k \in Keys |-> EmptyReceipt]
    /\ reply = EmptyResult
    /\ answer_receipts = EmptyResult
    /\ voidedFences = {}
    /\ applyCount = [k \in Keys |-> 0]
    /\ auditFailures = {}

MintRemote(captainSession) ==
    /\ captainSession
    /\ ledgerState = "current"
    /\ card.outcome = EmptyResult
    /\ pending = EmptyPending
    /\ now < 2
    /\ pending' = [command |-> [Command("uplink", card.rev, now + 1) EXCEPT
                                   !.command_sig = PrimarySignature,
                                   !.local_hold_token = None],
                    fence_sig |-> FenceSignature, mintedFrom |-> ledgerState]
    /\ UNCHANGED <<card, now, ledgerState, request_receipts, reply,
                  answer_receipts, voidedFences, applyCount, auditFailures>>

Outage ==
    /\ Online
    /\ ledgerState' = "offline"
    /\ reply' = EmptyResult
    /\ UNCHANGED <<card, now, pending, request_receipts, answer_receipts,
                  voidedFences, applyCount, auditFailures>>

Reconnect ==
    /\ ledgerState = "offline"
    /\ ledgerState' = "syncing"
    /\ UNCHANGED <<card, now, pending, request_receipts, reply, answer_receipts,
                  voidedFences, applyCount, auditFailures>>

FinishSync ==
    /\ ledgerState = "syncing"
    /\ ~Unknown
    /\ ledgerState' = "current"
    /\ UNCHANGED <<card, now, pending, request_receipts, reply, answer_receipts,
                  voidedFences, applyCount, auditFailures>>

Tick ==
    /\ now < 2
    /\ now' = now + 1
    /\ UNCHANGED <<card, ledgerState, pending, request_receipts, reply,
                  answer_receipts, voidedFences, applyCount, auditFailures>>

RotateCard ==
    /\ card.rev = 1
    /\ card' = NewCard(2)
    /\ UNCHANGED <<now, ledgerState, pending, request_receipts, reply,
                  answer_receipts, voidedFences, applyCount, auditFailures>>

SocketAccepted(c) ==
    /\ c.actor \in {"web", "uplink", "human_tty"}
    /\ (c.actor # "uplink" \/ c.command_sig = PrimarySignature)
IdentityMatches(c) ==
    /\ c.machine_uid = "host" /\ c.ledger_id = "fleet" /\ c.epoch = 1
    /\ c.ask_id = "ask" /\ c.raw_card_id = "card"
OfferMatches(c) ==
    /\ c.rev = card.rev /\ c.offer_hash = card.offer_hash
    /\ c.local_hold_token = card.hold_token

PriorResult(old, c) ==
    IF old.outcome.code = "voided" \/ old.payload_sha256 = PayloadHash(c)
    THEN old.outcome ELSE Result("key_conflict")

NewResult(c, hostNow) ==
    IF ~c.captainConfirmed THEN Result("refused")
    ELSE IF hostNow < 0 \/ c.expires_at_unix <= hostNow THEN Result("expired")
    ELSE IF ~IdentityMatches(c) THEN [Result("superseded") EXCEPT !.rev = card.rev]
    ELSE IF card.outcome # EmptyResult THEN [card.outcome EXCEPT !.code = "already_resolved"]
    ELSE IF ~OfferMatches(c) THEN [Result("superseded") EXCEPT !.rev = card.rev]
    ELSE [code |-> "applied", rev |-> card.rev, by |-> c.actor,
          option |-> c.option_key, at |-> hostNow]

ObserveResolve(c, hostNow, old, served, commit, verified) ==
    (IF commit /\ ~(c.actor \in {"web", "uplink", "human_tty"}
                   /\ c.captainConfirmed
                   /\ (c.actor # "uplink" \/ c.command_sig = PrimarySignature)
                   /\ hostNow >= 0 /\ hostNow < c.expires_at_unix
                   /\ c.rev = card.rev /\ c.offer_hash = card.offer_hash
                   /\ c.local_hold_token = card.hold_token
                   /\ IdentityMatches(c) /\ card.outcome = EmptyResult)
     THEN {"unauthorized_apply"} ELSE {})
    \cup
    (IF verified /\ old # EmptyReceipt /\
        (commit \/ IF old.outcome.code = "voided" \/ old.payload_sha256 = PayloadHash(c)
                    THEN served # old.outcome ELSE served # Result("key_conflict"))
     THEN {"incorrect_replay"} ELSE {})

Resolve(k, c, hostNow, sendReply) ==
    LET verified == SocketAccepted(c)
        old == request_receipts[k]
        served == IF ~verified THEN Result("refused")
                  ELSE IF old # EmptyReceipt THEN PriorResult(old, c)
                  ELSE NewResult(c, hostNow)
        commit == verified /\ old = EmptyReceipt /\ served.code = "applied"
    IN /\ card' = IF commit THEN [card EXCEPT !.outcome = served] ELSE card
       /\ applyCount' = IF commit THEN [applyCount EXCEPT ![k] = @ + 1] ELSE applyCount
       /\ request_receipts' =
            IF verified /\ old = EmptyReceipt /\ served.code \in Terminal
            THEN [request_receipts EXCEPT ![k] = [payload_sha256 |-> PayloadHash(c),
                                                  outcome |-> served]]
            ELSE request_receipts
       /\ reply' = IF sendReply THEN served ELSE reply
       /\ auditFailures' = auditFailures \cup ObserveResolve(c, hostNow, old, served, commit, verified)
       /\ UNCHANGED <<now, ledgerState, pending, answer_receipts, voidedFences>>

DeliverPrimary ==
    /\ Online
    /\ pending # EmptyPending
    /\ reply = EmptyResult
    /\ LET signed == pending.command
           token == IF signed.rev = card.rev /\ signed.offer_hash = card.offer_hash
                    THEN card.hold_token ELSE None
       IN \E hostNow \in {-1, now} :
            Resolve(Remote, [signed EXCEPT !.local_hold_token = token], hostNow, TRUE)

LocalAttempts(actor) ==
    LET c == Command(actor, card.rev, now + 1)
    IN {c, [c EXCEPT !.captainConfirmed = FALSE], [c EXCEPT !.expires_at_unix = now],
        [c EXCEPT !.rev = 3 - card.rev], [c EXCEPT !.offer_hash = Offer(3 - card.rev)],
        [c EXCEPT !.local_hold_token = Token(3 - card.rev)],
        [c EXCEPT !.machine_uid = "other"], [c EXCEPT !.ledger_id = "other"],
        [c EXCEPT !.epoch = 2], [c EXCEPT !.ask_id = "other"],
        [c EXCEPT !.raw_card_id = "other"]}

TryLocal ==
    \E actor \in Callers :
        \/ \E c \in LocalAttempts(actor) : Resolve(Local, c, now, FALSE)
        \/ /\ request_receipts[Remote] # EmptyReceipt
           /\ Resolve(Remote, [Command(actor, card.rev, now + 1) EXCEPT
                                 !.note_sha256 = "different-note"], now, FALSE)

Fence(writeTombstone) ==
    /\ Unknown
    /\ pending.fence_sig = FenceSignature
    /\ reply = EmptyResult
    /\ (ledgerState = "syncing" \/
        (ledgerState = "current" /\ now >= pending.command.expires_at_unix))
    /\ LET absent == request_receipts[Remote] = EmptyReceipt
           served == IF absent THEN Result("voided") ELSE request_receipts[Remote].outcome
       IN /\ reply' = served
          /\ request_receipts' =
                IF absent /\ writeTombstone
                THEN [request_receipts EXCEPT ![Remote] =
                        [payload_sha256 |-> EmptyHash, outcome |-> served]]
                ELSE request_receipts
          /\ voidedFences' = IF served.code = "voided" THEN voidedFences \cup {Remote}
                              ELSE voidedFences
    /\ UNCHANGED <<card, now, ledgerState, pending, answer_receipts,
                  applyCount, auditFailures>>

LoseReply ==
    /\ reply # EmptyResult
    /\ reply' = EmptyResult
    /\ UNCHANGED <<card, now, ledgerState, pending, request_receipts,
                  answer_receipts, voidedFences, applyCount, auditFailures>>

RecordAnswer ==
    /\ Online
    /\ Unknown
    /\ reply.code \in Terminal
    /\ answer_receipts' = reply
    /\ reply' = EmptyResult
    /\ UNCHANGED <<card, now, ledgerState, pending, request_receipts,
                  voidedFences, applyCount, auditFailures>>

Next(writeTombstone) ==
    \/ \E captainSession \in BOOLEAN : MintRemote(captainSession)
    \/ Outage \/ Reconnect \/ FinishSync \/ Tick \/ RotateCard
    \/ DeliverPrimary \/ TryLocal \/ Fence(writeTombstone) \/ LoseReply \/ RecordAnswer

CommonFairness == WF_vars(Tick) /\ SF_vars(RecordAnswer)

Spec ==
    /\ Init /\ [][Next(TRUE)]_vars
    /\ CommonFairness /\ WF_vars(Fence(TRUE))

NoOneWayWithoutFreshAuthorizedClick == "unauthorized_apply" \notin auditFailures
NoApplyAfterVoidFence == \A k \in voidedFences : applyCount[k] = 0
IdempotentReceiptReplay ==
    /\ "incorrect_replay" \notin auditFailures
    /\ \A k \in Keys : applyCount[k] <= 1
NoOfflineApprovalQueued == pending = EmptyPending \/ pending.mintedFrom = "current"

EveryInFlightCommandEventuallySettles ==
    (<>[]Online) => (Unknown ~> (answer_receipts.code \in Terminal))
=============================================================================
