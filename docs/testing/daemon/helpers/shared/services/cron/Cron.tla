------------------------------- MODULE Cron -------------------------------
EXTENDS Integers, FiniteSets

CONSTANTS Nodes, Clients, Policy, LastTick, MaxChanges, MaxCrashes, MaxDrift,
          MaxDuplicates, MaxLoss, MaxQuorumLoss, MaxPause, ScheduleMode, Mutant

Ticks == 1..LastTick
NoNode == "none"
\* The slot distinguishes current, deposed and duplicate submissions. Apply
\* uses the requested tick, and the worker guards distinguish the two clients.
NoProposal == [tick |-> 0, client |-> 0]
NoRecovery == [cutoff |-> 0, floor |-> 0, pauseEpoch |-> 0, client |-> 0]
RecoveryRequest == [cutoff: 0..LastTick, floor: 0..(LastTick+1),
                    pauseEpoch: 0..MaxPause, client: Clients \cup {0}]
Proposal == [tick: 0..LastTick, client: Clients \cup {0}]
States == {"absent","skipped","pending","running","unknown","cancelled","ended"}

VARIABLES now, leader, stale, skew, changes, crashes, drifts, duplicates, losses,
          outage, outages, gapAdvanced, paused, pauseCount, cursor, seen, run, stop, launched,
          activeProposal, staleProposal, duplicateProposal,
          recoveryProposal, recoveryCutoff, recoverySkipped
clock == <<now, skew, drifts>>
election == <<leader, stale, changes, crashes, outage, outages, gapAdvanced>>
records == <<paused, pauseCount, cursor, seen, run, stop, launched, recoveryCutoff, recoverySkipped>>
channel == <<activeProposal, staleProposal, duplicateProposal, duplicates, recoveryProposal>>
vars == <<clock, election, records, channel, losses>>

TypeOK ==
    /\ now \in 0..(LastTick+1)
    /\ leader \in Nodes \cup {NoNode} /\ stale \in Nodes \cup {NoNode}
    /\ skew \in {-1,0,1} /\ drifts \in 0..MaxDrift
    /\ changes \in 0..MaxChanges /\ crashes \in 0..MaxCrashes
    /\ duplicates \in 0..MaxDuplicates /\ losses \in 0..MaxLoss
    /\ gapAdvanced \in BOOLEAN /\ recoveryProposal \in RecoveryRequest
    /\ recoveryCutoff \in 0..LastTick /\ recoverySkipped \subseteq Ticks
    /\ outage \in BOOLEAN /\ outages \in 0..MaxQuorumLoss
    /\ paused \in BOOLEAN /\ pauseCount \in 0..MaxPause
    /\ cursor \in 0..(LastTick+1)
    /\ seen \in [Ticks -> 0..(2+MaxChanges+MaxCrashes+MaxDuplicates)]
    /\ run \in [Ticks -> States] /\ stop \subseteq Ticks
    /\ launched \subseteq Ticks
    /\ activeProposal \in Proposal /\ staleProposal \in Proposal /\ duplicateProposal \in Proposal

Init ==
    /\ now = 0 /\ skew = 0 /\ drifts = 0
    /\ leader \in Nodes /\ stale = NoNode /\ changes = 0 /\ crashes = 0
    /\ gapAdvanced = FALSE
    /\ recoveryProposal = NoRecovery /\ recoveryCutoff = 0 /\ recoverySkipped = {}
    /\ outage = FALSE /\ outages = 0 /\ losses = 0
    /\ paused = FALSE /\ pauseCount = 0 /\ cursor = 0
    /\ seen = [i \in Ticks |-> 0] /\ run = [i \in Ticks |-> "absent"]
    /\ launched = {} /\ stop = {}
    /\ activeProposal = NoProposal /\ staleProposal = NoProposal
    /\ duplicateProposal = NoProposal /\ duplicates = 0

Max(a,b) == IF a >= b THEN a ELSE b
Min(a,b) == IF a <= b THEN a ELSE b
Reading == Min(LastTick+1, Max(0, now + skew))
Latest(at) == Min(at, LastTick)
ShortGaps == ScheduleMode = "short-gap"
OperatorCutoff == ScheduleMode = "operator-cutoff"
PreserveDue == ScheduleMode # "legacy" /\ Mutant # "prefix_latest_due_short_gap"
ReplayMarked(i) == Mutant = "record_every_missed" /\ i \in recoverySkipped
Eligible(i) == (i > cursor \/ ReplayMarked(i)) /\ seen[i] = 0
EarlierUnrecorded(i) == \E j \in Ticks : j < i /\ Eligible(j)
NormalDue(i, at) ==
    IF PreserveDue
    THEN i <= Latest(at) /\ Eligible(i) /\ ~EarlierUnrecorded(i)
    ELSE i = Latest(at) /\ i > cursor
CanPropose(i, at) ==
    /\ ~paused /\ i \in Ticks
    /\ IF Mutant = "fire_on_exact_tick" THEN NormalDue(i,at) /\ i = at
       ELSE IF Mutant = "ignore_newest_recorded" THEN i = Latest(at)
       ELSE IF Mutant = "record_every_missed" /\ ~OperatorCutoff THEN i <= Latest(at) /\ i > cursor
       ELSE NormalDue(i,at)

Tick ==
    /\ now < LastTick+1
    /\ ~ShortGaps \/ leader # NoNode \/ ~gapAdvanced
    /\ now' = now+1
    /\ gapAdvanced' = (ShortGaps /\ leader = NoNode)
    /\ UNCHANGED <<skew, drifts, leader, stale, changes, crashes, outage, outages, records, channel, losses>>

ClockDrift ==
    /\ drifts < MaxDrift
    /\ skew' \in {-1,1} /\ drifts' = drifts+1
    /\ UNCHANGED <<now,election,records,channel,losses>>

CronPass(c,i) ==
    /\ leader # NoNode /\ ~outage /\ activeProposal = NoProposal
    /\ CanPropose(i, Reading)
    /\ activeProposal' = [tick |-> i, client |-> c]
    /\ UNCHANGED <<clock, election, records, staleProposal, duplicateProposal, duplicates, losses, recoveryProposal>>

\* The deposed worker gets a stale proposal for a tick it could have read.
DeposedCronPass(c,i) ==
    /\ stale # NoNode /\ staleProposal = NoProposal /\ i = Latest(Reading) /\ i \in Ticks
    /\ activeProposal # NoProposal /\ activeProposal.client # c
    /\ staleProposal' = [tick |-> i, client |-> c]
    /\ UNCHANGED <<clock, election, records, activeProposal, duplicateProposal, duplicates, losses, recoveryProposal>>

DuplicateProposal ==
    /\ duplicates < MaxDuplicates /\ duplicateProposal = NoProposal
    /\ duplicateProposal' \in {activeProposal,staleProposal} \ {NoProposal}
    /\ duplicates' = duplicates+1
    /\ UNCHANGED <<clock,election,records,activeProposal,staleProposal,losses,recoveryProposal>>

LeaderChange ==
    /\ changes < MaxChanges /\ leader # NoNode
    /\ changes' = changes+1 /\ leader' \in Nodes \ {leader}
    /\ stale' = leader /\ staleProposal' = activeProposal /\ activeProposal' = NoProposal
    /\ UNCHANGED <<clock, crashes, outage, outages, gapAdvanced, records, duplicateProposal, duplicates, losses, recoveryProposal>>

LeaderCrash ==
    /\ crashes < MaxCrashes /\ leader # NoNode
    /\ crashes' = crashes+1 /\ leader' = NoNode
    /\ activeProposal' \in {activeProposal, NoProposal}
    /\ UNCHANGED <<clock, stale, changes, outage, outages, gapAdvanced, records, staleProposal,
                   duplicateProposal, duplicates, losses, recoveryProposal>>

Elect ==
    /\ leader = NoNode /\ ~outage
    /\ leader' \in Nodes
    /\ gapAdvanced' = FALSE
    /\ UNCHANGED <<clock, stale, changes, crashes, outage, outages, records, channel, losses>>

QuorumLoss ==
    /\ outages < MaxQuorumLoss /\ ~outage
    /\ outage' = TRUE /\ outages' = outages+1 /\ leader' = NoNode
    /\ activeProposal' = NoProposal /\ staleProposal' = NoProposal /\ duplicateProposal' = NoProposal
    /\ UNCHANGED <<clock, stale, changes, crashes, gapAdvanced, records, duplicates, losses, recoveryProposal>>

QuorumRestored ==
    /\ outage
    /\ outage' = FALSE
    /\ UNCHANGED <<clock, leader, stale, changes, crashes, outages, gapAdvanced, paused, pauseCount,
                   cursor, seen, run, stop, launched, channel, losses, recoveryCutoff, recoverySkipped>>

Outstanding(i) == run[i] \in {"pending","running","unknown"}
Reported(i) == run[i] \in {"cancelled","ended"}
Alive(i) == run[i] \in {"running","unknown"}
OlderOutstanding(i) == {j \in Ticks : j # i /\ Outstanding(j)}
CanRecord(p) ==
    /\ ~paused
    /\ IF Mutant \in {"apply_no_recheck","ignore_newest_recorded"}
       THEN p.tick \in Ticks
       ELSE IF PreserveDue THEN NormalDue(p.tick, LastTick) ELSE p.tick > cursor
    /\ seen[p.tick] < 2+MaxChanges+MaxCrashes+MaxDuplicates

ApplyOccurrence(i, floor) ==
    LET busy == IF Mutant = "unreachable_attempt_ended"
                THEN {j \in OlderOutstanding(i) : run[j] # "unknown"} ELSE OlderOutstanding(i)
        skip == Policy = "forbid" /\ busy # {}
        replace == Policy = "replace"
    IN /\ seen' = [seen EXCEPT ![i] = @+1]
            /\ cursor' = Max(floor,i)
            /\ run' = [j \in Ticks |->
                           IF j = i /\ run[j] = "absent" THEN IF skip THEN "skipped" ELSE "pending"
                           ELSE IF replace /\ j # i /\ run[j] = "pending" THEN "cancelled"
                           ELSE run[j]]
            /\ stop' = IF replace THEN stop \cup {j \in OlderOutstanding(i) : Alive(j)} ELSE stop

CommitOccurrence(slot) ==
    LET p == CASE slot = 1 -> activeProposal [] slot = 2 -> staleProposal [] OTHER -> duplicateProposal IN
    /\ leader # NoNode /\ ~outage /\ p # NoProposal
    /\ activeProposal' = IF slot = 1 THEN NoProposal ELSE activeProposal
    /\ staleProposal' = IF slot = 2 THEN NoProposal ELSE staleProposal
    /\ duplicateProposal' = IF slot = 3 THEN NoProposal ELSE duplicateProposal
    /\ IF CanRecord(p) THEN ApplyOccurrence(p.tick, cursor) ELSE UNCHANGED <<seen,cursor,run,stop>>
    /\ UNCHANGED <<clock, election, paused, pauseCount, launched, duplicates, losses,
                   recoveryProposal, recoveryCutoff, recoverySkipped>>

SafeReading == Max(0, Reading-1)

SubmitCronRecovery(c,cutoff) ==
    /\ OperatorCutoff /\ ~paused /\ recoveryProposal = NoRecovery
    /\ cutoff > cursor
    /\ recoveryProposal' = [cutoff |-> cutoff, floor |-> cursor, pauseEpoch |-> pauseCount, client |-> c]
    /\ UNCHANGED <<clock, election, records, activeProposal, staleProposal, duplicateProposal, duplicates, losses>>

CanRecover ==
    /\ ~paused
    /\ recoveryProposal.cutoff > cursor
    /\ recoveryProposal.cutoff <= (IF Mutant = "prefix_allow_future_cutoff" THEN Reading ELSE SafeReading)
    /\ (Mutant = "prefix_unfenced_cutoff" \/ (recoveryProposal.floor = cursor /\ recoveryProposal.pauseEpoch = pauseCount))
    /\ Latest(recoveryProposal.cutoff) > cursor

RecordCronRecovery ==
    /\ leader # NoNode /\ ~outage /\ recoveryProposal # NoRecovery
    /\ recoveryProposal' = NoRecovery
    /\ IF CanRecover
       THEN LET cutoff == recoveryProposal.cutoff
                chosen == Latest(cutoff)
            IN /\ ApplyOccurrence(chosen, cutoff)
               /\ recoveryCutoff' = cutoff
               /\ recoverySkipped' = recoverySkipped \cup {j \in Ticks : cursor < j /\ j < chosen}
       ELSE UNCHANGED <<seen,cursor,run,stop,recoveryCutoff,recoverySkipped>>
    /\ UNCHANGED <<clock, election, paused, pauseCount, launched, activeProposal, staleProposal,
                   duplicateProposal, duplicates, losses>>

StartRun(i) ==
    /\ leader # NoNode /\ ~outage /\ run[i] = "pending" /\ now >= i
    /\ Mutant # "new_leader_ignores_unstarted" \/ changes+crashes = 0
    /\ Policy # "replace" \/ Mutant = "replace_no_wait" \/ OlderOutstanding(i) = {}
    /\ run' = [run EXCEPT ![i] = "running"]
    /\ launched' = launched \cup {i}
    /\ UNCHANGED <<clock, election, paused, pauseCount, cursor, seen, stop, channel, losses, recoveryCutoff, recoverySkipped>>

\* The affected attempt is the loss observable in this model. Host identity
\* does not enter the concurrency policy or the attempt-end confirmation.
MachineLoss(i) ==
    /\ losses < MaxLoss /\ run[i] = "running"
    /\ run' = [run EXCEPT ![i] = "unknown"]
    /\ losses' = losses+1
    /\ UNCHANGED <<clock, election, paused, pauseCount, cursor, seen, stop, launched, channel, recoveryCutoff, recoverySkipped>>

ReportAttemptEnd(i) ==
    /\ Alive(i)
    /\ run' = [run EXCEPT ![i] = IF i \in stop THEN "cancelled" ELSE "ended"]
    /\ UNCHANGED <<clock, election, paused, pauseCount, cursor, seen, stop, launched, channel, losses, recoveryCutoff, recoverySkipped>>

SetCronPaused ==
    /\ pauseCount < MaxPause /\ ~paused
    /\ paused' = TRUE /\ pauseCount' = pauseCount+1
    /\ UNCHANGED <<clock, election, cursor, seen, run, stop, launched, channel, losses, recoveryCutoff, recoverySkipped>>

SetCronResumed ==
    /\ paused
    /\ paused' = FALSE
    /\ cursor' = IF Mutant = "resume_keeps_cursor" THEN cursor ELSE Max(cursor,Latest(now))
    /\ UNCHANGED <<clock, election, pauseCount, seen, run, stop, launched, channel, losses, recoveryCutoff, recoverySkipped>>

Next ==
    \/ Tick \/ ClockDrift \/ LeaderChange \/ LeaderCrash \/ Elect \/ QuorumLoss \/ QuorumRestored
    \/ SetCronPaused \/ SetCronResumed \/ DuplicateProposal
    \/ \E c \in Clients, cutoff \in Ticks : SubmitCronRecovery(c,cutoff)
    \/ RecordCronRecovery
    \/ \E c \in Clients, i \in Ticks : CronPass(c,i) \/ DeposedCronPass(c,i)
    \/ \E s \in 1..3 : CommitOccurrence(s)
    \/ \E i \in Ticks : MachineLoss(i) \/ ReportAttemptEnd(i) \/ StartRun(i)
    \/ UNCHANGED vars

Spec == Init /\ [][Next]_vars

Fairness ==
    /\ WF_vars(Tick)
    /\ WF_vars(Elect)
    /\ WF_vars(\E c \in Clients, i \in Ticks : CronPass(c,i))
    /\ \A s \in 1..3 : WF_vars(CommitOccurrence(s))
    /\ WF_vars(RecordCronRecovery)
    /\ \A i \in Ticks : WF_vars(StartRun(i))
    /\ \A i \in Ticks : WF_vars(ReportAttemptEnd(i))

LiveSpec == Spec /\ Fairness
LiveRestoredSpec == LiveSpec /\ (outage ~> ~outage)

CON020_OneRunPerOccurrence == \A i \in Ticks : seen[i] <= 1
FT030_OneRunPerOccurrence == \A i \in Ticks : seen[i] <= 1
FT031_DueOccurrenceEventuallyRecorded ==
    \A i \in Ticks : (now >= i /\ ~paused /\ ~outage) ~> (seen[i] > 0 \/ i \in recoverySkipped \/ paused)
REC022_RecoveryCutoffFenced ==
    [][ (recoveryCutoff' > recoveryCutoff) =>
        /\ recoveryProposal # NoRecovery
        /\ recoveryProposal.floor = cursor /\ recoveryProposal.pauseEpoch = pauseCount
        /\ ~paused /\ recoveryCutoff' = recoveryProposal.cutoff /\ recoveryCutoff' <= SafeReading
      ]_vars
REC021_RecordedOccurrenceStarted ==
    \A i \in Ticks : (run[i] = "pending") ~> (i \in launched \/ run[i] = "cancelled")
AliveCount == Cardinality({i \in Ticks : Alive(i)})
FT032_ForbidNeverOverlaps ==
    [][ /\ AliveCount' <= 1
        /\ \A i,j \in Ticks : (run[i] = "unknown" /\ i # j /\ seen'[j] > seen[j]) => run'[j] = "skipped"
      ]_vars
COR100_ReplaceStopsBeforeStart ==
    [][ /\ AliveCount' <= 1
        /\ \A i \in launched' \ launched : \A j \in stop : Reported(j)
      ]_vars
COR102_NoOccurrenceWhilePaused ==
    [][ /\ paused => seen' = seen
        /\ paused /\ ~paused' => cursor' >= Latest(now)]_vars
REC022_CatchUpAtMostOne ==
    [][ /\ recoverySkipped \subseteq recoverySkipped'
        /\ \A i \in Ticks : i \in recoverySkipped => seen'[i] = seen[i]
        /\ recoveryCutoff' > recoveryCutoff =>
           LET chosen == Latest(recoveryCutoff')
           IN /\ seen'[chosen] = seen[chosen]+1
              /\ \A i \in Ticks \ {chosen} : seen'[i] = seen[i]
              /\ recoverySkipped' \ recoverySkipped = {i \in Ticks : cursor < i /\ i < chosen}
      ]_vars

OccurrenceCompleted ==
    \E i \in Ticks : seen[i] = 1 /\ i \in launched /\ run[i] = "ended" /\ now >= i
NotOccurrenceCompleted == ~OccurrenceCompleted

RecoveredOccurrence == crashes > 0 /\ \E i \in launched : run[i] = "ended"
NotRecoveredOccurrence == ~RecoveredOccurrence
=============================================================================
