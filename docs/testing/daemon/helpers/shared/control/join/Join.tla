------------------------------- MODULE Join --------------------------------
EXTENDS Naturals, FiniteSets

CONSTANTS n1, n2, n3, c1, c2, Nodes, Clients, MaxUses, FaultBudget, EnableRevoke, Mutant
VARIABLE s
vars == <<s>>
Faults == {"duplicate", "lost", "crash", "election", "failedCommit"}
Phases == {"idle", "sending", "ready", "joined", "rejected", "gone"}
Replies == {"none", "keys", "denied", "gone"}
Tokens == {"join", "revoked", "unknown", "malformed", "wrongScope"}
Proposals == [client: Clients, endpoint: Nodes, stamp: 0..1, token: Tokens, hadUse: BOOLEAN]
Init ==
    s = [phase |-> [c \in Clients |-> "idle"], known |-> {}, removed |-> {},
         up |-> Clients, proposal |-> {}, reply |-> [c \in Clients |-> "none"],
         used |-> 0, invalid |-> {}, revokedRetry |-> {}, leaked |-> {},
         leader |-> CHOOSE n \in Nodes : TRUE, time |-> 0, revoked |-> FALSE,
         faults |-> [f \in Faults |-> 0]]
TypeOK ==
    /\ s.phase \in [Clients -> Phases] /\ s.known \subseteq Clients
    /\ s.removed \subseteq s.known /\ s.up \subseteq Clients
    /\ s.proposal \subseteq Proposals /\ s.reply \in [Clients -> Replies]
    /\ s.used \in 0..(MaxUses + FaultBudget) /\ s.invalid \subseteq Clients
    /\ s.revokedRetry \subseteq Clients /\ s.leaked \subseteq Clients
    /\ s.leader \in Nodes /\ s.time \in 0..1 /\ s.revoked \in BOOLEAN
    /\ s.faults \in [Faults -> 0..FaultBudget]

Available(f) == s.faults[f] < FaultBudget
JoinHandler(c, endpoint, token) ==
    /\ c \in s.up /\ s.phase[c] \in {"idle", "sending"}
    /\ s.phase[c] = "sending" => token = "join"
    /\ ~\E p \in s.proposal : p.client = c
    /\ s.reply[c] = "none"
    /\ s' = [s EXCEPT !.phase[c] = "sending",
               !.proposal = @ \cup {[client |-> c, endpoint |-> endpoint,
                                     stamp |-> s.time, token |-> token, hadUse |-> s.used < MaxUses]},
               !.reply[c] = IF Mutant = "keys_before_register_commit" THEN "keys" ELSE @,
               !.leaked = IF Mutant = "keys_before_register_commit" /\ c \notin s.known THEN @ \cup {c} ELSE @]
ApplyRegisterMachine(p, keep) ==
    /\ keep => Available("duplicate")
    /\ LET c == p.client
           existing == c \in s.known
           retry == existing /\ s.phase[c] \in {"sending", "ready"} /\ c \notin s.removed
           revoked == s.revoked \/ p.token = "revoked"
           valid == p.token = "join" /\ ~revoked /\ p.stamp = 0 /\ s.used < MaxUses
           acceptRetry == retry /\ p.token = "join" /\ (~revoked \/ Mutant = "retry_skips_revocation")
           fresh == ~existing /\ p.token = "join" /\ ~revoked
                    /\ (p.stamp = 0 \/ Mutant = "no_expiry_check")
                    /\ (IF Mutant = "uses_checked_at_proposal" THEN p.hadUse ELSE s.used < MaxUses)
           spendRetry == Mutant = "retry_spends_token" /\ acceptRetry
           keys == fresh \/ (acceptRetry /\ (~spendRetry \/ s.used < MaxUses))
       IN s' = [s EXCEPT !.known = IF fresh THEN @ \cup {c} ELSE @,
                   !.used = IF (fresh \/ spendRetry) /\ s.used < MaxUses THEN @ + 1 ELSE @,
                   !.invalid = IF fresh /\ ~valid THEN @ \cup {c} ELSE @,
                   !.revokedRetry = IF keys /\ retry /\ revoked THEN @ \cup {c} ELSE @,
                   !.reply[c] = IF keys THEN "keys" ELSE IF c \in s.removed THEN "gone" ELSE "denied",
                   !.proposal = IF keep THEN @ ELSE @ \ {p},
                   !.faults["duplicate"] = IF keep THEN @ + 1 ELSE @]
FailedCommit(p) ==
    /\ Available("failedCommit")
    /\ s' = [s EXCEPT !.proposal = @ \ {p}, !.faults["failedCommit"] = @ + 1]
LoseReply(c) ==
    /\ s.reply[c] # "none" /\ Available("lost")
    /\ s' = [s EXCEPT !.reply[c] = "none", !.faults["lost"] = @ + 1]
ReceiveJoinReply(c) ==
    /\ c \in s.up /\ s.reply[c] # "none"
    /\ s' = [s EXCEPT !.reply[c] = "none",
               !.phase[c] = IF @ # "sending" THEN @
                            ELSE CASE s.reply[c] = "keys" -> "ready"
                                   [] s.reply[c] = "gone" -> "gone"
                                   [] OTHER -> "rejected"]
ApplyFirstPeerCall(c) ==
    /\ c \in s.up /\ s.phase[c] = "ready"
    /\ s' = [s EXCEPT !.phase[c] = IF c \in s.removed THEN "gone" ELSE "joined"]
JoinerCrash(c) ==
    /\ c \in s.up /\ s.phase[c] \in {"sending", "ready"} /\ Available("crash")
    /\ s' = [s EXCEPT !.up = @ \ {c}, !.faults["crash"] = @ + 1]
JoinerRestart(c) ==
    /\ c \notin s.up
    /\ s' = [s EXCEPT !.up = @ \cup {c},
                !.phase[c] = IF Mutant = "no_resume_after_crash" THEN "idle" ELSE @]
ChangeLeader(n) ==
    /\ n # s.leader /\ Available("election")
    /\ s' = [s EXCEPT !.leader = n, !.faults["election"] = @ + 1]
ApplyRevoke ==
    /\ EnableRevoke /\ ~s.revoked
    /\ s' = [s EXCEPT !.revoked = TRUE]
Expire ==
    /\ s.time = 0 /\ s' = [s EXCEPT !.time = 1]
Next ==
    \/ \E c \in Clients :
         \/ \E n \in Nodes, token \in Tokens : JoinHandler(c, n, token)
         \/ LoseReply(c) \/ ReceiveJoinReply(c) \/ ApplyFirstPeerCall(c)
         \/ JoinerCrash(c) \/ JoinerRestart(c)
    \/ \E p \in s.proposal : (\E keep \in BOOLEAN : ApplyRegisterMachine(p, keep)) \/ FailedCommit(p)
    \/ \E n \in Nodes : ChangeLeader(n)
    \/ ApplyRevoke \/ Expire
    \/ UNCHANGED vars
Spec == Init /\ [][Next]_vars
Retry(c) == s.phase[c] = "sending" /\ \E n \in Nodes : JoinHandler(c, n, "join")
ApplyFor(c) == \E p \in s.proposal : p.client = c /\ ApplyRegisterMachine(p, FALSE)
LiveSpec == Spec /\ \A c \in Clients :
    /\ WF_vars(Retry(c)) /\ WF_vars(ApplyFor(c)) /\ WF_vars(JoinerRestart(c))
    /\ WF_vars(ReceiveJoinReply(c)) /\ WF_vars(ApplyFirstPeerCall(c))

CON001_TokenUsesBounded == Cardinality(s.known) <= MaxUses
SEC002_NoJoinWithoutValidToken == s.invalid = {}
SEC003_RevokedJoinRejectsRetries == s.revokedRetry = {}
SEC005_KeysOnlyToRegistered == s.leaked = {}
IDM002_JoinRetrySpendsOnce == s.used = Cardinality(s.known)
REC003_JoinCompletesAfterCrash ==
    \A c \in Clients : (s.phase[c] \in {"sending", "ready"})
        ~> (s.phase[c] = "joined" \/ s.phase[c] = "gone"
             \/ (s.phase[c] = "rejected" /\ (c \notin s.known \/ s.revoked)))

OverlappingRetries ==
    /\ s.faults["duplicate"] = FaultBudget /\ s.faults["lost"] = FaultBudget
    /\ s.faults["crash"] = FaultBudget /\ s.faults["election"] = FaultBudget
    /\ s.faults["failedCommit"] = FaultBudget /\ s.revoked /\ s.known # {}
    /\ \E p, q \in s.proposal : p.client # q.client /\ p.endpoint # q.endpoint
NotOverlappingRetries == ~OverlappingRetries
=============================================================================
