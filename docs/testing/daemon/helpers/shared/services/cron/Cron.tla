------------------------------- MODULE Cron -------------------------------
EXTENDS Integers, FiniteSets

CONSTANTS Nodes, Clients, Policy, LastTick, MaxChanges, MaxCrashes, MaxDrift,
          MaxDuplicates, MaxLoss, MaxQuorumLoss, MaxPause, Mutant

Ticks == 1..LastTick
NoNode == "none"
NoProposal == [tick |-> 0, at |-> 0, source |-> NoNode, client |-> 0]
Proposal == [tick: 0..LastTick, at: 0..(LastTick+1),
             source: Nodes \cup {NoNode}, client: Clients \cup {0}]
States == {"absent","skipped","pending","running","unknown","cancelled","ended"}

VARIABLES now, leader, stale, skew, changes, crashes, drifts, duplicates, losses,
          outage, outages, paused, pauseCount, cursor, seen, run, stop, owner, launched,
          activeProposal, staleProposal, duplicateProposal, lastDuringOutage
clock == <<now, skew, drifts>>
election == <<leader, stale, changes, crashes, outage, outages>>
records == <<paused, pauseCount, cursor, seen, run, stop, owner, launched, lastDuringOutage>>
channel == <<activeProposal, staleProposal, duplicateProposal, duplicates>>
vars == <<clock, election, records, channel, losses>>

TypeOK ==
    /\ now \in 0..(LastTick+1)
    /\ leader \in Nodes \cup {NoNode} /\ stale \in Nodes \cup {NoNode}
    /\ skew \in {-1,0,1} /\ drifts \in 0..MaxDrift
    /\ changes \in 0..MaxChanges /\ crashes \in 0..MaxCrashes
    /\ duplicates \in 0..MaxDuplicates /\ losses \in 0..MaxLoss
    /\ outage \in BOOLEAN /\ outages \in 0..MaxQuorumLoss
    /\ paused \in BOOLEAN /\ pauseCount \in 0..MaxPause
    /\ cursor \in 0..(LastTick+1) /\ lastDuringOutage \in 0..(LastTick+1)
    /\ seen \in [Ticks -> 0..(2+MaxChanges+MaxCrashes+MaxDuplicates)]
    /\ run \in [Ticks -> States] /\ stop \subseteq Ticks
    /\ owner \in [Ticks -> Nodes \cup {NoNode}] /\ launched \subseteq Ticks
    /\ activeProposal \in Proposal /\ staleProposal \in Proposal /\ duplicateProposal \in Proposal

Init ==
    /\ now = 0 /\ skew = 0 /\ drifts = 0
    /\ leader \in Nodes /\ stale = NoNode /\ changes = 0 /\ crashes = 0
    /\ outage = FALSE /\ outages = 0 /\ losses = 0
    /\ paused = FALSE /\ pauseCount = 0 /\ cursor = 0 /\ lastDuringOutage = 0
    /\ seen = [i \in Ticks |-> 0] /\ run = [i \in Ticks |-> "absent"]
    /\ owner = [i \in Ticks |-> NoNode] /\ launched = {} /\ stop = {}
    /\ activeProposal = NoProposal /\ staleProposal = NoProposal
    /\ duplicateProposal = NoProposal /\ duplicates = 0

Max(a,b) == IF a >= b THEN a ELSE b
Min(a,b) == IF a <= b THEN a ELSE b
Reading == Min(LastTick+1, Max(0, now + skew))
Latest(at) == Min(at, LastTick)
NormalDue(i, at) == i = Latest(at) /\ i > cursor
CanPropose(i, at) ==
    /\ ~paused /\ i \in Ticks
    /\ IF Mutant = "fire_on_exact_tick" THEN NormalDue(i,at) /\ i = at
       ELSE IF Mutant = "ignore_newest_recorded" THEN i = Latest(at)
       ELSE IF Mutant = "record_every_missed" THEN i <= Latest(at) /\ i > cursor
       ELSE NormalDue(i,at)

Tick ==
    /\ now < LastTick+1
    /\ now' = now+1
    /\ UNCHANGED <<skew, drifts, election, records, channel, losses>>

ClockDrift ==
    /\ drifts < MaxDrift
    /\ skew' \in {-1,1} /\ drifts' = drifts+1
    /\ UNCHANGED <<now,election,records,channel,losses>>

CronPass(c,i) ==
    /\ leader # NoNode /\ ~outage /\ activeProposal = NoProposal
    /\ CanPropose(i, Reading)
    /\ activeProposal' = [tick |-> i, at |-> Reading, source |-> leader, client |-> c]
    /\ UNCHANGED <<clock, election, records, staleProposal, duplicateProposal, duplicates, losses>>

\* The deposed worker gets a stale proposal for a tick it could have read.
\* A monotone cursor already rejected by apply is irrelevant until the next tick.
DeposedCronPass(c,i) ==
    /\ stale # NoNode /\ staleProposal = NoProposal /\ i = Latest(Reading) /\ i \in Ticks
    /\ activeProposal # NoProposal /\ activeProposal.client # c
    /\ staleProposal' = [tick |-> i, at |-> Reading, source |-> stale, client |-> c]
    /\ UNCHANGED <<clock, election, records, activeProposal, duplicateProposal, duplicates, losses>>

DuplicateProposal ==
    /\ duplicates < MaxDuplicates /\ duplicateProposal = NoProposal
    /\ duplicateProposal' \in {activeProposal,staleProposal} \ {NoProposal}
    /\ duplicates' = duplicates+1
    /\ UNCHANGED <<clock,election,records,activeProposal,staleProposal,losses>>

LeaderChange ==
    /\ changes < MaxChanges /\ leader # NoNode
    /\ changes' = changes+1 /\ leader' \in Nodes \ {leader}
    /\ stale' = leader /\ staleProposal' = activeProposal /\ activeProposal' = NoProposal
    /\ UNCHANGED <<clock, crashes, outage, outages, records, duplicateProposal, duplicates, losses>>

LeaderCrash ==
    /\ crashes < MaxCrashes /\ leader # NoNode
    /\ crashes' = crashes+1 /\ leader' = NoNode
    /\ activeProposal' \in {activeProposal, NoProposal}
    /\ UNCHANGED <<clock, stale, changes, outage, outages, records, staleProposal,
                   duplicateProposal, duplicates, losses>>

Elect ==
    /\ leader = NoNode /\ ~outage
    /\ leader' \in Nodes
    /\ UNCHANGED <<clock, stale, changes, crashes, outage, outages, records, channel, losses>>

QuorumLoss ==
    /\ outages < MaxQuorumLoss /\ ~outage
    /\ outage' = TRUE /\ outages' = outages+1 /\ leader' = NoNode
    /\ activeProposal' = NoProposal /\ staleProposal' = NoProposal /\ duplicateProposal' = NoProposal
    /\ UNCHANGED <<clock, stale, changes, crashes, records, duplicates, losses>>

QuorumRestored ==
    /\ outage
    /\ outage' = FALSE /\ lastDuringOutage' = Latest(now)
    /\ UNCHANGED <<clock, leader, stale, changes, crashes, outages, paused, pauseCount,
                   cursor, seen, run, stop, owner, launched, channel, losses>>

Outstanding(i) == run[i] \in {"pending","running","unknown"}
Reported(i) == run[i] \in {"cancelled","ended"}
Alive(i) == run[i] \in {"running","unknown"}
OlderOutstanding(i) == {j \in Ticks : j # i /\ Outstanding(j)}
CanRecord(p) ==
    /\ ~paused
    /\ IF Mutant \in {"apply_no_recheck","ignore_newest_recorded"}
       THEN p.tick \in Ticks ELSE p.tick > cursor
    /\ seen[p.tick] < 2+MaxChanges+MaxCrashes+MaxDuplicates

ApplyOccurrence(p) ==
    LET i == p.tick
        busy == IF Mutant = "unreachable_attempt_ended"
                THEN {j \in OlderOutstanding(i) : run[j] # "unknown"} ELSE OlderOutstanding(i)
        skip == Policy = "forbid" /\ busy # {}
        replace == Policy = "replace"
    IN IF CanRecord(p)
       THEN /\ seen' = [seen EXCEPT ![i] = @+1]
            /\ cursor' = Max(cursor,i)
            /\ run' = [j \in Ticks |->
                           IF j = i /\ run[j] = "absent" THEN IF skip THEN "skipped" ELSE "pending"
                           ELSE IF replace /\ j # i /\ run[j] = "pending" THEN "cancelled"
                           ELSE run[j]]
            /\ stop' = IF replace THEN stop \cup {j \in OlderOutstanding(i) : Alive(j)} ELSE stop
       ELSE UNCHANGED <<seen,cursor,run,stop>>

CommitOccurrence(slot) ==
    LET p == CASE slot = 1 -> activeProposal [] slot = 2 -> staleProposal [] OTHER -> duplicateProposal IN
    /\ leader # NoNode /\ ~outage /\ p # NoProposal
    /\ activeProposal' = IF slot = 1 THEN NoProposal ELSE activeProposal
    /\ staleProposal' = IF slot = 2 THEN NoProposal ELSE staleProposal
    /\ duplicateProposal' = IF slot = 3 THEN NoProposal ELSE duplicateProposal
    /\ ApplyOccurrence(p)
    /\ UNCHANGED <<clock, election, paused, pauseCount, owner, launched, duplicates, losses, lastDuringOutage>>

StartRun(i,m) ==
    /\ leader # NoNode /\ ~outage /\ run[i] = "pending"
    /\ Mutant # "new_leader_ignores_unstarted" \/ changes+crashes = 0
    /\ Policy # "replace" \/ Mutant = "replace_no_wait" \/ OlderOutstanding(i) = {}
    /\ run' = [run EXCEPT ![i] = "running"]
    /\ owner' = [owner EXCEPT ![i] = m]
    /\ launched' = launched \cup {i}
    /\ UNCHANGED <<clock, election, paused, pauseCount, cursor, seen, stop, channel, losses, lastDuringOutage>>

MachineLoss(i) ==
    /\ losses < MaxLoss /\ run[i] = "running"
    /\ run' = [run EXCEPT ![i] = "unknown"]
    /\ losses' = losses+1
    /\ UNCHANGED <<clock, election, paused, pauseCount, cursor, seen, stop, owner, launched, channel, lastDuringOutage>>

ReportAttemptEnd(i) ==
    /\ Alive(i)
    /\ run' = [run EXCEPT ![i] = IF i \in stop THEN "cancelled" ELSE "ended"]
    /\ UNCHANGED <<clock, election, paused, pauseCount, cursor, seen, stop, owner, launched, channel, losses, lastDuringOutage>>

SetCronPaused ==
    /\ pauseCount < MaxPause /\ ~paused
    /\ paused' = TRUE /\ pauseCount' = pauseCount+1
    /\ UNCHANGED <<clock, election, cursor, seen, run, stop, owner, launched, channel, losses, lastDuringOutage>>

SetCronResumed ==
    /\ paused
    /\ paused' = FALSE
    /\ cursor' = IF Mutant = "resume_keeps_cursor" THEN cursor ELSE Max(cursor,Latest(now))
    /\ UNCHANGED <<clock, election, pauseCount, seen, run, stop, owner, launched, channel, losses, lastDuringOutage>>

Next ==
    \/ Tick \/ ClockDrift \/ LeaderChange \/ LeaderCrash \/ Elect \/ QuorumLoss \/ QuorumRestored
    \/ SetCronPaused \/ SetCronResumed \/ DuplicateProposal
    \/ \E c \in Clients, i \in Ticks : CronPass(c,i) \/ DeposedCronPass(c,i)
    \/ \E s \in 1..3 : CommitOccurrence(s)
    \/ \E i \in Ticks : MachineLoss(i) \/ ReportAttemptEnd(i) \/ \E m \in Nodes : StartRun(i,m)
    \/ UNCHANGED vars

Spec == Init /\ [][Next]_vars

Fairness ==
    /\ WF_vars(Tick)
    /\ WF_vars(Elect)
    /\ WF_vars(\E c \in Clients, i \in Ticks : CronPass(c,i))
    /\ \A s \in 1..3 : WF_vars(CommitOccurrence(s))
    /\ \A i \in Ticks : WF_vars(\E m \in Nodes : StartRun(i,m))
    /\ \A i \in Ticks : WF_vars(ReportAttemptEnd(i))

LiveSpec == Spec /\ Fairness

CON020_OneRunPerOccurrence == \A i \in Ticks : seen[i] <= 1
FT030_OneRunPerOccurrence == \A i \in Ticks : seen[i] <= 1
FT031_DueOccurrenceEventuallyRecorded ==
    \A i \in Ticks : (now >= i /\ ~paused /\ ~outage) ~> (cursor >= i \/ outage \/ paused)
REC021_RecordedOccurrenceStarted ==
    \A i \in Ticks : (run[i] = "pending") ~> (i \in launched \/ run[i] = "cancelled")
FT032_ForbidNeverOverlaps ==
    /\ Cardinality({i \in Ticks : Alive(i)}) <= 1
    /\ [][\A i,j \in Ticks : (run[i] = "unknown" /\ i # j /\ seen'[j] > seen[j]) => run'[j] = "skipped"]_vars
COR100_ReplaceStopsBeforeStart ==
    /\ Cardinality({i \in Ticks : Alive(i)}) <= 1
    /\ [][\A i \in launched' \ launched : \A j \in stop : Reported(j)]_vars
COR102_NoOccurrenceWhilePaused ==
    [][ /\ paused => seen' = seen
        /\ paused /\ ~paused' => cursor' >= Latest(now)]_vars
REC022_CatchUpAtMostOne ==
    [][\A i \in Ticks : (~outage /\ i < lastDuringOutage /\ seen[i] = 0) => seen'[i] = 0]_vars

RecoveredOccurrence == crashes > 0 /\ \E i \in launched : run[i] = "ended"
NotRecoveredOccurrence == ~RecoveredOccurrence
=============================================================================
