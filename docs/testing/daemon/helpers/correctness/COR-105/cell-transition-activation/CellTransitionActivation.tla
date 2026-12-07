------------------------------ MODULE CellTransitionActivation ------------------------------
EXTENDS FiniteSets

CONSTANTS Voters, Members, Bootstrap, Mutant
VARIABLES mode, cohort, capable, active, joined, ready, required

vars == <<mode, cohort, capable, active, joined, ready, required>>

Init ==
    /\ mode \in {"fresh", "warm"}
    /\ cohort = IF mode = "fresh" THEN {Bootstrap} ELSE Voters
    /\ capable = {Bootstrap}
    /\ active = FALSE
    /\ joined = IF mode = "fresh" THEN {} ELSE {Bootstrap}
    /\ ready = {} /\ required = {}

Upgrade(voter) ==
    /\ voter \notin capable
    /\ capable' = capable \cup {voter}
    /\ UNCHANGED <<mode, cohort, active, joined, ready, required>>

Admit(voter) ==
    /\ voter \notin cohort
    /\ ~active \/ voter \in capable \/ Mutant = "admit_legacy"
    /\ cohort' = cohort \cup {voter}
    /\ UNCHANGED <<mode, capable, active, joined, ready, required>>

Activate ==
    /\ ~active /\ cohort \subseteq capable
    /\ active' = TRUE
    /\ ready' = IF Mutant = "backfill_history" THEN ready \cup joined ELSE ready
    /\ UNCHANGED <<mode, cohort, capable, joined, required>>

Join(machine) ==
    /\ machine \notin joined
    /\ active \/ mode = "warm" \/ Mutant = "register_before_activation"
    /\ joined' = joined \cup {machine}
    /\ ready' = IF active THEN ready \cup {machine} ELSE ready
    /\ required' = IF active \/ mode = "fresh" THEN required \cup {machine} ELSE required
    /\ UNCHANGED <<mode, cohort, capable, active>>

Next ==
    \/ \E voter \in Voters : Upgrade(voter) \/ Admit(voter)
    \/ Activate
    \/ \E machine \in Members : Join(machine)

TypeOK ==
    /\ mode \in {"fresh", "warm"} /\ active \in BOOLEAN
    /\ cohort \subseteq Voters /\ capable \subseteq Voters
    /\ ready \subseteq joined /\ required \subseteq joined /\ joined \subseteq Members

COR105_JoinedReadyPair == ready = required
COR105_ActiveAppliersCapable == ~active \/ cohort \subseteq capable
WarmUpgradeDoesNotBackfill == mode # "warm" \/ Bootstrap \notin ready
WarmUpgradeThenJoin == mode = "warm" /\ active /\ \E machine \in Members \ {Bootstrap} : machine \in ready
NotWarmUpgradeThenJoin == ~WarmUpgradeThenJoin
Spec == Init /\ [][Next]_vars
================================================================================================
