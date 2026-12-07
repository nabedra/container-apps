------------------------- MODULE WorkerEventReceipts -------------------------
EXTENDS Integers, FiniteSets, LifecycleAudit

CONSTANTS Mode, Nodes, Workers, Clients, LeaderBudget, RestartBudget, AckLossBudget,
          TrimBudget, OverwriteBudget, ReachabilityBudget, Mutant

VARIABLES leader, capable, active, subject, outbox, initiations, queued, confirmed,
          acknowledged, receipts, audit, expected, faults, review

vars == <<leader, capable, active, subject, outbox, initiations, queued, confirmed,
          acknowledged, receipts, audit, expected, faults, review>>
Versions == 1..2
Kinds == {"pod.started", "volume.attached", "volume.detached", "volume.failed", "route.ready", "route.failed"}
Reports == [name : Kinds \ {"route.failed"}, subject : Workers, version : Versions, edge : {0}]
Events == [name : Kinds, subject : Workers, version : Versions, edge : {0}]
Closing == [worker : Workers, version : Versions]
NoReport == Event("none", 0, 0, 0)
NoReview == [client |-> 0, worker |-> 0, decision |-> "none", event |-> NoReport, trimmedAtSubmit |-> FALSE]
FirstWorker == CHOOSE worker \in Workers : \A other \in Workers : worker <= other
SecondWorker == CHOOSE worker \in Workers \ {FirstWorker} : TRUE

Init ==
    /\ leader \in Nodes /\ capable = Workers /\ active = FALSE
    /\ subject = [version |-> 1, worker |-> FirstWorker, closing |-> {}, targetReady |-> TRUE,
                  serving |-> {}, unreachable |-> {}]
    /\ outbox = [worker \in Workers |-> NoReport] /\ initiations = {} /\ queued = {} /\ confirmed = {}
    /\ acknowledged = {} /\ receipts = {} /\ audit = EmptyAudit /\ expected = {} /\ review = NoReview
    /\ faults = [leader |-> 0, restart |-> 0, lostAck |-> 0, trim |-> 0, overwrite |-> 0, reachability |-> 0]

UpgradeEventPeer(node) ==
    /\ node \notin capable /\ capable' = capable \cup {node}
    /\ UNCHANGED <<leader, active, subject, outbox, initiations, queued, confirmed, acknowledged,
                   receipts, audit, expected, faults, review>>

ActivateLifecycleObservations ==
    /\ capable = Nodes /\ ~active /\ active' = TRUE
    /\ UNCHANGED <<leader, capable, subject, outbox, initiations, queued, confirmed, acknowledged,
                   receipts, audit, expected, faults, review>>

PersistObservation(worker, event, proved) ==
    /\ outbox[worker] = NoReport /\ event \notin queued
    /\ outbox' = [outbox EXCEPT ![worker] = event]
    /\ queued' = queued \cup {event}
    /\ confirmed' = IF proved THEN confirmed \cup {event} ELSE confirmed

WorkerStartsContainer ==
    /\ Mode = "pod" /\ active /\ subject.version \notin initiations
    /\ initiations' = initiations \cup {subject.version}
    /\ IF Mutant = "start_on_intent"
       THEN PersistObservation(subject.worker, Event("pod.started", subject.worker, subject.version, 0), FALSE)
       ELSE UNCHANGED <<outbox, queued, confirmed>>
    /\ UNCHANGED <<leader, capable, active, subject, acknowledged, receipts, audit, expected, faults, review>>

WorkerConfirmsRuntimeStart ==
    /\ Mode = "pod" /\ active /\ subject.version \in initiations
    /\ PersistObservation(subject.worker, Event("pod.started", subject.worker, subject.version, 0), TRUE)
    /\ UNCHANGED <<leader, capable, active, subject, initiations, acknowledged, receipts, audit, expected, faults, review>>

WorkerConfirmsVolumeResult(name) ==
    /\ Mode = "volume" /\ active
    /\ PersistObservation(subject.worker, Event(name, subject.worker, subject.version, 0), TRUE)
    /\ UNCHANGED <<leader, capable, active, subject, initiations, acknowledged, receipts, audit, expected, faults, review>>

WorkerConfirmsVolumeDetach(close) ==
    /\ Mode = "volume" /\ active /\ close \in subject.closing
    /\ PersistObservation(close.worker, Event("volume.detached", close.worker, close.version, 0), TRUE)
    /\ UNCHANGED <<leader, capable, active, subject, initiations, acknowledged, receipts, audit, expected, faults, review>>

IngressConfirmsRoute ==
    /\ Mode = "route" /\ active /\ subject.targetReady
    /\ PersistObservation(subject.worker, Event("route.ready", subject.worker, subject.version, 0), TRUE)
    /\ UNCHANGED <<leader, capable, active, subject, initiations, acknowledged, receipts, audit, expected, faults, review>>

ReplaceSubject(client) ==
    /\ active /\ subject.version = 1
    /\ subject' = [subject EXCEPT !.version = 2, !.worker = SecondWorker, !.targetReady = TRUE,
                    !.closing = IF Mode = "volume" THEN @ \cup {[worker |-> FirstWorker, version |-> 1]} ELSE @]
    /\ review' = [NoReview EXCEPT !.client = client, !.decision = "replaced"]
    /\ UNCHANGED <<leader, capable, active, outbox, initiations, queued, confirmed, acknowledged,
                   receipts, audit, expected, faults>>

ValidForCurrentSubject(event) ==
    /\ event.subject = subject.worker /\ event.version = subject.version
    /\ event.name # "route.ready" \/ subject.targetReady

MatchesClosing(event) ==
    event.name = "volume.detached" /\ [worker |-> event.subject, version |-> event.version] \in subject.closing

SubmitEventObservation(client, worker, dropAck) ==
    /\ active /\ outbox[worker] # NoReport
    /\ ~dropAck \/ faults.lostAck < AckLossBudget
    /\ LET event == outbox[worker]
           current == event.name # "volume.detached" /\ ValidForCurrentSubject(event)
           recordedClose == MatchesClosing(event)
           expectedAppend == /\ event \in confirmed /\ event \notin expected /\ (current \/ recordedClose)
           duplicates == IF Mutant = "dedupe_from_retention" THEN audit.retained ELSE receipts
           canAppend == /\ event \notin duplicates
                        /\ \/ current
                           \/ recordedClose /\ Mutant # "ignore_closing_receipt"
                           \/ Mutant = "ignore_observation_version" /\ event.name # "volume.detached"
           written == IF canAppend THEN {event} ELSE {}
       IN /\ expected' = IF expectedAppend THEN expected \cup {event} ELSE expected
          /\ audit' = AppendEvents(audit, written)
          /\ receipts' = receipts \cup written
          /\ outbox' = IF dropAck THEN outbox ELSE [outbox EXCEPT ![worker] = NoReport]
          /\ acknowledged' = IF dropAck THEN acknowledged ELSE acknowledged \cup {event}
          /\ subject' = IF canAppend /\ event.name = "route.ready"
                        THEN [subject EXCEPT !.serving = @ \cup {event.version}] ELSE subject
          /\ review' = [client |-> client, worker |-> worker, event |-> event,
                        trimmedAtSubmit |-> (faults.trim > 0 /\ event \notin audit.retained),
                        decision |-> CASE canAppend /\ dropAck -> "lost_ack"
                                        [] canAppend /\ ~dropAck -> "emitted"
                                        [] ~canAppend /\ event \in receipts -> "replay"
                                        [] OTHER -> "stale"]
    /\ faults' = [faults EXCEPT !.lostAck = IF dropAck THEN @ + 1 ELSE @]
    /\ UNCHANGED <<leader, capable, active, initiations, queued, confirmed>>

CommitWorkerUnreachable ==
    /\ Mode = "volume" /\ active /\ faults.reachability < ReachabilityBudget
    /\ subject' = [subject EXCEPT !.unreachable = @ \cup {subject.worker}]
    /\ audit' = AppendEvents(audit, IF Mutant = "detach_on_lost"
                                   THEN {Event("volume.detached", subject.worker, subject.version, 0)} ELSE {})
    /\ faults' = [faults EXCEPT !.reachability = @ + 1]
    /\ UNCHANGED <<leader, capable, active, outbox, initiations, queued, confirmed,
                   acknowledged, receipts, expected, review>>

CommitNoReadyUpstream ==
    /\ Mode = "route" /\ active /\ subject.targetReady /\ faults.reachability < ReachabilityBudget
    /\ LET failure == Event("route.failed", subject.worker, subject.version, 0)
           usedToServe == subject.version \in subject.serving
       IN /\ expected' = IF usedToServe THEN expected \cup {failure} ELSE expected
          /\ audit' = AppendEvents(audit, IF usedToServe \/ Mutant = "fail_unserved_route" THEN {failure} ELSE {})
    /\ subject' = [subject EXCEPT !.targetReady = FALSE]
    /\ faults' = [faults EXCEPT !.reachability = @ + 1]
    /\ UNCHANGED <<leader, capable, active, outbox, initiations, queued, confirmed, acknowledged, receipts, review>>

OverwriteLatestWorkerStatus(worker) ==
    /\ active /\ outbox[worker] # NoReport /\ faults.overwrite < OverwriteBudget
    /\ faults' = [faults EXCEPT !.overwrite = @ + 1]
    /\ outbox' = IF Mutant = "overwrite_outbox" THEN [outbox EXCEPT ![worker] = NoReport] ELSE outbox
    /\ UNCHANGED <<leader, capable, active, subject, initiations, queued, confirmed, acknowledged,
                   receipts, audit, expected, review>>

RestartEventWorker(worker) ==
    /\ active /\ outbox[worker] # NoReport /\ faults.restart < RestartBudget
    /\ faults' = [faults EXCEPT !.restart = @ + 1]
    /\ outbox' = IF Mutant = "forget_on_restart" THEN [outbox EXCEPT ![worker] = NoReport] ELSE outbox
    /\ UNCHANGED <<leader, capable, active, subject, initiations, queued, confirmed, acknowledged,
                   receipts, audit, expected, review>>

RotateLeader ==
    /\ faults.leader < LeaderBudget /\ leader' \in Nodes \ {leader}
    /\ faults' = [faults EXCEPT !.leader = @ + 1]
    /\ UNCHANGED <<capable, active, subject, outbox, initiations, queued, confirmed, acknowledged,
                   receipts, audit, expected, review>>

TrimEventLog ==
    /\ faults.trim < TrimBudget /\ audit.retained # {}
    /\ faults' = [faults EXCEPT !.trim = @ + 1] /\ audit' = [audit EXCEPT !.retained = {}]
    /\ UNCHANGED <<leader, capable, active, subject, outbox, initiations, queued, confirmed,
                   acknowledged, receipts, expected, review>>

Next ==
    \/ \E n \in Nodes : UpgradeEventPeer(n)
    \/ ActivateLifecycleObservations
    \/ WorkerStartsContainer
    \/ WorkerConfirmsRuntimeStart
    \/ \E kind \in {"volume.attached", "volume.failed"} : WorkerConfirmsVolumeResult(kind)
    \/ \E close \in subject.closing : WorkerConfirmsVolumeDetach(close)
    \/ IngressConfirmsRoute
    \/ \E c \in Clients : ReplaceSubject(c)
    \/ \E c \in Clients, worker \in Workers, dropAck \in BOOLEAN : SubmitEventObservation(c, worker, dropAck)
    \/ CommitWorkerUnreachable
    \/ CommitNoReadyUpstream
    \/ \E worker \in Workers : OverwriteLatestWorkerStatus(worker) \/ RestartEventWorker(worker)
    \/ RotateLeader
    \/ TrimEventLog

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ leader \in Nodes /\ capable \subseteq Nodes /\ active \in BOOLEAN
    /\ subject \in [version : Versions, worker : Workers, closing : SUBSET Closing,
                    targetReady : BOOLEAN, serving : SUBSET Versions, unreachable : SUBSET Workers]
    /\ outbox \in [Workers -> Reports \cup {NoReport}] /\ initiations \subseteq Versions
    /\ queued \subseteq Reports /\ confirmed \subseteq Reports /\ acknowledged \subseteq Reports
    /\ receipts \subseteq Reports /\ expected \subseteq Events
    /\ audit \in [emitted : SUBSET Events, retained : SUBSET Events, repeated : SUBSET Events]
    /\ faults \in [leader : 0..LeaderBudget, restart : 0..RestartBudget, lostAck : 0..AckLossBudget,
                    trim : 0..TrimBudget, overwrite : 0..OverwriteBudget, reachability : 0..ReachabilityBudget]
    /\ review \in [client : Clients \cup {0}, worker : Workers \cup {0}, event : Reports \cup {NoReport},
                   trimmedAtSubmit : BOOLEAN,
                   decision : {"none", "replaced", "lost_ack", "emitted", "replay", "stale"}]

PendingReports == {outbox[worker] : worker \in Workers} \ {NoReport}
ExactObservationAudit ==
    /\ audit.emitted = expected /\ audit.repeated = {}
    /\ queued \ acknowledged = PendingReports

COR103_PodStartedFromRuntime == Mode = "pod" => ExactObservationAudit
COR104_ConfirmedVolumeAndRouteEdges == Mode # "pod" => ExactObservationAudit

RuntimeStartedAfterConfirmation ==
    /\ Mode = "pod" /\ review.decision = "emitted" /\ review.event \in confirmed
    /\ subject.version \in initiations
DetachOfReplacedAllocation ==
    /\ Mode = "volume" /\ subject.version = 2
    /\ Event("volume.detached", FirstWorker, 1, 0) \in audit.emitted
LossDoesNotDetach ==
    /\ Mode = "volume" /\ faults.reachability > 0 /\ subject.closing = {}
    /\ Event("volume.detached", FirstWorker, 1, 0) \notin audit.emitted
LostAckReplayedAfterTrim ==
    /\ review.decision = "replay" /\ review.trimmedAtSubmit /\ review.event \in acknowledged
    /\ review.event.name # "volume.detached" /\ ValidForCurrentSubject(review.event)
    /\ faults.restart > 0 /\ faults.leader > 0 /\ faults.lostAck > 0 /\ faults.trim > 0 /\ faults.overwrite > 0
TwoWorkerReportsOverlap ==
    /\ subject.version = 2 /\ \A worker \in Workers : outbox[worker] # NoReport
    /\ faults.leader > 0
StaleRouteObservationRejected ==
    /\ Mode = "route" /\ review.decision = "stale" /\ review.event.version # subject.version
RouteLosesReadyUpstream ==
    /\ Mode = "route" /\ {Event("route.ready", FirstWorker, 1, 0), Event("route.failed", FirstWorker, 1, 0)} \subseteq audit.emitted

NotRuntimeStartedAfterConfirmation == ~RuntimeStartedAfterConfirmation
NotDetachOfReplacedAllocation == ~DetachOfReplacedAllocation
NotLossDoesNotDetach == ~LossDoesNotDetach
NotLostAckReplayedAfterTrim == ~LostAckReplayedAfterTrim
NotTwoWorkerReportsOverlap == ~TwoWorkerReportsOverlap
NotStaleRouteObservationRejected == ~StaleRouteObservationRejected
NotRouteLosesReadyUpstream == ~RouteLosesReadyUpstream

=============================================================================
