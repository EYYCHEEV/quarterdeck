------------------------ MODULE CrossMachineLedgerBroken -----------------------
EXTENDS CrossMachineLedger

BrokenSpec == Init /\ [][Next(FALSE)]_vars /\ Fairness
=============================================================================
