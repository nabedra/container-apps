# Authenticated suspicion authority

The candidate consumes the existing local SWIM suspicion edge and proposes its event only from the elected Raft leader. Its inputs identify the observing leader and term and the subject's authenticated SWIM incarnation. A later publisher must recheck the subject and replace any stale observation after a leader change or incarnation change. The state machine must store the receipt for the valid subject incarnation with the event. Event retention must leave the receipt intact.

The model uses three possible leaders, two concurrent observing or rejected requests, one takeover, a fresh incarnation after recovery, and a trim. Its controls accept forged observations, accept expired authority, deduplicate using the retained log, or emit machine.lost from suspicion. The witness requires a valid replay after both takeover and trim. Reachability changes on the separate committed transition. The model covers provenance and replay safety. PERF-005 latency still needs the actual five-machine experiment and the named comparator results.

The manual design workflow selects this model with the swim-suspicion scope.
