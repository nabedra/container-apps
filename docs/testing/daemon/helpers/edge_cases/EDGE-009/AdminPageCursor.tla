---------------------------- MODULE AdminPageCursor ---------------------------
EXTENDS AdminEventPage

CONSTANTS Nodes, Clients, TrimBudget, ScanBudget, Mutant

VARIABLES floor, trims, issued, observed

vars == <<floor, trims, issued, observed>>
NoIssuer == [position |-> 0, client |-> 0, node |-> 0]
NoObservation == [node |-> 0, client |-> 0, explicit |-> -1, limit |-> 0,
                  both |-> "pending", tokenOnly |-> "pending", bare |-> "pending"]
MissingPage == [status |-> "not_found", rows |-> <<>>, token |-> 0]
PageType == [status : {"ok", "not_found"}, rows : Seq(1..EventHead), token : 0..EventHead]

Init ==
    /\ floor = 1 /\ trims = 0
    /\ issued = NoIssuer /\ observed = NoObservation

HandleEvents(token, explicit, lower, limit) ==
    LET anchor == CASE token > 0 /\ (Mutant # "cursor_first" \/ explicit = -1) -> token
                    [] OTHER -> Maximum(explicit, 0)
        page == ReadEventPage(anchor, lower, limit, "all", ScanBudget, "none")
    IN IF StaleExplicit(anchor, lower) /\ Mutant # "remove_stale_guard"
       THEN MissingPage
       ELSE [status |-> "ok", rows |-> page.rows, token |-> page.token]

ListEventsFirstPage(client, node, from) ==
    /\ issued = NoIssuer /\ observed = NoObservation
    /\ LET page == HandleEvents(0, from, floor, 2)
       IN /\ page.token > 0
          /\ issued' = [position |-> page.token, client |-> client, node |-> node]
    /\ UNCHANGED <<floor, trims, observed>>

TrimEvents(lower) ==
    /\ trims < TrimBudget /\ lower > floor /\ observed = NoObservation
    /\ floor' = lower /\ trims' = trims + 1
    /\ UNCHANGED <<issued, observed>>

ListEventsContinue(client, node, explicit, limit) ==
    /\ issued # NoIssuer /\ observed = NoObservation
    /\ observed' = [node |-> node, client |-> client, explicit |-> explicit, limit |-> limit,
                    both |-> HandleEvents(issued.position, explicit, floor, limit),
                    tokenOnly |-> HandleEvents(issued.position, -1, floor, limit),
                    bare |-> HandleEvents(0, explicit, floor, limit)]
    /\ UNCHANGED <<floor, trims, issued>>

Next ==
    \/ \E client \in Clients, node \in Nodes, from \in 0..2 : ListEventsFirstPage(client, node, from)
    \/ \E lower \in 2..5 : TrimEvents(lower)
    \/ \E client \in Clients, node \in Nodes, cursor \in 0..EventHead, limit \in {1, 2} :
        ListEventsContinue(client, node, cursor, limit)

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ floor \in 1..5 /\ trims \in 0..TrimBudget
    /\ issued \in {NoIssuer} \cup [position : 1..EventHead, client : Clients, node : Nodes]
    /\ observed \in {NoObservation} \cup [node : Nodes, client : Clients,
          explicit : 0..EventHead, limit : {1, 2}, both : PageType, tokenOnly : PageType, bare : PageType]

EDGE009_ContinuationOverridesCursor ==
    observed # NoObservation =>
        /\ observed.both = observed.tokenOnly
        /\ (observed.bare.status = "not_found") = StaleExplicit(observed.explicit, floor)
        /\ (observed.tokenOnly.status = "not_found") = StaleExplicit(issued.position, floor)

TrimmedAlternate ==
    /\ observed # NoObservation /\ observed.client # issued.client /\ observed.node # issued.node
    /\ observed.bare.status = "not_found" /\ observed.both.status = "ok"
LaterAlternate ==
    /\ observed # NoObservation /\ observed.explicit > issued.position
    /\ observed.both.status = "ok" /\ observed.bare.rows # observed.both.rows
ZeroAlternate ==
    /\ observed # NoObservation /\ observed.explicit = 0 /\ floor > 1
    /\ observed.both.status = "ok" /\ observed.bare.rows # observed.both.rows
ContinuationOvertaken ==
    /\ observed # NoObservation /\ floor > issued.position + 1 /\ observed.explicit = 0
    /\ observed.both.status = "not_found" /\ observed.bare.status = "ok"

NotTrimmedAlternate == ~TrimmedAlternate
NotLaterAlternate == ~LaterAlternate
NotZeroAlternate == ~ZeroAlternate
NotContinuationOvertaken == ~ContinuationOvertaken

=============================================================================
