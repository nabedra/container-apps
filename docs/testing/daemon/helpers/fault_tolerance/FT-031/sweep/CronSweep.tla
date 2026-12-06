------------------------------- MODULE CronSweep -------------------------------
EXTENDS Naturals

CONSTANT Mutant

Voters == 1..3
Crons == 1..3
VARIABLES leader, nextCron, owed
vars == <<leader, nextCron, owed>>

Init ==
    /\ leader = 1
    /\ nextCron = 1
    /\ owed = [cron \in Crons |-> 2]

\* One model tick commits one page, with one key and one due time per key.
\* The saved cursor advances even if the page had no due work. Leadership may
\* change before every page and does not reset committed cursor state.
CommitSweepPage(n) ==
    LET selected == IF Mutant = "prefix_restart_sweep" /\ leader # n THEN 1 ELSE nextCron IN
    /\ leader' = n
    /\ nextCron' = IF selected = 3 THEN 1 ELSE selected+1
    /\ owed' = [owed EXCEPT ![selected] = IF @ > 0 THEN @-1 ELSE 0]

CommitPage == \E n \in Voters : CommitSweepPage(n)
Next == CommitPage \/ UNCHANGED vars
Spec == Init /\ [][Next]_vars /\ WF_vars(CommitPage)

TypeOK ==
    /\ leader \in Voters /\ nextCron \in Crons
    /\ owed \in [Crons -> 0..2]

FT031_BackloggedCronEventuallyServed ==
    \A cron \in Crons : owed[cron] > 0 ~> owed[cron] = 0
=============================================================================
