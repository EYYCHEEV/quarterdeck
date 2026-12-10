----------------------- MODULE HoldTokensAndOfflineBroken ---------------------
EXTENDS HoldTokensAndOffline

BrokenSpec ==
    /\ Init /\ [][Next(FALSE)]_vars
    /\ CommonFairness /\ WF_vars(Fence(FALSE))
=============================================================================
