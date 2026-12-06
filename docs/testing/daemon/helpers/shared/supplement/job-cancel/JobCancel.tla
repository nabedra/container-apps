-------------------------- MODULE JobCancel --------------------------
EXTENDS Naturals
CONSTANTS Nodes, Clients, MaxLoss, MaxPartition, Mutant
VARIABLES row, local, wire, faults, violation
vars == <<row,local,wire,faults,violation>>
None == "none"
Attempt == 0..2
Actors == Nodes \cup {None}
Phases == {"waiting","allocated","running","failed","cancelled"}

TypeOK ==
    /\ row \in [phase:Phases,id:Attempt,owner:Actors,canceller:Clients \cup {None},cancelledAt:Attempt]
    /\ local \in [runtime:{"absent","alive","terminated"},ticket:Attempt,stopAge:0..2]
    /\ wire \in [target:Actors,reply:{"none","start","failed"},id:Attempt,seen:Phases]
    /\ faults \in [loss:0..MaxLoss,partitions:0..MaxPartition,isolated:Actors,cancelledWhileIsolated:BOOLEAN]
    /\ violation \in BOOLEAN

Init ==
    /\ row = [phase |-> "waiting",id |-> 0,owner |-> None,canceller |-> None,cancelledAt |-> 0]
    /\ local = [runtime |-> "absent",ticket |-> 0,stopAge |-> 0]
    /\ wire = [target |-> None,reply |-> "none",id |-> 0,seen |-> "waiting"]
    /\ faults = [loss |-> 0,partitions |-> 0,isolated |-> None,cancelledWhileIsolated |-> FALSE]
    /\ violation = FALSE

ProposeAttempt(n) ==
    /\ row.phase \in {"waiting","failed"} /\ row.id < 2 /\ wire.target = None
    /\ n # faults.isolated
    /\ wire' = [wire EXCEPT !.target = n]
    /\ UNCHANGED <<row,local,faults,violation>>

CommitAttempt ==
    /\ wire.target # None /\ row.id < 2
    /\ wire' = [wire EXCEPT !.target = None]
    /\ IF row.phase \in {"waiting","failed"} \/ Mutant = "commit_stale_attempt"
       THEN /\ row' = [row EXCEPT !.phase = "allocated", !.id = @ + 1, !.owner = wire.target]
            /\ local' = [local EXCEPT !.ticket = row.id + 1]
       ELSE UNCHANGED <<row,local>>
    /\ UNCHANGED <<faults,violation>>

RuntimeStart ==
    /\ local.ticket # 0 /\ local.runtime = "absent" /\ wire.reply = "none"
    /\ IF Mutant = "launch_stale_ticket" THEN TRUE
       ELSE row.phase = "allocated" /\ row.owner # faults.isolated /\ local.ticket = row.id
    /\ local' = [local EXCEPT !.runtime = "alive", !.ticket = 0]
    /\ wire' = [wire EXCEPT !.reply = "start", !.id = local.ticket]
    /\ violation' = (violation \/ row.phase = "cancelled")
    /\ UNCHANGED <<row,faults>>

RuntimeExit ==
    /\ local.runtime \in {"alive","terminated"} /\ wire.reply = "none"
    /\ local' = [local EXCEPT !.runtime = "absent"]
    /\ wire' = [wire EXCEPT !.reply = "failed", !.id = row.id]
    /\ UNCHANGED <<row,faults,violation>>

RecordReply ==
    /\ wire.reply # "none" /\ row.owner # faults.isolated
    /\ wire' = [wire EXCEPT !.reply = "none"]
    /\ row' = IF (row.phase \in {"allocated","running"} /\ wire.id = row.id)
              \/ Mutant = "apply_late_reply"
              THEN [row EXCEPT !.phase = IF wire.reply = "start" THEN "running" ELSE "failed"]
              ELSE row
    /\ UNCHANGED <<local,faults,violation>>

LoseStartReply ==
    /\ wire.reply = "start" /\ faults.loss < MaxLoss
    /\ faults' = [faults EXCEPT !.loss = @ + 1]
    /\ wire' = [wire EXCEPT !.reply = "none"]
    /\ UNCHANGED <<row,local,violation>>

ResendStartReply ==
    /\ wire.reply = "none" /\ local.runtime = "alive" /\ row.phase = "allocated"
    /\ row.owner # faults.isolated
    /\ wire' = [wire EXCEPT !.reply = "start", !.id = row.id]
    /\ UNCHANGED <<row,local,faults,violation>>

CommitCancel(c) ==
    /\ row.canceller = None
    /\ row' = [row EXCEPT !.canceller = c, !.cancelledAt = row.id, !.phase = IF Mutant = "cancel_as_failure" /\ row.id > 0
             THEN "failed" ELSE "cancelled"]
    /\ faults' = [faults EXCEPT !.cancelledWhileIsolated = row.owner # None
                  /\ row.owner = faults.isolated /\ local.runtime = "alive"]
    /\ UNCHANGED <<local,wire,violation>>

ReadRun(c) ==
    /\ c # row.canceller
    /\ wire' = [wire EXCEPT !.seen = row.phase]
    /\ UNCHANGED <<row,local,faults,violation>>

Partition(n) ==
    /\ faults.partitions < MaxPartition /\ faults.isolated = None
    /\ faults' = [faults EXCEPT !.partitions = @ + 1, !.isolated = n]
    /\ UNCHANGED <<row,local,wire,violation>>

Heal ==
    /\ faults.isolated # None
    /\ faults' = [faults EXCEPT !.isolated = None]
    /\ UNCHANGED <<row,local,wire,violation>>

RetryTerminate ==
    /\ row.phase = "cancelled" /\ local.runtime = "alive"
    /\ row.owner # faults.isolated /\ Mutant # "forget_runtime_stop"
    /\ local' = [local EXCEPT !.runtime = "terminated", !.stopAge = 0]
    /\ UNCHANGED <<row,wire,faults,violation>>

KillTimer ==
    /\ local.runtime = "terminated" /\ local.stopAge = 2
    /\ local' = [local EXCEPT !.runtime = "absent"]
    /\ UNCHANGED <<row,wire,faults,violation>>

Tick ==
    /\ local.runtime = "terminated" /\ local.stopAge < 2
    /\ local' = [local EXCEPT !.stopAge = @ + 1]
    /\ UNCHANGED <<row,wire,faults,violation>>

Next ==
    \/ \E n \in Nodes : ProposeAttempt(n) \/ Partition(n)
    \/ \E c \in Clients : CommitCancel(c) \/ ReadRun(c)
    \/ CommitAttempt \/ RuntimeStart \/ RuntimeExit \/ RecordReply \/ LoseStartReply
    \/ ResendStartReply \/ Heal \/ RetryTerminate \/ KillTimer \/ Tick
    \/ UNCHANGED vars

Spec == Init /\ [][Next]_vars /\ WF_vars(RetryTerminate) /\ WF_vars(Tick) /\ WF_vars(KillTimer)
COR095_CancelIsFinal == row.canceller # None => row.phase = "cancelled" /\ ~violation
COR095_NoNewAttempt == row.canceller # None => row.id = row.cancelledAt
COR095_CancelStopsContainer ==
    (<>[](row.owner = None \/ row.owner # faults.isolated))
       => (row.phase = "cancelled" ~> local.runtime = "absent")

WaitingCancelReached == row.canceller # None /\ row.id = 0 /\ wire.seen = "cancelled"
LateStartReplyReached == row.phase = "cancelled" /\ wire.reply = "start"
GoneAfterLostReply == row.phase = "cancelled" /\ faults.loss > 0 /\ local.stopAge = 2 /\ local.runtime = "absent"
RetryRacesCancel == row.id = 1 /\ wire.target # None /\ row.phase = "cancelled"
CancelledContainerGoneAfterHeal ==
    /\ faults.cancelledWhileIsolated /\ faults.isolated = None
    /\ row.phase = "cancelled" /\ local.stopAge = 2 /\ local.runtime = "absent"
NotWaitingCancelReached == ~WaitingCancelReached
NotLateStartReplyReached == ~LateStartReplyReached
NotGoneAfterLostReply == ~GoneAfterLostReply
NotRetryRacesCancel == ~RetryRacesCancel
NotCancelledContainerGoneAfterHeal == ~CancelledContainerGoneAfterHeal
=======================================================================
