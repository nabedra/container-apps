---------------------------- MODULE AdminKeysetWalk ---------------------------
EXTENDS Integers, Sequences

CONSTANTS Nodes, Clients, PageCap, InsertBudget, DeleteBudget, ReplyLossBudget, Mutant

VARIABLES rows, inserts, deletes, dropped, walk

vars == <<rows, inserts, deletes, dropped, walk>>
Ranks == <<1, 2, 3, 4, 5, 6, 7>>
Keys == 1..Len(Ranks)
Limits == {1, 2, PageCap + 1}
InitialRows == {2, 3, 5, 7}
EmptyWalk == [phase |-> "new", owner |-> 0, node |-> 0, stable |-> {},
              seen |-> <<>>, frontier |-> 0, lastLimit |-> 0, lastCount |-> 0,
              writes |-> {}, switched |-> FALSE]

Init ==
    /\ rows = InitialRows /\ inserts = 0 /\ deletes = 0 /\ dropped = 0
    /\ walk = EmptyWalk

ReadPage(prior, owner, node, requested) ==
    LET present == SelectSeq(Ranks, LAMBDA key: key \in rows)
        after == IF Mutant = "numeric_offset"
                 THEN SubSeq(present, 1 + Len(prior.seen), Len(present))
                 ELSE SelectSeq(present, LAMBDA key: key > prior.frontier)
        limit == IF requested > PageCap THEN PageCap ELSE requested
        count == IF limit < Len(after) THEN limit ELSE Len(after)
        batch == SubSeq(after, 1, count)
    IN [phase |-> IF count < Len(after) THEN "more" ELSE "done", owner |-> owner, node |-> node,
        stable |-> IF prior.phase = "new" THEN rows ELSE prior.stable,
        seen |-> prior.seen \o batch, frontier |-> IF count = 0 THEN prior.frontier ELSE batch[count],
        lastLimit |-> requested, lastCount |-> count, writes |-> prior.writes,
        switched |-> prior.switched \/ (prior.node # 0 /\ prior.node # node)]

ListFirstPage(client, node, requested) ==
    /\ walk.phase = "new" /\ walk' = ReadPage(walk, client, node, requested)
    /\ UNCHANGED <<rows, inserts, deletes, dropped>>

ListContinue(node, requested) ==
    /\ walk.phase = "more" /\ walk' = ReadPage(walk, walk.owner, node, requested)
    /\ UNCHANGED <<rows, inserts, deletes, dropped>>

CreateResource(client, key) ==
    /\ walk.phase # "done" /\ inserts < InsertBudget /\ key \notin rows
    /\ rows' = rows \cup {key} /\ inserts' = inserts + 1
    /\ walk' = IF walk.phase = "more" THEN [walk EXCEPT !.writes = @ \cup {client}] ELSE walk
    /\ UNCHANGED <<deletes, dropped>>

DeleteResource(client, key) ==
    /\ walk.phase # "done" /\ deletes < DeleteBudget /\ key \in rows
    /\ rows' = rows \ {key} /\ deletes' = deletes + 1
    /\ walk' = IF walk.phase = "more"
               THEN [walk EXCEPT !.stable = @ \ {key}, !.writes = @ \cup {client}] ELSE walk
    /\ UNCHANGED <<inserts, dropped>>

LoseListReply ==
    /\ walk.phase = "more" /\ dropped < ReplyLossBudget /\ dropped' = dropped + 1
    /\ UNCHANGED <<rows, walk, inserts, deletes>>

Next ==
    \/ \E client \in Clients, node \in Nodes, limit \in Limits : ListFirstPage(client, node, limit)
    \/ \E node \in Nodes, limit \in Limits : ListContinue(node, limit)
    \/ \E client \in Clients, key \in Keys : CreateResource(client, key)
    \/ \E client \in Clients, key \in Keys : DeleteResource(client, key)
    \/ LoseListReply

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ rows \subseteq Keys /\ inserts \in 0..InsertBudget /\ deletes \in 0..DeleteBudget
    /\ dropped \in 0..ReplyLossBudget
    /\ walk \in [phase : {"new", "more", "done"}, owner : Clients \cup {0}, node : Nodes \cup {0},
                 stable : SUBSET Keys, seen : Seq(Keys), frontier : 0..Len(Ranks),
                 lastLimit : Limits \cup {0}, lastCount : 0..Len(Ranks), writes : SUBSET Clients,
                 switched : BOOLEAN]

SeenKeys == {walk.seen[i] : i \in 1..Len(walk.seen)}

SCA008_KeysetWalkSurvivesMutation ==
    walk.phase # "new" =>
        /\ walk.lastCount <= PageCap /\ walk.lastCount <= walk.lastLimit
        /\ walk.seen = SelectSeq(Ranks, LAMBDA key: key \in SeenKeys)
        /\ {key \in walk.stable : walk.phase = "done" \/ key <= walk.frontier} \subseteq SeenKeys

CrossingMutations ==
    /\ walk.phase = "done" /\ walk.switched /\ inserts > 0 /\ deletes > 0
    /\ 1 \in rows /\ 2 \notin rows /\ 2 \in SeenKeys
    /\ walk.writes \ {walk.owner} # {}
RecreatedKey ==
    /\ walk.phase = "done" /\ inserts > 0 /\ deletes > 0 /\ dropped > 0
    /\ rows = InitialRows /\ 2 \in SeenKeys /\ 2 \notin walk.stable

NotCrossingMutations == ~CrossingMutations
NotRecreatedKey == ~RecreatedKey

=============================================================================
