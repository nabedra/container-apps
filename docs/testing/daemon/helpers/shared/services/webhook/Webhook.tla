------------------------------ MODULE Webhook ------------------------------
(***************************************************************************)
(* Cluster webhooks and watch cursors of Nabedra Container Apps.          *)
(* Plan: plans/1.0.0.md, "Protocol rules" / "Events and webhooks", the    *)
(* Command `AckWebhook`, the tables `event` and `webhook_cursor`, and the *)
(* register rows W01-W06 (guarantee G16).                                  *)
(*                                                                         *)
(* Raft is not re-modelled: the committed state (event log, oldest kept    *)
(* event, webhook cursors, dead letters) is one linearizable store, and   *)
(* `apply` is atomic. The leader can change at any step; a deposed leader *)
(* keeps delivering from its stale in-memory state until it notices.      *)
(* `AckWebhook` proposals travel in a set channel, so they are delayed,   *)
(* reordered, and lost at a leader change; `apply` re-checks them.        *)
(* Daemon-scope webhooks are out of scope (the plan says so).             *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets, Sequences

CONSTANTS
    Machines,          \* machines that can lead (voters)
    NoLeader,          \* no machine leads
    Webhooks,          \* cluster webhooks, one receiver each
    Watchers,          \* clients watching GET /v1/events?cursor=&follow=1
    NumEvents,
    OmittedEvent,      \* representative non-matching event (0 means all match)
    TrackReceipts,     \* retain receiver order and multiplicity for the success witness         \* events the cluster commits in a run
    Poison,            \* the event every receiver refuses forever, 0 for none
    RetryLimit,        \* failed attempts before an event is dead-lettered
    MaxLeaderCrashes,  \* fault budget: the leader crashes (volatile state lost)
    MaxDeposed,        \* fault budget: the leader is deposed and has not noticed
    MaxReceiverDown,   \* fault budget: a receiver goes down
    MaxLostAcks,       \* fault budget: the receiver accepted, the leader saw a failure
    ReplayBarrier,     \* proposed: require new-leader replay before accepting a surviving AckWebhook
    KeepBoundary,      \* treat the event at the lowest cursor as retained
    Retention,         \* workload: the leader's retention pass trims the log
    Watching,          \* workload: the watchers poll (FALSE: no watcher connects)
    Mutant             \* "none" in the baselines, a mutant name in mutants/*.cfg

ASSUME RetryLimit >= 1 /\ Poison \in 0..NumEvents /\ NoLeader \notin Machines
ASSUME Retention \in BOOLEAN /\ Watching \in BOOLEAN

Events == 1..NumEvents
Ids == 1..(NumEvents * (RetryLimit + 1))   \* the event id a delivery carries (see IDM012_StableEventId)

VARIABLES
    \* committed state (state.db), changed only by apply
    leader,     \* the Raft leader, or NoLeader during an election
    nEvents,    \* events 1..nEvents are committed (table `event`)
    first,      \* the oldest kept event: 1..first-1 are trimmed
    cursor,     \* webhook -> committed cursor (table `webhook_cursor`)
    dead,       \* webhook -> dead letters <<event, failed attempts>>, committed with the cursor
    \* the proposal channel: AckWebhook entries not yet applied
    props,
    \* volatile state of each machine's delivery worker
    believes,   \* the machine thinks it leads
    next,       \* machine -> webhook -> the next event it delivers
    inflight,   \* machine -> webhook -> its AckWebhook for next-1 awaits commit
    tries,      \* machine -> webhook -> failed attempts on event `next`
    \* receivers and watchers
    up,         \* webhook -> its receiver is up
    receiptOrder, \* ordered accepted deliveries (only tracked by the delivery witness)
    recv,       \* webhook -> deliveries the receiver accepted: <<seq, id>>
    wcur,       \* watcher -> the last event it got (its cursor)
    werr,       \* watcher -> it was answered not_found
    wseen,      \* watcher -> every event it got (ghost)
    \* fault counters
    crashes, deposed, downs, lostAcks,
    resendDue, resent

committedVars == <<leader, nEvents, first, cursor, dead>>
workerVars == <<believes, next, inflight, tries>>
clientVars == <<up, recv, receiptOrder, wcur, werr, wseen>>
faultVars == <<crashes, deposed, downs, lostAcks, resendDue, resent>>
vars == <<committedVars, props, workerVars, clientVars, faultVars>>

\* t = 0: the receiver accepted c; t > 0: c is dead-lettered after t failed attempts
Ack == [h : Webhooks, c : Events, t : 0..RetryLimit]

Max(a, b) == IF a >= b THEN a ELSE b
Min(a, b) == IF a <= b THEN a ELSE b
MinCursor == CHOOSE c \in {cursor[h] : h \in Webhooks} :
                 \A h \in Webhooks : c <= cursor[h]

TypeOK ==
    /\ leader \in Machines \cup {NoLeader}
    /\ nEvents \in 0..NumEvents
    /\ first \in 1..NumEvents + 1
    /\ cursor \in [Webhooks -> 0..NumEvents]
    /\ dead \in [Webhooks -> SUBSET (Events \X (1..RetryLimit))]
    /\ props \subseteq Ack
    /\ believes \in [Machines -> BOOLEAN]
    /\ next \in [Machines -> [Webhooks -> 1..NumEvents + 1]]
    /\ inflight \in [Machines -> [Webhooks -> BOOLEAN]]
    /\ tries \in [Machines -> [Webhooks -> 0..RetryLimit]]
    /\ up \in [Webhooks -> BOOLEAN]
    /\ receiptOrder \in [Webhooks -> Seq(Ids)]
    /\ recv \in [Webhooks -> SUBSET (Events \X Ids)]
    /\ wcur \in [Watchers -> 0..NumEvents]
    /\ werr \in [Watchers -> BOOLEAN]
    /\ wseen \in [Watchers -> SUBSET Events]
    /\ resendDue \subseteq (Webhooks \X Events)
    /\ resent \subseteq (Webhooks \X Events)
    /\ crashes \in 0..MaxLeaderCrashes
    /\ deposed \in 0..MaxDeposed
    /\ downs \in 0..MaxReceiverDown
    /\ lostAcks \in 0..MaxLostAcks

IdleWorker == [h \in Webhooks |-> 1]

Init ==
    /\ leader = NoLeader
    /\ nEvents = NumEvents
    /\ first = 1
    /\ cursor = [h \in Webhooks |-> 0]
    /\ dead = [h \in Webhooks |-> {}]
    /\ props = {}
    /\ believes = [m \in Machines |-> FALSE]
    /\ next = [m \in Machines |-> IdleWorker]
    /\ inflight = [m \in Machines |-> [h \in Webhooks |-> FALSE]]
    /\ tries = [m \in Machines |-> [h \in Webhooks |-> 0]]
    /\ up = [h \in Webhooks |-> TRUE]
    /\ receiptOrder = [h \in Webhooks |-> <<>>]
    /\ recv = [h \in Webhooks |-> {}]
    /\ wcur = [w \in Watchers |-> 0]
    /\ werr = [w \in Watchers |-> FALSE]
    /\ wseen = [w \in Watchers |-> {}]
    /\ resendDue = {} /\ resent = {}
    /\ crashes = 0 /\ deposed = 0 /\ downs = 0 /\ lostAcks = 0

ResetWorker(m) ==
    /\ believes' = [believes EXCEPT ![m] = FALSE]
    /\ next' = [next EXCEPT ![m] = IdleWorker]
    /\ inflight' = [inflight EXCEPT ![m] = [h \in Webhooks |-> FALSE]]
    /\ tries' = [tries EXCEPT ![m] = [h \in Webhooks |-> 0]]

-----------------------------------------------------------------------------
(* Leadership (OpenRaft, abstracted). The election timer elects a leader; *)
(* the leader may crash, or be deposed without noticing, which lets two   *)
(* machines deliver at once (W04). Uncommitted proposals may be lost.     *)

\* The election timer fires and m wins. Its delivery worker starts from the
\* committed cursors (plan: "one committed cursor ... the leader delivers it").
Elect(m) ==
    /\ leader = NoLeader
    /\ leader' = m
    /\ believes' = [believes EXCEPT ![m] = TRUE]
    /\ next' = [next EXCEPT ![m] = [h \in Webhooks |-> IF Mutant = "resume_from_sent" /\ \E e \in Events : <<h,e>> \in resendDue THEN cursor[h] + 2 ELSE cursor[h] + 1]]
    /\ inflight' = [inflight EXCEPT ![m] = [h \in Webhooks |-> FALSE]]
    /\ tries' = [tries EXCEPT ![m] = [h \in Webhooks |-> 0]]
    /\ UNCHANGED <<nEvents, first, cursor, dead, props, clientVars, faultVars>>

\* Fault: the leader crashes; its volatile state is gone. Its uncommitted
\* AckWebhook entries are kept or lost.
LeaderCrash ==
    /\ leader # NoLeader
    /\ crashes < MaxLeaderCrashes
    /\ crashes' = crashes + 1
    /\ leader' = NoLeader
    /\ ResetWorker(leader)
    /\ \E drop \in BOOLEAN :
        /\ props' = IF drop THEN {} ELSE props
        /\ resendDue' = resendDue \cup
             {<<h,cursor[h]+1>> : h \in {k \in Webhooks :
                cursor[k] < nEvents /\ \E i \in Ids : <<cursor[k]+1,i>> \in recv[k]}}
    /\ UNCHANGED <<nEvents, first, cursor, dead, clientVars, deposed, downs, lostAcks, resent>>

\* Fault: the leader is deposed and keeps delivering from its stale state.
LeaderDeposed ==
    /\ leader # NoLeader
    /\ deposed < MaxDeposed
    /\ deposed' = deposed + 1
    /\ leader' = NoLeader
    /\ \E drop \in BOOLEAN : props' = IF drop THEN {} ELSE props
    /\ UNCHANGED <<nEvents, first, cursor, dead, workerVars, clientVars,
                   crashes, downs, lostAcks, resendDue, resent>>

\* The deposed leader notices (heartbeat timeout) and stops its worker.
NoticeDeposed(m) ==
    /\ believes[m]
    /\ leader # m
    /\ ResetWorker(m)
    /\ UNCHANGED <<committedVars, props, clientVars, faultVars>>

-----------------------------------------------------------------------------
(* The event log and the leader-stamped trim.                            *)
(* Rule: "trimmed ... never past the lowest webhook cursor" (W06, G16).   *)
(* Abstraction (second pass, for the liveness run's size): the events are *)
(* committed (AppendEvent) before the run starts, so nEvents stays at     *)
(* NumEvents. Delivery, trim and watch read only committed events, so no  *)
(* property depends on when an append interleaves with them.              *)

\* The highest event a trim may remove, as apply re-checks it.
TrimBound ==
    IF Mutant = "trim_to_acknowledged_webhook"
    THEN CHOOSE c \in {cursor[h] : h \in Webhooks} : \A h \in Webhooks : c >= cursor[h]
    ELSE IF Mutant = "trim_past_webhook" THEN nEvents
    ELSE IF KeepBoundary THEN Max(0, MinCursor - 1) ELSE Min(MinCursor, nEvents)

\* The leader's retention pass commits a trim; apply removes 1..upto.
TrimLog ==
    /\ Retention /\ Mutant # "retention_never_trims"
    /\ leader # NoLeader
    /\ \E upto \in first..TrimBound : first' = upto + 1
    /\ UNCHANGED <<leader, nEvents, cursor, dead, props, workerVars, clientVars, faultVars>>

-----------------------------------------------------------------------------
(* Delivery by the leader's worker (G16, W02-W05). Stop and wait: the     *)
(* worker proposes AckWebhook for an event (accepted, or dead-lettered    *)
(* after RetryLimit failed attempts) and moves to the next event only     *)
(* once the committed cursor covers it. It reads the committed cursor and *)
(* the kept log, so it never resends what another leader acked.           *)

Max3(a, b, c) == Max(a, Max(b, c))
Target(m, h) == Max3(next[m][h], cursor[h] + 1, first)
\* failed attempts on the target event so far
Tried(m, h) == IF Target(m, h) = next[m][h] THEN tries[m][h] ELSE 0
\* the id a delivery carries
DeliveryId(m, h) == IF Mutant = "id_per_attempt" THEN Target(m,h) + Tried(m,h) * NumEvents ELSE Target(m,h)
\* dead-letter after this many failed attempts
DeadLetterAt(t) ==
    CASE Mutant = "retry_forever"      -> FALSE
      [] Mutant = "dead_letter_early" -> t >= 1
      [] OTHER                        -> t >= RetryLimit

CanSend(m, h) ==
    /\ believes[m]
    /\ ~inflight[m][h] \/ cursor[h] >= next[m][h] - 1
    /\ Target(m, h) <= nEvents
    /\ ~ReplayBarrier \/ Mutant = "resume_from_sent" \/
          \A e \in 1..(Target(m,h)-1) : <<h,e>> \notin resendDue \/ <<h,e>> \in resent
    /\ Mutant # "no_retry_after_failure" \/ Tried(m, h) = 0

\* The receiver answered 2xx and the worker saw it.
Accepted(m, h, e) ==
    /\ props' = props \cup {[h |-> h, c |-> e, t |-> 0]}
    /\ next' = [next EXCEPT ![m][h] = e + 1]
    /\ inflight' = [inflight EXCEPT ![m][h] = TRUE]
    /\ tries' = [tries EXCEPT ![m][h] = 0]

\* The worker saw a failure: back off and retry, or dead-letter.
Failed(m, h, e) ==
    LET t == Tried(m, h) + 1 IN
    /\ IF DeadLetterAt(t)
       THEN /\ props' = props \cup {[h |-> h, c |-> e, t |-> Min(t, RetryLimit)]}
            /\ next' = [next EXCEPT ![m][h] = e + 1]
            /\ inflight' = [inflight EXCEPT ![m][h] = TRUE]
            /\ tries' = [tries EXCEPT ![m][h] = 0]
       ELSE /\ props' = props
            /\ next' = [next EXCEPT ![m][h] =
                          IF Mutant = "advance_on_failure" THEN e + 1 ELSE e]
            /\ inflight' = [inflight EXCEPT ![m][h] = FALSE]
            /\ tries' = [tries EXCEPT ![m][h] = Min(t, RetryLimit)]

\* One delivery attempt (delivery worker, after its backoff timer). The
\* receiver accepts unless it is down or the event is the poison one.
SendDelivery(m, h) ==
    LET e == Target(m, h) IN
    /\ CanSend(m, h)
    /\ IF e = OmittedEvent
       THEN /\ UNCHANGED <<recv, receiptOrder>>
            /\ Accepted(m, h, e)
       ELSE IF up[h] /\ e # Poison
            THEN /\ recv' = [recv EXCEPT ![h] = @ \cup {<<e, DeliveryId(m, h)>>}]
                 /\ receiptOrder' = IF TrackReceipts
                                    THEN [receiptOrder EXCEPT ![h] = Append(@, DeliveryId(m, h))]
                                    ELSE receiptOrder
                 /\ Accepted(m, h, e)
            ELSE /\ UNCHANGED <<recv, receiptOrder>>
                 /\ Failed(m, h, e)
    /\ resent' = IF m = leader /\ <<h,e>> \in resendDue /\ up[h] /\ e # Poison /\ e # OmittedEvent
                 THEN resent \cup {<<h,e>>} ELSE resent
    /\ UNCHANGED <<committedVars, believes, up, wcur, werr, wseen, crashes, deposed, downs, lostAcks, resendDue>>

\* Fault: the receiver accepted but the answer was lost (timeout).
SendLostAck(m, h) ==
    LET e == Target(m, h) IN
    /\ CanSend(m, h)
    /\ up[h] /\ e # Poison /\ e # OmittedEvent
    /\ lostAcks < MaxLostAcks
    /\ lostAcks' = lostAcks + 1
    /\ recv' = [recv EXCEPT ![h] = @ \cup {<<e, DeliveryId(m, h)>>}]
    /\ receiptOrder' = IF TrackReceipts
                       THEN [receiptOrder EXCEPT ![h] = Append(@, DeliveryId(m, h))]
                       ELSE receiptOrder
    /\ resent' = IF m = leader /\ <<h,e>> \in resendDue THEN resent \cup {<<h,e>>} ELSE resent
    /\ Failed(m, h, e)
    /\ UNCHANGED <<committedVars, believes, up, wcur, werr, wseen, crashes, deposed, downs, resendDue>>

\* apply(AckWebhook): the cursor only moves forward; a dead letter is
\* committed in the same entry as the cursor that passes it.
ApplyAck(p) ==
    /\ leader # NoLeader
    /\ ~ReplayBarrier \/ <<p.h,p.c>> \notin resendDue \/ <<p.h,p.c>> \in resent
    /\ props' = props \ {p}
    /\ cursor' = [cursor EXCEPT ![p.h] =
                    IF Mutant = "ack_overwrites" THEN p.c ELSE Max(@, p.c)]
    /\ dead' = IF p.t > 0 /\ Mutant # "prefix_dead_letter_local"
               THEN [dead EXCEPT ![p.h] = @ \cup {<<p.c, p.t>>}]
               ELSE dead
    /\ UNCHANGED <<leader, nEvents, first, workerVars, clientVars, faultVars>>

-----------------------------------------------------------------------------
(* Receivers (faults: down, refusing) and watchers (W06).                 *)

ReceiverDown(h) ==
    /\ up[h]
    /\ downs < MaxReceiverDown
    /\ downs' = downs + 1
    /\ up' = [up EXCEPT ![h] = FALSE]
    /\ UNCHANGED <<committedVars, props, workerVars, recv, receiptOrder, wcur, werr, wseen,
                   crashes, deposed, lostAcks, resendDue, resent>>

\* The receiver comes back. Healing: no fairness.
ReceiverUp(h) ==
    /\ ~up[h]
    /\ up' = [up EXCEPT ![h] = TRUE]
    /\ UNCHANGED <<committedVars, props, workerVars, recv, receiptOrder, wcur, werr, wseen, faultVars>>

\* GET /v1/events?cursor=: any voter serves the event after the watcher's
\* cursor from committed state. A cursor older than the kept log is
\* answered not_found (rule "Events and webhooks"), never a gap. Each poll
\* or reconnect is this handler; the client chooses when: no fairness.
ServeWatch(w) ==
    /\ Watching
    /\ ~werr[w]
    /\ wcur[w] < nEvents
    /\ IF wcur[w] + 1 >= first
       THEN /\ wcur' = [wcur EXCEPT ![w] = @ + 1]
            /\ wseen' = [wseen EXCEPT ![w] = @ \cup {wcur[w] + 1}]
            /\ werr' = werr
       ELSE IF Mutant = "resume_from_oldest"
            THEN /\ wcur' = [wcur EXCEPT ![w] = first]
                 /\ wseen' = [wseen EXCEPT ![w] = @ \cup {first}]
                 /\ werr' = werr
            ELSE /\ werr' = [werr EXCEPT ![w] = TRUE]
                 /\ UNCHANGED <<wcur, wseen>>
    /\ UNCHANGED <<committedVars, props, workerVars, up, recv, receiptOrder, faultVars>>

\* Every event is committed and every cursor has passed it: the run is over
\* (explicit terminal stuttering, so deadlock checking stays on).
Done ==
    /\ nEvents = NumEvents
    /\ \A h \in Webhooks : cursor[h] = NumEvents
    /\ UNCHANGED vars

\* A polling worker can wait when no send or eligible acknowledgement is ready.
WaitForAckOrDelivery ==
    /\ leader # NoLeader
    /\ \A m \in Machines, h \in Webhooks : ~CanSend(m,h)
    /\ \A p \in props : ReplayBarrier /\ <<p.h,p.c>> \in resendDue /\ <<p.h,p.c>> \notin resent
    /\ UNCHANGED vars

Next ==
    \/ \E m \in Machines : Elect(m) \/ NoticeDeposed(m)
    \/ LeaderCrash \/ LeaderDeposed
    \/ TrimLog
    \/ \E m \in Machines, h \in Webhooks : SendDelivery(m, h) \/ SendLostAck(m, h)
    \/ \E p \in props : ApplyAck(p)
    \/ \E h \in Webhooks : ReceiverDown(h) \/ ReceiverUp(h)
    \/ \E w \in Watchers : ServeWatch(w)
    \/ Done
    \/ WaitForAckOrDelivery

Spec == Init /\ [][Next]_vars

\* The current leader's delivery worker on webhook h.
DeliverByLeader(h) == leader # NoLeader /\ SendDelivery(leader, h)

\* Fairness, weak only, one mechanism per conjunct (plan, liveness table, W02 and W05):
Fairness ==
    \* the delivery worker and its backoff timer: an attempt by the leader
    /\ \A h \in Webhooks : WF_vars(DeliverByLeader(h))
    \* the cursor commit: OpenRaft commits a proposed AckWebhook
    /\ WF_vars(\E p \in props : ApplyAck(p))
    \* the election timer
    /\ WF_vars(\E m \in Machines : Elect(m))

LiveSpec == Spec /\ Fairness
RetentionLiveSpec == LiveSpec /\ WF_vars(TrimLog)

-----------------------------------------------------------------------------
(* Properties: the register rows W01-W06.                                 *)

AcceptedBy(h, e) == \E i \in Ids : <<e, i>> \in recv[h]
Resolved(h, e) == e = OmittedEvent \/ AcceptedBy(h, e) \/ \E d \in dead[h] : d[1] = e

\* W01 (witness): every event is committed, accepted and passed by the cursor.
SubscribedInOrder == SelectSeq([i \in Events |-> i], LAMBDA e : e # OmittedEvent)
Delivered ==
    /\ TrackReceipts
    /\ nEvents = NumEvents
    /\ \A h \in Webhooks :
          /\ cursor[h] = NumEvents
          /\ receiptOrder[h] = SubscribedInOrder
          /\ \A e \in Events \ {OmittedEvent} : AcceptedBy(h, e)
NotDelivered == ~Delivered

\* W03: the committed cursor never passes an event the receiver did not
\* accept and that was not dead-lettered (G16).
CursorNeverSkips ==
    \A h \in Webhooks : \A e \in 1..cursor[h] : Resolved(h, e)

\* W03: a redelivery carries the same event id as the first delivery.
IDM012_StableEventId ==
    \A h \in Webhooks : \A d1, d2 \in recv[h] : (d1[1] = d2[1]) <=> (d1[2] = d2[2])

\* W04: two leaders delivering at once never move a cursor backwards.
CON021_CursorMonotonic ==
    [][\A h \in Webhooks :
        /\ cursor'[h] >= cursor[h]
        /\ dead[h] \subseteq dead'[h]
        /\ \A e \in 1..cursor'[h] :
             e = OmittedEvent \/ (\E i \in Ids : <<e,i>> \in recv'[h]) \/ (\E d \in dead'[h] : d[1] = e)]_vars

\* W05: an event the receiver never accepts is recorded as a dead letter, and
\* only after its full retry budget of failed attempts.
DeadLetterRecorded ==
    \A h \in Webhooks : \A d \in dead[h] : d[2] >= RetryLimit

\* W06: a watcher gets every event after its cursor, in order, or an
\* explicit not_found; never a silent gap.
REC023_WatchNoGap == \A w \in Watchers : wseen[w] = 1..wcur[w]

\* W02 (G16): a committed event is accepted at least once or dead-lettered,
\* while its receiver is up (Healthy). Leader changes, lost answers and
\* outages delay it; the budgets are finite.
FT033_EveryEventDelivered ==
    \A h \in Webhooks, e \in Events :
        (e <= nEvents /\ up[h]) ~> (Resolved(h, e) \/ ~up[h])

\* W05: when the receiver never accepts the poison event, the events after
\* it are still resolved (accepted, or dead-lettered by an outage).
FT034_LaterEventsEventuallyDelivered ==
    \A h \in Webhooks, e \in Events :
        (Poison > 0 /\ e > Poison /\ e <= nEvents /\ up[h]) ~> (Resolved(h, e) \/ ~up[h])

RES020_RetainedForAllSubscribers == first <= Max(1, MinCursor)

\* If a successful, uncommitted send was lost at crash, the receiver observes another send.
REC024_ResendAfterCrashBeforeAck ==
    \A h \in Webhooks, e \in Events :
        (<<h,e>> \in resendDue /\ up[h]) ~> (<<h,e>> \in resent \/ ~up[h])

ConcurrentReplay ==
    /\ crashes > 0 /\ lostAcks > 0 /\ Cardinality(Webhooks) = 2
    /\ \A h \in Webhooks : <<h,1>> \in resendDue \cap resent /\ cursor[h] = nEvents
NotConcurrentReplay == ~ConcurrentReplay

QuietTailRemoved == (\A h \in Webhooks : cursor[h] = nEvents) ~> (first = nEvents + 1)

BothSubscribersProtected ==
    /\ Cardinality(Webhooks) = 2
    /\ \E h,g \in Webhooks : h # g /\ ~up[g] /\ cursor[h] > cursor[g]
    /\ first <= Max(1,MinCursor) /\ MinCursor = 0 /\ deposed > 0
NotBothSubscribersProtected == ~BothSubscribersProtected
=============================================================================
