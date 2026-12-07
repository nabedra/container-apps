---------------------------- MODULE AdminEventWalk ----------------------------
EXTENDS AdminEventPage

CONSTANTS Nodes, Clients, TrimBudget, ReplyLossBudget, ScanBudget, Mutant

VARIABLES floor, trims, dropped, walk

vars == <<floor, trims, dropped, walk>>
Statuses == {"idle", "more", "done", "gap"}
Shapes == {"idle", "sparse", "buffered", "full_tail", "other"}
EmptyWalk == [status |-> "idle", client |-> 0, node |-> 0, from |-> 0,
              requestAnchor |-> 0, responseFloor |-> 1, frontier |-> 0,
              seen |-> <<>>, filter |-> "all", shape |-> "idle", switched |-> FALSE]

Init == /\ floor = 1 /\ trims = 0 /\ dropped = 0 /\ walk = EmptyWalk

ReadEvents(client, node, from, anchor, filter, limit, prior) ==
    LET changed == prior.node # 0 /\ prior.node # node
        page == ReadEventPage(anchor, floor, limit, filter, ScanBudget, Mutant)
        shape == CASE Len(page.rows) = 0 /\ page.token > 0 -> "sparse"
                    [] page.buffered > Len(page.rows) -> "buffered"
                    [] Len(page.rows) = limit /\ page.token = 0 -> "full_tail"
                    [] OTHER -> "other"
        gap == StaleExplicit(anchor, floor) /\ Mutant # "ignore_trim_floor"
    IN [status |-> IF gap THEN "gap" ELSE IF page.token = 0 THEN "done" ELSE "more",
        client |-> client, node |-> node, from |-> from, requestAnchor |-> anchor,
        responseFloor |-> floor, frontier |-> IF gap THEN anchor ELSE page.token,
        seen |-> IF gap THEN prior.seen ELSE prior.seen \o page.rows,
        filter |-> filter, shape |-> IF gap THEN "other" ELSE shape,
        switched |-> prior.switched \/ changed]

ListEventsFirstPage(client, node, from, filter, limit) ==
    /\ walk.status = "idle"
    /\ walk' = ReadEvents(client, node, from, from, filter, limit, EmptyWalk)
    /\ UNCHANGED <<floor, trims, dropped>>

ListEventsContinue(client, node, limit) ==
    /\ walk.status = "more"
    /\ walk' = ReadEvents(client, node, walk.from, walk.frontier, walk.filter, limit, walk)
    /\ UNCHANGED <<floor, trims, dropped>>

TrimEvents(lower) ==
    /\ walk.status \in {"idle", "more"} /\ trims < TrimBudget /\ lower > floor
    /\ floor' = lower /\ trims' = trims + 1
    /\ UNCHANGED <<walk, dropped>>

LosePageReply ==
    /\ walk.status = "more" /\ dropped < ReplyLossBudget
    /\ dropped' = dropped + 1
    /\ UNCHANGED <<floor, trims, walk>>

Next ==
    \/ \E client \in Clients, node \in Nodes, from \in 0..EventHead,
          filter \in EventFilters, limit \in {1, 2} : ListEventsFirstPage(client, node, from, filter, limit)
    \/ \E client \in Clients, node \in Nodes, limit \in {1, 2} : ListEventsContinue(client, node, limit)
    \/ \E lower \in 2..5 : TrimEvents(lower)
    \/ LosePageReply

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ floor \in 1..5 /\ trims \in 0..TrimBudget /\ dropped \in 0..ReplyLossBudget
    /\ walk \in [status : Statuses, client : Clients \cup {0}, node : Nodes \cup {0},
                 from : 0..EventHead, requestAnchor : 0..EventHead, responseFloor : 1..5,
                 frontier : 0..EventHead, seen : Seq(1..EventHead),
                 filter : EventFilters, shape : Shapes, switched : BOOLEAN]

SeenRows == {walk.seen[i] : i \in 1..Len(walk.seen)}
ExpectedThrough(end) == SelectSeq(EventRows, LAMBDA row:
    /\ row > walk.from /\ row >= walk.responseFloor /\ row <= end
    /\ walk.filter = "all" \/ row \in {3, 5, 6})

COR106_FilteredEventWalkPreservesSequence ==
    walk.status # "idle" =>
        /\ walk.seen = SelectSeq(EventRows, LAMBDA row: row \in SeenRows)
        /\ (walk.status = "gap") = (walk.requestAnchor > 0 /\ walk.requestAnchor + 1 < walk.responseFloor)
        /\ walk.status = "more" => walk.frontier > walk.requestAnchor
        /\ walk.status \in {"more", "done"} =>
            SelectSeq(walk.seen, LAMBDA row: row >= walk.responseFloor) =
                ExpectedThrough(IF walk.status = "done" THEN EventHead ELSE walk.frontier)

SparsePage == walk.shape = "sparse" /\ walk.filter = "selected" /\ Len(walk.seen) = 0
BufferedPage == walk.shape = "buffered" /\ walk.filter = "selected" /\ walk.frontier = 5
FullTail == walk.shape = "full_tail" /\ walk.filter = "selected" /\ walk.seen = <<3, 5, 6>>
TrimGap == walk.status = "gap" /\ Len(walk.seen) > 0
RetryChangesIngress ==
    /\ dropped > 0 /\ walk.switched /\ walk.status = "done"
    /\ walk.seen = <<3, 5, 6>>

NotSparsePage == ~SparsePage
NotBufferedPage == ~BufferedPage
NotFullTail == ~FullTail
NotTrimGap == ~TrimGap
NotRetryChangesIngress == ~RetryChangesIngress

=============================================================================
