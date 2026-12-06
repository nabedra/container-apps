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

\* A synthetic witness demonstrates the contract that a future producer must
\* establish. The no-witness variant is the production observation today.
Input(w) == IF Mutant = "omit_boundary_evidence" THEN View(w)
            ELSE [view |-> View(w), boundary |-> RequiredAction(w)]

VARIABLE world
Init == world \in Worlds
Next == world' \in Worlds \ {world}
Spec == Init /\ [][Next]_world
ConcreteFixture ==
    /\ View(Short) = View(Long)
    /\ Short.recovery - Short.endOfService < 10
    /\ Short.endOfService > 10 /\ Short.recovery < 20
    /\ Long.endOfService < 10 /\ Long.recovery > 20
    /\ \A w \in Worlds : w.oldOffset \in {-5,0,5} /\ w.newOffset \in {-5,0,5} /\ w.oldOffset # w.newOffset
    /\ View(world).firstReading >= 20
TypeOK == world \in Worlds /\ ConcreteFixture
FT031_And_REC022_Decidable ==
    \A w \in Worlds : Input(w) = Input(world) => RequiredAction(w) = RequiredAction(world)
=============================================================================
