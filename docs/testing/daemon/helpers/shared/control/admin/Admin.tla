------------------------------- MODULE Admin -------------------------------
EXTENDS Naturals, FiniteSets, Sequences
CONSTANTS n1, n2, n3, c1, c2, Nodes, Clients, Mode, Profile, FaultBudget, Mutant
VARIABLE s
vars == <<s>>
Faults == {"duplicate", "leaderChange", "leaderCrash", "lost", "relayDelay", "partition", "quorumLoss"}
Replies == {"none", "success", "conflict", "unknown", "unavailable"}
Phases == {"idle", "submitted", "answered"}
RequestIds == Clients
ValidModes == {"cas", "create", "retry", "keyConflict", "write"}
Request == [r: RequestIds, endpoint: Nodes, stamp: 0..3, prechecked: BOOLEAN]
SharedKey == Mode \in {"retry", "keyConflict"}
Fingerprint(r) == IF Mode = "keyConflict" THEN r ELSE c1
VersionAtStart == IF Mode = "create" THEN 0 ELSE 1
Absent == [reply |-> "none", id |-> c1, revision |-> 0]

Init ==
    s = [phase |-> [r \in Clients |-> "idle"], pending |-> {},
         replies |-> [r \in Clients |-> Absent], endpoint |-> [r \in Clients |-> n1],
         version |-> VersionAtStart, revision |-> 0, generation |-> 0, value |-> c1,
         leader |-> n1, online |-> TRUE, quorum |-> TRUE, mem |-> Absent, stored |-> Absent,
         historical |-> <<>>, heldApply |-> {}, before |-> [r \in Clients |-> 0], seen |-> [n \in Nodes |-> 0],
         reads |-> [r \in Clients |-> FALSE], staleRead |-> FALSE, dedupFailure |-> FALSE,
         everProposed |-> {}, faults |-> [f \in Faults |-> 0]]

TypeOK ==
    /\ Mode \in ValidModes /\ s.phase \in [Clients -> Phases] /\ s.pending \subseteq Request
    /\ s.endpoint \in [Clients -> Nodes] /\ s.leader \in Nodes
    /\ s.replies \in [Clients -> [reply: Replies, id: Clients, revision: 0..5]]
    /\ s.before \in [Clients -> 0..5] /\ s.reads \in [Clients -> BOOLEAN]
    /\ s.version \in 0..6 /\ s.revision \in 0..5 /\ s.generation \in 0..1
    /\ s.value \in Clients /\ s.online \in BOOLEAN /\ s.quorum \in BOOLEAN
    /\ s.everProposed \subseteq Clients /\ s.heldApply \subseteq Nodes /\ s.seen \in [Nodes -> 0..5]
    /\ s.staleRead \in BOOLEAN /\ s.dedupFailure \in BOOLEAN
    /\ s.faults \in [Faults -> 0..FaultBudget]

Available(f) == s.faults[f] < FaultBudget
FreshCheck(stamp) == CASE Mode = "create" -> s.version = 0
                      [] Mode = "cas" -> s.version = stamp
                      [] OTHER -> TRUE
ReadETagThenSend(r, n) ==
    /\ s.phase[r] = "idle" \/ (s.phase[r] = "answered" /\ s.replies[r].reply = "unknown" /\ SharedKey)
    /\ s.online /\ s.quorum /\ s.revision < 4
    /\ LET p == [r |-> r, endpoint |-> n, stamp |-> VersionAtStart,
                 prechecked |-> FreshCheck(VersionAtStart) /\ s.mem.reply = "none"]
       IN s' = [s EXCEPT !.phase[r] = "submitted", !.endpoint[r] = n,
                   !.before[r] = s.revision, !.pending = @ \cup {p}, !.everProposed = @ \cup {r},
                   !.replies[r] = Absent]
RejectBeforeForward(r) ==
    /\ s.phase[r] = "idle" /\ (~s.online \/ ~s.quorum)
    /\ s' = [s EXCEPT !.phase[r] = "answered", !.replies[r] = [Absent EXCEPT !.reply = "unavailable"]]
ApplyScale ==
    /\ Mode = "cas" /\ s.generation = 0
    /\ s' = [s EXCEPT !.version = @ + 1, !.generation = 1]
ApplyAdminCommand(p, keep) ==
    /\ s.quorum /\ s.online /\ s.revision < 5
    /\ keep => (Mode # "write" /\ Available("duplicate"))
    /\ LET r == p.r
           table == IF Mutant = "keys_in_leader_memory" THEN s.mem ELSE s.stored
           keyCheck == IF Mutant = "key_checked_in_handler" THEN ~p.prechecked
                       ELSE Mutant # "prefix_key_only_on_create"
           cached == SharedKey /\ keyCheck /\ table.reply # "none"
           same == table.id = Fingerprint(r) \/ Mutant = "ignore_request_hash"
           replay == IF same THEN table ELSE [Absent EXCEPT !.reply = "conflict"]
           allowed == IF Mutant \in {"cas_checked_in_handler", "create_upsert_at_apply"}
                      THEN p.prechecked ELSE FreshCheck(p.stamp)
           result == IF cached THEN replay
                     ELSE [reply |-> IF allowed THEN "success" ELSE "conflict",
                           id |-> Fingerprint(r), revision |-> IF allowed THEN s.revision + 1 ELSE 0]
           repeatedForward == Mode = "write" /\ \E i \in DOMAIN s.historical : s.historical[i] = r
           committed == ~cached /\ allowed /\ ~repeatedForward
       IN s' = [s EXCEPT !.pending = IF keep THEN @ ELSE @ \ {p},
                   !.faults["duplicate"] = IF keep THEN @ + 1 ELSE @,
                   !.replies[r] = IF s.phase[r] = "submitted" /\ @.reply = "none" THEN result ELSE @,
                   !.revision = IF committed THEN @ + 1 ELSE @,
                   !.version = IF committed THEN @ + 1 ELSE @,
                   !.value = IF committed THEN r ELSE @,
                   !.stored = IF SharedKey /\ ~cached THEN result ELSE @,
                   !.mem = IF SharedKey /\ ~cached THEN result ELSE @,
                   !.historical = IF committed THEN Append(@, r) ELSE @,
                   !.dedupFailure = @ \/ (SharedKey /\ s.stored.reply # "none"
                       /\ (committed \/ result # (IF s.stored.id = Fingerprint(r) THEN s.stored ELSE [Absent EXCEPT !.reply = "conflict"])))]
ApplyOnEndpoint(n) ==
    /\ s.seen[n] < s.revision /\ n \notin s.heldApply
    /\ s' = [s EXCEPT !.seen[n] = @ + 1]
RelayReply(r) ==
    /\ s.phase[r] = "submitted"
    /\ LET early == Mutant = "success_before_commit" /\ s.replies[r].reply = "none"
                    /\ \E p \in s.pending : p.r = r
           reply == IF early THEN [reply |-> "success", id |-> r, revision |-> s.revision + 1]
                    ELSE s.replies[r]
       IN /\ reply.reply # "none"
          /\ reply.reply = "success" =>
               (early \/ s.seen[s.endpoint[r]] >= reply.revision \/ Mutant = "relay_answers_before_local_apply")
          /\ s' = [s EXCEPT !.phase[r] = "answered", !.replies[r] = reply]
ReadSameEndpoint(r) ==
    /\ s.phase[r] = "answered" /\ s.replies[r].reply = "success" /\ ~s.reads[r]
    /\ s' = [s EXCEPT !.reads[r] = TRUE,
                !.staleRead = @ \/ s.seen[s.endpoint[r]] < s.replies[r].revision]
DelayLocalApply(n) ==
    /\ Profile = "relay" /\ s.seen[n] < s.revision /\ Available("relayDelay")
    /\ s' = [s EXCEPT !.heldApply = {n}, !.faults["relayDelay"] = @ + 1]
ResumeLocalApply ==
    /\ s.heldApply # {} /\ s' = [s EXCEPT !.heldApply = {}]
LoseReplyOrTimeout(r) ==
    /\ s.phase[r] = "submitted" /\ Profile # "relay" /\ Available("lost")
    /\ s' = [s EXCEPT !.phase[r] = "answered", !.faults["lost"] = @ + 1,
                !.replies[r] = [Absent EXCEPT !.reply =
                    IF Mutant = "unavailable_on_propose_timeout" THEN "unavailable" ELSE "unknown"]]
ChangeLeader(n) ==
    /\ n # s.leader /\ Profile # "relay" /\ Available("leaderChange")
    /\ s' = [s EXCEPT !.leader = n, !.faults["leaderChange"] = @ + 1,
                !.mem = Absent, !.online = TRUE]
CrashLeader ==
    /\ Profile = "timeout" /\ s.online /\ Available("leaderCrash")
    /\ s' = [s EXCEPT !.online = FALSE, !.mem = Absent, !.faults["leaderCrash"] = @ + 1]
Partition ==
    /\ Profile = "timeout" /\ Available("partition") /\ s' = [s EXCEPT !.online = FALSE, !.faults["partition"] = @ + 1]
LoseQuorum ==
    /\ Profile = "timeout" /\ Available("quorumLoss") /\ s' = [s EXCEPT !.quorum = FALSE, !.faults["quorumLoss"] = @ + 1]
Heal ==
    /\ ~s.online \/ ~s.quorum
    /\ s' = [s EXCEPT !.online = TRUE, !.quorum = TRUE]

Next ==
    \/ \E r \in Clients : (\E n \in Nodes : ReadETagThenSend(r,n)) \/ RejectBeforeForward(r)
                        \/ RelayReply(r) \/ ReadSameEndpoint(r) \/ LoseReplyOrTimeout(r)
    \/ \E p \in s.pending : (\E keep \in BOOLEAN : ApplyAdminCommand(p,keep))
    \/ \E n \in Nodes : ApplyOnEndpoint(n) \/ ChangeLeader(n) \/ DelayLocalApply(n)
    \/ ApplyScale \/ CrashLeader \/ Partition \/ LoseQuorum \/ Heal \/ ResumeLocalApply \/ UNCHANGED vars
Spec == Init /\ [][Next]_vars

CON004_OneWinnerPerVersion == Len(s.historical) <= 1
CON005_OneCreatePerName ==
    Len(s.historical) <= 1 /\ (Len(s.historical) = 1 => s.value = s.historical[1])
COO004_WritesLinearizable ==
    /\ \A r \in Clients : Cardinality({i \in DOMAIN s.historical : s.historical[i] = r}) <= 1
    /\ \A r \in Clients : s.phase[r] = "answered" /\ s.replies[r].reply = "success" =>
         LET index == s.replies[r].revision IN
             index \in DOMAIN s.historical /\ index > s.before[r] /\ s.historical[index] = r
COO005_ReadYourWrites == ~s.staleRead
IDM004_ExactReplayUsesStoredResponse == ~s.dedupFailure
IDM005_KeyBindsRequestFingerprint == ~s.dedupFailure
IDM006_RetryCommitsOnceAcrossLeaders == Len(s.historical) <= 1 /\ ~s.dedupFailure
FT008_UnavailableMeansNotCommitted ==
    \A r \in Clients : s.replies[r].reply = "unavailable" => r \notin s.everProposed
=============================================================================
