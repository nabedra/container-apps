--------------------------- MODULE GapObservation ---------------------------
EXTENDS Integers

CONSTANT Mutant

\* Two schedules of the same three-voter execution, projected onto the
\* replicated checkpoint and the new leader's wall clock. Times are seconds.
Short == [endOfService |-> 12, recovery |-> 19, oldOffset |-> -5,
          newOffset |-> 5, needsEarlier |-> TRUE]
Long == [endOfService |-> 7, recovery |-> 29, oldOffset |-> 0,
         newOffset |-> -5, needsEarlier |-> FALSE]
Worlds == {Short, Long}

View(w) == [checkpoint |-> w.endOfService + w.oldOffset,
            firstReading |-> w.recovery + w.newOffset,
            newestOccurrence |-> 0,
            previousTerm |-> 7,
            electedTerm |-> 8]
RequiredAction(w) == IF w.needsEarlier THEN "preserve" ELSE "supersede"

\* The historical requirements differ on the same production observations.
\* The control records a synthetic boundary witness. The omitted witness
\* leaves exactly the scheduler-visible fields, so the two worlds collide.
NoBoundary == "none"
KnownBoundaries == {NoBoundary, "preserve", "supersede"}
VARIABLES observed, recorded
vars == <<observed, recorded>>

Init ==
    /\ observed = {}
    /\ recorded = [history \in Worlds |-> [view |-> View(history), boundary |-> NoBoundary]]

ObserveRecovery(history) ==
    /\ history \in Worlds \ observed
    /\ observed' = observed \cup {history}
    /\ recorded' = [recorded EXCEPT ![history].boundary =
           IF Mutant = "omit_boundary_evidence" THEN NoBoundary ELSE RequiredAction(history)]

Next ==
    \/ \E history \in Worlds : ObserveRecovery(history)
    \/ UNCHANGED vars
Spec == Init /\ [][Next]_vars

ConcreteFixture ==
    /\ View(Short) = View(Long)
    /\ Short.recovery - Short.endOfService < 10
    /\ Short.endOfService > 10 /\ Short.recovery < 20
    /\ Long.endOfService < 10 /\ Long.recovery > 20
    /\ \A w \in Worlds : w.oldOffset \in {-5,0,5} /\ w.newOffset \in {-5,0,5} /\ w.oldOffset # w.newOffset
    /\ \A history \in Worlds : View(history).firstReading >= 20
TypeOK ==
    /\ observed \subseteq Worlds /\ ConcreteFixture
    /\ recorded \in [Worlds -> [view: {View(history) : history \in Worlds}, boundary: KnownBoundaries]]
FT031_And_REC022_Decidable ==
    \A left, right \in observed :
        recorded[left] = recorded[right] => RequiredAction(left) = RequiredAction(right)
=============================================================================
