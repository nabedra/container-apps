---------------------------- MODULE AdminListWalk -----------------------------
EXTENDS Integers, Sequences

CONSTANTS Nodes, Clients, DefaultLimit, PageCap, PendingBudget, ReplyLossBudget, Mutant

VARIABLES pendingChanges, dropped, walks

vars == <<pendingChanges, dropped, walks>>
Kinds == {"state", "instances", "machines"}
Keys == <<1, 2, 3, 4>>
KeySet == 1..Len(Keys)
RequestedLimits == {0, 1, 2, PageCap + 1}
EffectiveLimit(requested) ==
    IF requested = 0 THEN DefaultLimit ELSE IF requested > PageCap THEN PageCap ELSE requested

Blank == [phase |-> "new", kind |-> "state", node |-> 0, frontier |-> 0, seen |-> <<>>,
          lastLimit |-> 0, lastSize |-> 0, switched |-> FALSE, resized |-> FALSE,
          beganWithPending |-> FALSE, sawAllocation |-> FALSE]

Init ==
    /\ pendingChanges = 0 /\ dropped = 0
    /\ walks = [client \in Clients |-> Blank]

\* The first two ranks represent distinct generations of the same ordinal.
\* Rank 3 is the desired ordinal whose pending row becomes allocated at the same generation.
WindowKeys(kind, anchor) ==
    LET ordered == IF kind = "instances" /\ pendingChanges = 0 /\ Mutant = "pending_last"
                   THEN <<1, 2, 4, 3>> ELSE Keys
    IN SelectSeq(ordered, LAMBDA key:
              key > anchor /\ (kind # "machines" \/ Mutant = "post_page_filter" \/ key # 1))

ReadList(prior, node, kind, requested) ==
    LET remaining == WindowKeys(kind, prior.frontier)
        effective == EffectiveLimit(requested)
        limit == IF (kind = "instances" /\ Mutant = "ignore_instance_limit") \/
                       (requested > PageCap /\ Mutant = "no_page_cap")
                 THEN Len(remaining) ELSE effective
        count == IF limit < Len(remaining) THEN limit ELSE Len(remaining)
        selected == SubSeq(remaining, 1, count)
        rows == IF kind = "machines" /\ Mutant = "post_page_filter"
                THEN SelectSeq(selected, LAMBDA key: key # 1) ELSE selected
        next == IF count > 0 /\ (count < Len(remaining) \/ Mutant = "token_on_last_page")
                THEN selected[count] ELSE 0
    IN [phase |-> IF next = 0 THEN "done" ELSE "more", kind |-> kind, node |-> node,
        frontier |-> next, seen |-> prior.seen \o rows, lastLimit |-> requested,
        lastSize |-> Len(rows), switched |-> prior.switched \/ (prior.node # 0 /\ prior.node # node),
        resized |-> prior.resized \/ (prior.node # 0 /\ prior.lastLimit # requested),
        beganWithPending |-> prior.beganWithPending \/ (prior.phase = "new" /\ kind = "instances" /\ pendingChanges = 0),
        sawAllocation |-> prior.beganWithPending /\ pendingChanges > 0]

ListFirstPage(client, node, kind, requested) ==
    /\ walks[client].phase = "new"
    /\ walks' = [walks EXCEPT ![client] = ReadList(@, node, kind, requested)]
    /\ UNCHANGED <<pendingChanges, dropped>>

ListContinue(client, node, requested) ==
    /\ walks[client].phase = "more"
    /\ walks' = [walks EXCEPT ![client] = ReadList(@, node, @.kind, requested)]
    /\ UNCHANGED <<pendingChanges, dropped>>

ApplyPendingAllocation ==
    /\ pendingChanges < PendingBudget
    /\ pendingChanges' = pendingChanges + 1
    /\ UNCHANGED <<walks, dropped>>

LoseListReply ==
    /\ \E client \in Clients : walks[client].phase = "more"
    /\ dropped < ReplyLossBudget /\ dropped' = dropped + 1
    /\ UNCHANGED <<walks, pendingChanges>>

Next ==
    \/ \E client \in Clients, node \in Nodes, kind \in Kinds, limit \in RequestedLimits :
        ListFirstPage(client, node, kind, limit)
    \/ \E client \in Clients, node \in Nodes, limit \in RequestedLimits :
        ListContinue(client, node, limit)
    \/ ApplyPendingAllocation
    \/ LoseListReply

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ pendingChanges \in 0..PendingBudget /\ dropped \in 0..ReplyLossBudget
    /\ walks \in [Clients -> [phase : {"new", "more", "done"}, kind : Kinds, node : Nodes \cup {0},
                 frontier : KeySet \cup {0}, seen : Seq(KeySet), lastLimit : RequestedLimits,
                 lastSize : 0..Len(Keys), switched : BOOLEAN, resized : BOOLEAN,
                 beganWithPending : BOOLEAN, sawAllocation : BOOLEAN]]

ListInvariant(walk) ==
    LET expected == IF walk.kind = "machines" THEN <<2, 3, 4>> ELSE <<1, 2, 3, 4>>
        limit == EffectiveLimit(walk.lastLimit)
        count == Len(walk.seen)
        lastKey == IF count = 0 THEN 0 ELSE walk.seen[count]
    IN walk.phase # "new" =>
        /\ walk.lastSize <= limit
        /\ count <= Len(expected)
        /\ walk.seen = SubSeq(expected, 1, IF count < Len(expected) THEN count ELSE Len(expected))
        /\ IF walk.phase = "done" THEN walk.seen = expected /\ walk.frontier = 0
           ELSE /\ count < Len(expected) /\ walk.lastSize = limit
                /\ walk.frontier = lastKey

COR021_PageWalkCompletesOnce == \A client \in Clients : ListInvariant(walks[client])

CrossVoterResize == \E client \in Clients :
    /\ walks[client].phase = "done" /\ walks[client].resized /\ walks[client].switched
    /\ dropped > 0
PendingAcrossPages == \E client \in Clients :
    /\ walks[client].kind = "instances" /\ walks[client].phase = "done"
    /\ walks[client].switched /\ walks[client].sawAllocation
ConcurrentWalks == \A client \in Clients : walks[client].phase = "more"

NotCrossVoterResize == ~CrossVoterResize
NotPendingAcrossPages == ~PendingAcrossPages
NotConcurrentWalks == ~ConcurrentWalks

=============================================================================
