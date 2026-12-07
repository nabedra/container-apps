--------------------------- MODULE SuspicionAuthority ---------------------------
EXTENDS Integers, FiniteSets, LifecycleAudit

CONSTANTS Nodes, Clients, Takeovers, Incarnations, Retentions, Mutant
VARIABLES leader, term, incarnation, signal, reachable, observations, receipts,
          audit, expected, trims, result
vars == <<leader, term, incarnation, signal, reachable, observations, receipts,
          audit, expected, trims, result>>
Terms == 1..(Takeovers + 1)
Epochs == 1..Incarnations
NoObservation == [observer |-> 0, term |-> 0, incarnation |-> 0, authenticated |-> FALSE]
Reports == [observer : Nodes, term : Terms, incarnation : Epochs, authenticated : BOOLEAN]
Events == [name : {"machine.suspected", "machine.lost"}, subject : {1}, version : Epochs, edge : {0}]
Suspected(i) == Event("machine.suspected", 1, i, 0)
Lost(i) == Event("machine.lost", 1, i, 0)

Init ==
    /\ leader \in Nodes /\ term = 1 /\ incarnation = 1 /\ signal = "alive" /\ reachable = TRUE
    /\ observations = [c \in Clients |-> NoObservation] /\ receipts = {}
    /\ audit = EmptyAudit /\ expected = {} /\ trims = 0 /\ result = "none"

ProbeConfirmsSuspicion ==
    /\ reachable /\ signal = "alive" /\ signal' = "suspect"
    /\ UNCHANGED <<leader, term, incarnation, reachable, observations, receipts, audit, expected, trims, result>>

QueueObservation(c, trusted) ==
    /\ observations[c] = NoObservation
    /\ (~trusted \/ (signal = "suspect" /\ reachable))
    /\ observations' = [observations EXCEPT ![c] =
           [observer |-> leader, term |-> term, incarnation |-> incarnation, authenticated |-> trusted]]
    /\ UNCHANGED <<leader, term, incarnation, signal, reachable, receipts, audit, expected, trims, result>>

CommitObservation(c) ==
    /\ observations[c] # NoObservation
    /\ LET o == observations[c]
           sameEpoch == o.term = term /\ o.observer = leader /\ o.incarnation = incarnation
           authorized == o.authenticated /\ sameEpoch /\ signal = "suspect" /\ reachable
           admitted == /\ (o.authenticated \/ Mutant = "trust_unauthenticated")
                       /\ (sameEpoch \/ Mutant = "ignore_epoch")
                       /\ signal = "suspect" /\ reachable
           event == Suspected(o.incarnation)
           duplicate == IF Mutant = "dedupe_from_retention" THEN event \in audit.retained ELSE o.incarnation \in receipts
           append == admitted /\ ~duplicate
           emitted == IF append THEN {event} \cup (IF Mutant = "lost_on_suspicion" THEN {Lost(o.incarnation)} ELSE {}) ELSE {}
       IN /\ audit' = AppendEvents(audit, emitted)
          /\ expected' = IF authorized /\ o.incarnation \notin receipts THEN expected \cup {event} ELSE expected
          /\ receipts' = IF append THEN receipts \cup {o.incarnation} ELSE receipts
          /\ result' = IF append THEN "written"
                        ELSE IF authorized /\ duplicate /\ event \notin audit.retained THEN "replayed_after_trim"
                        ELSE "rejected"
    /\ observations' = [observations EXCEPT ![c] = NoObservation]
    /\ UNCHANGED <<leader, term, incarnation, signal, reachable, trims>>

CommitUnreachable ==
    /\ reachable /\ signal = "suspect" /\ reachable' = FALSE
    /\ audit' = AppendEvents(audit, {Lost(incarnation)})
    /\ expected' = expected \cup {Lost(incarnation)}
    /\ UNCHANGED <<leader, term, incarnation, signal, observations, receipts, trims, result>>

Recover ==
    /\ signal = "suspect" /\ incarnation < Incarnations
    /\ incarnation' = incarnation + 1 /\ signal' = "alive" /\ reachable' = TRUE
    /\ UNCHANGED <<leader, term, observations, receipts, audit, expected, trims, result>>

Takeover ==
    /\ term < Takeovers + 1 /\ leader' \in Nodes \ {leader} /\ term' = term + 1
    /\ result' = "none"
    /\ UNCHANGED <<incarnation, signal, reachable, observations, receipts, audit, expected, trims>>

Trim ==
    /\ trims < Retentions /\ audit.retained # {}
    /\ trims' = trims + 1 /\ audit' = [audit EXCEPT !.retained = {}]
    /\ UNCHANGED <<leader, term, incarnation, signal, reachable, observations, receipts, expected, result>>

Next ==
    \/ ProbeConfirmsSuspicion \/ CommitUnreachable \/ Recover \/ Takeover \/ Trim
    \/ \E c \in Clients, trusted \in BOOLEAN : QueueObservation(c, trusted)
    \/ \E c \in Clients : CommitObservation(c)

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ leader \in Nodes /\ term \in Terms /\ incarnation \in Epochs
    /\ signal \in {"alive", "suspect"} /\ reachable \in BOOLEAN
    /\ observations \in [Clients -> Reports \cup {NoObservation}]
    /\ receipts \subseteq Epochs /\ trims \in 0..Retentions
    /\ audit \in [emitted : SUBSET Events, retained : SUBSET Events, repeated : SUBSET Events]
    /\ expected \subseteq Events /\ result \in {"none", "written", "rejected", "replayed_after_trim"}

COR105_AuthenticatedSuspicionEdge ==
    /\ audit.emitted = expected /\ audit.repeated = {}
    /\ receipts = {e.version : e \in {event \in expected : event.name = "machine.suspected"}}

ReplayedAfterTakeoverAndTrim ==
    /\ term > 1 /\ trims > 0 /\ result = "replayed_after_trim"
    /\ Suspected(incarnation) \in audit.emitted /\ audit.repeated = {}

NotReplayedAfterTakeoverAndTrim == ~ReplayedAfterTakeoverAndTrim

=============================================================================
