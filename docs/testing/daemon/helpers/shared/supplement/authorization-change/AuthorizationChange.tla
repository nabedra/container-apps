---------------------- MODULE AuthorizationChange ----------------------
EXTENDS Naturals
CONSTANTS Voters, Members, Clients, MaxLoss, MaxPartition, Mutant
VARIABLES endpoint, durable, cache, connection, request, loss, cuts, violation
vars == <<endpoint,durable,cache,connection,request,loss,cuts,violation>>
Nodes == Voters \cup Members
None == "none"
Modes == {"token","role"}
Results == {"success","unauthenticated","forbidden"}
Phases == {"none","admitted","relayed","finished"}
Cutoff == 2

TypeOK ==
    /\ endpoint \in [focus:Nodes,answer:Nodes,relay:Voters,admin:Clients,caller:Clients]
    /\ durable \in [mode:Modes,revision:0..3,answered:BOOLEAN,age:0..Cutoff]
    /\ cache \in [local:0..3,reply:0..3,retrying:BOOLEAN]
    /\ connection \in [stream:BOOLEAN,opened:BOOLEAN,reachable:BOOLEAN]
    /\ request \in [phase:Phases,decision:Results,revision:0..3]
    /\ loss \in 0..MaxLoss /\ cuts \in 0..MaxPartition /\ violation \subseteq Modes

Init ==
    /\ endpoint \in [focus:Nodes,answer:Nodes,relay:Voters,admin:Clients,caller:Clients]
    /\ endpoint.admin # endpoint.caller
    /\ durable \in [mode:Modes,revision:{0},answered:{TRUE},age:{0}]
    /\ cache = [local |-> 0,reply |-> 0,retrying |-> FALSE]
    /\ connection = [stream |-> FALSE,opened |-> FALSE,reachable |-> TRUE]
    /\ request = [phase |-> "none",decision |-> "success",revision |-> 0]
    /\ loss = 0 /\ cuts = 0 /\ violation = {}

LocalAnswer == endpoint.focus = endpoint.answer
Deadline == durable.answered /\ durable.age = Cutoff /\ connection.reachable
MustBeFresh == durable.answered /\ (LocalAnswer \/ Deadline)

Decision(version) ==
    IF durable.mode = "token" THEN
       IF version = 0 THEN "success" ELSE "unauthenticated"
    ELSE IF version \in {0,2} THEN "success" ELSE "forbidden"

FreshRevision ==
    IF Deadline /\ Mutant # (IF durable.mode = "token" THEN "cache_token_past_deadline" ELSE "cache_role_past_deadline")
    THEN durable.revision ELSE cache.local

EndpointDecision ==
    LET v == FreshRevision IN
        CASE durable.mode = "role" /\ v = 3 /\ Mutant = "ignore_deleted_role" -> "success"
          [] durable.mode = "role" /\ v = 2 /\ Mutant = "ignore_role_regrant" -> "forbidden"
          [] OTHER -> Decision(v)

StaleDecision ==
    IF MustBeFresh /\ EndpointDecision # Decision(durable.revision)
    THEN {durable.mode} ELSE {}

CommitAuthorizationChange(c) ==
    /\ c = endpoint.admin /\ durable.answered
    /\ durable.revision < (IF durable.mode = "token" THEN 1 ELSE 3)
    /\ durable' = [durable EXCEPT !.revision = @ + 1, !.answered = FALSE, !.age = 0]
    /\ UNCHANGED <<endpoint,cache,connection,request,loss,cuts,violation>>

ReplyAuthorizationChange(c) ==
    /\ c = endpoint.admin /\ ~durable.answered
    /\ durable' = [durable EXCEPT !.answered = TRUE]
    /\ cache' = IF LocalAnswer /\ Mutant # "reply_before_auth_fence"
                THEN [cache EXCEPT !.local = durable.revision] ELSE cache
    /\ UNCHANGED <<endpoint,connection,request,loss,cuts,violation>>

BeginAuthRefresh ==
    /\ connection.reachable /\ ~cache.retrying /\ cache.local < durable.revision
    /\ cache' = [cache EXCEPT !.reply = durable.revision, !.retrying = TRUE]
    /\ UNCHANGED <<endpoint,durable,connection,request,loss,cuts,violation>>

ApplyAuthRefresh ==
    /\ cache.retrying /\ connection.reachable
    /\ cache' = [cache EXCEPT !.local = IF cache.reply > @ THEN cache.reply ELSE @, !.retrying = FALSE]
    /\ UNCHANGED <<endpoint,durable,connection,request,loss,cuts,violation>>

LoseAuthRefresh ==
    /\ cache.retrying /\ loss < MaxLoss
    /\ loss' = loss + 1
    /\ cache' = [cache EXCEPT !.retrying = FALSE]
    /\ UNCHANGED <<endpoint,durable,connection,request,cuts,violation>>

Admission(c) ==
    /\ c = endpoint.caller /\ request.phase \in {"none","finished"}
    /\ (connection.reachable \/ LocalAnswer)
    /\ request' = [phase |-> IF EndpointDecision = "success" THEN "admitted" ELSE "finished",
                   decision |-> EndpointDecision,revision |-> FreshRevision]
    /\ violation' = violation \cup StaleDecision
    /\ UNCHANGED <<endpoint,durable,cache,connection,loss,cuts>>

RelayWrite ==
    /\ request.phase = "admitted" /\ connection.reachable
    /\ endpoint.relay \in Voters
    /\ request' = [request EXCEPT !.phase = "relayed"]
    /\ UNCHANGED <<endpoint,durable,cache,connection,loss,cuts,violation>>

ApplyRelayedWrite ==
    LET decision == IF Mutant = (IF durable.mode = "token" THEN "trust_token_relay" ELSE "trust_role_relay")
                    THEN request.decision ELSE Decision(durable.revision)
    IN /\ request.phase = "relayed"
       /\ request' = [request EXCEPT !.phase = "finished", !.decision = decision]
       /\ violation' = IF decision = "success" /\ Decision(durable.revision) # "success"
                       THEN violation \cup {durable.mode} ELSE violation
       /\ UNCHANGED <<endpoint,durable,cache,connection,loss,cuts>>

OpenStream(c) ==
    /\ c = endpoint.caller /\ durable.mode = "token"
    /\ connection.reachable /\ ~connection.stream /\ EndpointDecision = "success"
    /\ connection' = [connection EXCEPT !.stream = TRUE, !.opened = TRUE]
    /\ violation' = violation \cup StaleDecision
    /\ UNCHANGED <<endpoint,durable,cache,request,loss,cuts>>

TickAuthAge ==
    /\ durable.answered /\ durable.revision > 0 /\ durable.age < Cutoff
    /\ durable' = [durable EXCEPT !.age = @ + 1]
    /\ UNCHANGED <<endpoint,cache,connection,request,loss,cuts,violation>>

InvalidateStream ==
    /\ durable.mode = "token" /\ durable.answered /\ durable.revision = 1
    /\ connection.stream /\ (LocalAnswer \/ Deadline \/ cache.local = 1)
    /\ Mutant # "keep_revoked_stream"
    /\ connection' = [connection EXCEPT !.stream = FALSE]
    /\ UNCHANGED <<endpoint,durable,cache,request,loss,cuts,violation>>

PartitionEndpoint ==
    /\ connection.reachable /\ cuts < MaxPartition /\ ~LocalAnswer
    /\ connection' = [connection EXCEPT !.reachable = FALSE]
    /\ cuts' = cuts + 1
    /\ UNCHANGED <<endpoint,durable,cache,request,loss,violation>>

HealEndpoint ==
    /\ ~connection.reachable
    /\ connection' = [connection EXCEPT !.reachable = TRUE]
    /\ UNCHANGED <<endpoint,durable,cache,request,loss,cuts,violation>>

Next ==
    \/ \E c \in Clients : CommitAuthorizationChange(c) \/ ReplyAuthorizationChange(c) \/ Admission(c) \/ OpenStream(c)
    \/ BeginAuthRefresh \/ ApplyAuthRefresh \/ LoseAuthRefresh \/ RelayWrite \/ ApplyRelayedWrite
    \/ TickAuthAge \/ InvalidateStream \/ PartitionEndpoint \/ HealEndpoint
    \/ UNCHANGED vars

Spec ==
    /\ Init /\ [][Next]_vars
    /\ WF_vars(TickAuthAge) /\ WF_vars(InvalidateStream)
    /\ WF_vars(BeginAuthRefresh) /\ WF_vars(ApplyAuthRefresh)

SEC029_RevocationFencesRequests == "token" \notin violation
SEC030_RoleChangesFenceRelay == "role" \notin violation
SEC029_RevocationClosesStreams ==
    (durable.mode = "token" /\ durable.revision = 1 /\ durable.answered /\ connection.reachable)
    ~> (~connection.stream \/ ~connection.reachable)

RevokedLocalStream == durable.mode = "token" /\ durable.revision = 1 /\ durable.answered
                      /\ LocalAnswer /\ connection.opened /\ ~connection.stream /\ cache.local = 1
RevokedRemoteAfterLoss == durable.mode = "token" /\ ~LocalAnswer /\ loss > 0 /\ Deadline
                          /\ request.phase = "finished" /\ request.decision = "unauthenticated"
RoleReducedWhileRelayed == durable.mode = "role" /\ durable.revision = 1
                           /\ request.phase = "relayed" /\ request.revision = 0
RoleRegrantedOnMember == durable.mode = "role" /\ durable.revision = 2 /\ endpoint.focus \in Members
                         /\ Deadline /\ request.phase = "admitted" /\ request.revision = 2
RoleDeletedOnMember == durable.mode = "role" /\ durable.revision = 3 /\ endpoint.focus \in Members
                       /\ Deadline /\ request.phase = "finished" /\ request.revision = 3
                       /\ request.decision = "forbidden"
NotRevokedLocalStream == ~RevokedLocalStream
NotRevokedRemoteAfterLoss == ~RevokedRemoteAfterLoss
NotRoleReducedWhileRelayed == ~RoleReducedWhileRelayed
NotRoleRegrantedOnMember == ~RoleRegrantedOnMember
NotRoleDeletedOnMember == ~RoleDeletedOnMember
=======================================================================

