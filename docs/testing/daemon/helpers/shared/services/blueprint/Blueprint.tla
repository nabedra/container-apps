----------------------------- MODULE Blueprint -----------------------------
(***************************************************************************)
(* Blueprint plan, apply, rollback, imperative scale, secret rotation and  *)
(* idempotency keys (plans/1.0.0.md: Contracts `ApplyBlueprint`,           *)
(* `PutResource`, `Rollback`, `PutSecret`, `If-Match`, `Idempotency-Key`; *)
(* Protocol rules "Rollback", "Idempotency keys", "Secrets"). Register     *)
(* rows B01-B08; guarantee G20.                                            *)
(*                                                                         *)
(* Raft is one linearizable log: a proposal sits in the set `props` (it can *)
(* be delayed and duplicated) and `Commit*` applies it atomically to the   *)
(* committed state, re-checking everything it assumes (the key table, the  *)
(* expected revision, that the pod exists). The leader can change at any  *)
(* step; the deposed leader keeps serving from its stale state until it    *)
(* notices. Ghost variables record what clients observe.                  *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS
    R,                \* resources (at least three)
    Pods,             \* the resources that are pods
    Vols,             \* the resources that are volumes
    Machines,         \* all can accept requests and lead
    Runtime,          \* rollout workload switch
    MaxStartFailures, \* failed start and same-allocation retry
    C,                \* clients (at least two)
    Ingress,          \* distinct reachable receiving nodes for the two clients
    InitialLeaders,   \* partition of the initial leader choices for exhaustive controls
    Successor,        \* representative for the final transfer
    SecretRefs,       \* pods that reference the one secret
    BP0, BP1,         \* the initial two revisions; BP1 is the committed state
    Blueprints,       \* blueprints the clients may apply
    Reps,             \* replica counts a scale may ask for
    Kinds,            \* [C -> SUBSET {"apply","rollback","scale","secret"}]
    MaxReq,           \* requests per client
    MaxLeaderChanges, \* fault budget: leader change
    MaxTimeouts,      \* fault budget: a client gets no answer (unknown outcome)
    MaxDuplicates,    \* fault budget: a request is delivered and proposed twice
    MaxExpirations,   \* replicated retention expiry budget
    RetainWitnessLog, \* show every delivery in reachability counterexamples
    Mutant            \* "none" in the baselines

\* "absent": a sentinel spec (TLC compares records only with records)
Absent == [img |-> 9, rep |-> 9, keep |-> TRUE]
NoPod == "none"
Specs == [img : 0..9, rep : 0..9, keep : BOOLEAN]   \* keep = a volume's `retain`
NoSpec == [img |-> 0, rep |-> 0, keep |-> FALSE]
NoBp == [r \in R |-> Absent]
Ids == C \X (1..MaxReq)

VARIABLES
    \* committed state (state.db), changed only by Commit*
    res,        \* resource table: spec per resource
    gen,        \* resource.generation
    sver,       \* secret version a pod generation fixes (0: none)
    secret,     \* secret.version
    hist,       \* revision table: revision i has content hist[i]
    keys,       \* idempotency table: [id, resp]
    \* leader, volatile
    leader, deposed,
    lchanges,   \* leader changes so far (fault counter)
    stale,      \* a deposed leader has not noticed yet
    staleRev,   \* the revision the deposed leader still serves
    \* the log channel
    props,      \* proposals not yet applied
    \* clients
    cst,        \* idle, waiting, stale (sent to a deposed leader), unknown
    cur,        \* number of the client's current request
    creq,       \* the client's current request
    planned,    \* revision the client's last plan saw (0: none)
    \* fault counters
    timeouts, dups, expirations,
    entryLog,   \* committed delivery order in witness configurations
    audit,      \* inductive prefix check in every configuration
    \* ghosts: what clients observed and what took effect
    answers,    \* answers clients received: success, conflict, not_found, unknown
    commits,    \* times each request took effect in apply
    intent,     \* pod specs a serial order of whole commands gives
    pinned,     \* <<pod, generation, secret version>> ever committed
    rotationLog, started, allocated, startFailures,
    pruned      \* deletions by apply or rollback: [r, prune, keep]

committed == <<res, gen, sver, secret, hist, keys>>
leaderv   == <<leader, deposed, lchanges, stale, staleRev>>
clientv   == <<cst, cur, creq, planned>>
ghostv    == <<answers, commits, intent, pinned, pruned, rotationLog>>
startv == <<started, allocated, startFailures>>
vars == <<committed, leaderv, props, clientv, timeouts, dups, expirations, entryLog, audit, ghostv, startv>>

Request == [c : C, n : 1..MaxReq, version : Nat, kind : {"apply", "rollback", "scale", "secret"},
            bp : Blueprints \cup {NoBp, BP0, BP1}, prune : BOOLEAN, exp : Nat, k : Nat,
            pod : Pods \cup {NoPod}, rep : Reps \cup {0}, base : Specs]
Resp == [out : {"success", "conflict", "not_found"}, rev : Nat, created : BOOLEAN]
Entry == [q : Request, resp : Resp, mode : {"fresh", "replay", "expire"},
          after : Seq([R -> Specs \cup {Absent}]), rows : [R -> Specs \cup {Absent}],
          term : Nat, queued : SUBSET Ids, replied : BOOLEAN, retry : BOOLEAN]

TypeOK ==
    /\ res \in [R -> Specs \cup {Absent}]
    /\ gen \in [R -> Nat] /\ sver \in [R -> Nat] /\ secret \in Nat
    /\ hist \in Seq([R -> Specs \cup {Absent}])
    /\ keys \subseteq [id : Ids, resp : Resp]
    /\ leader \in Machines /\ deposed \in Machines
    /\ started \subseteq (SecretRefs \X Nat \X Nat \X (1..2))
    /\ allocated \subseteq (SecretRefs \X Nat \X Nat)
    /\ startFailures \in 0..MaxStartFailures /\ rotationLog \in Seq(Nat)
    /\ lchanges \in 0..MaxLeaderChanges /\ stale \in BOOLEAN /\ staleRev \in Nat
    /\ props \subseteq [q : Request, via : {"orig", "dup", "retry"}]
    /\ cst \in [C -> {"idle", "waiting", "stale", "unknown"}]
    /\ cur \in [C -> 0..MaxReq] /\ planned \in [C -> Nat]
    /\ \A c \in C : cur[c] > 0 => creq[c] \in Request
    /\ timeouts \in 0..MaxTimeouts /\ dups \in 0..MaxDuplicates
    /\ expirations \in 0..MaxExpirations
    /\ entryLog \in Seq(Entry)
    /\ audit.hist \in Seq([R -> Specs \cup {Absent}])
    /\ audit.rows \in [R -> Specs \cup {Absent}]
    /\ audit.keys \subseteq [id : Ids, resp : Resp]
    /\ audit.cas \in BOOLEAN /\ audit.identicalApply \in BOOLEAN
    /\ commits \in [Ids -> Nat]
    /\ intent \in [Pods -> Specs]
    /\ pinned \subseteq (SecretRefs \X Nat \X Nat)
    /\ pruned \subseteq [r : R, prune : BOOLEAN, keep : BOOLEAN]

Pins(rs, g, sv) == {<<r, g[r], sv[r]>> : r \in {x \in SecretRefs : rs[x] # Absent}}

Init ==
    /\ res = BP1
    /\ gen = [r \in R |-> 1]
    /\ secret = 1
    /\ sver = [r \in R |-> IF r \in SecretRefs THEN 1 ELSE 0]
    /\ hist = <<BP0, BP1>>
    /\ keys = {}
    /\ leader \in InitialLeaders /\ deposed = leader
    /\ started = {} /\ allocated = {} /\ startFailures = 0 /\ rotationLog = <<>>
    /\ lchanges = 0 /\ stale = FALSE /\ staleRev = 0
    /\ props = {}
    /\ cst = [c \in C |-> "idle"]
    /\ cur = [c \in C |-> 0]
    /\ creq = [c \in C |-> NoPod]
    /\ planned = [c \in C |-> 0]
    /\ timeouts = 0 /\ dups = 0 /\ expirations = 0
    /\ entryLog = <<>>
    /\ audit = [hist |-> <<BP0, BP1>>, rows |-> BP1, keys |-> {}, answers |-> {},
                cas |-> TRUE, identicalApply |-> TRUE]
    /\ answers = {}
    /\ commits = [i \in Ids |-> 0]
    /\ intent = [p \in Pods |-> BP1[p]]
    /\ pinned = Pins(BP1, [r \in R |-> 1], [r \in R |-> IF r \in SecretRefs THEN 1 ELSE 0])
    /\ pruned = {}

Latest == Len(hist)

-----------------------------------------------------------------------------
(* Clients and the API handlers (Contracts: PUT /v1/blueprint, POST         *)
(* /v1/blueprint/plan | rollback, POST pods/{pod}:scale, secrets). A       *)
(* handler on the leader proposes; one on a deposed leader proposes into a *)
(* log that never commits, and the client learns nothing until that leader *)
(* notices (NoticeDeposed). Client choices: no fairness, no liveness rows. *)

ExpChoices(c) == {0} \cup (IF planned[c] > 0 THEN {planned[c]} ELSE {})

NewReq(c, kind, bp, prune, exp, k, pod, rep, base) ==
    [c |-> c, n |-> cur[c] + 1, version |-> secret, kind |-> kind, bp |-> bp, prune |-> prune,
     exp |-> exp, k |-> k, pod |-> pod, rep |-> rep, base |-> base]

Send(c, q, srv) ==
    /\ cst[c] = "idle" /\ cur[c] < MaxReq /\ q.kind \in Kinds[c]
    /\ cur' = [cur EXCEPT ![c] = @ + 1]
    /\ creq' = [creq EXCEPT ![c] = q]
    /\ planned' = IF cur'[c] = MaxReq THEN [planned EXCEPT ![c] = 0] ELSE planned
    /\ IF srv # deposed \/ ~stale
       THEN /\ props' = props \cup {[q |-> q, via |-> "orig"]}
            /\ cst' = [cst EXCEPT ![c] = "waiting"]
       ELSE /\ stale
            /\ cst' = [cst EXCEPT ![c] = "stale"]
            /\ UNCHANGED props
    /\ UNCHANGED <<committed, leaderv, timeouts, dups, ghostv, startv>>

\* B01: plan reads committed state and changes nothing committed.
Plan(c, srv) ==
    /\ cst[c] = "idle" /\ cur[c] < MaxReq /\ planned[c] = 0
    /\ planned' = [planned EXCEPT ![c] = IF srv # deposed \/ ~stale THEN Latest ELSE staleRev]
    /\ hist' = IF Mutant = "plan_writes_revision" THEN Append(hist, hist[Latest]) ELSE hist
    /\ UNCHANGED <<res, gen, sver, secret, keys, leaderv, props, cst, cur, creq, timeouts, dups, ghostv, startv>>

\* ApplyBlueprint { blueprint, expected_revision (If-Match), prune }
PutBlueprint(c, srv) ==
    \E bp \in Blueprints, prune \in BOOLEAN, exp \in ExpChoices(c) :
        Send(c, NewReq(c, "apply", bp, prune, exp, 0, NoPod, 0, NoSpec), srv)

\* Rollback { revision }, conditional on If-Match like an apply (design-bug fix
\* rollback_without_if_match, see README).
PostRollback(c, srv) ==
    \E k \in 1..Latest, exp \in ExpChoices(c) :
        Send(c, NewReq(c, "rollback", NoBp, FALSE, exp, k, NoPod, 0, NoSpec), srv)

\* POST pods/{pod}:scale. The handler reads the pod's spec (PutResource carries
\* a whole spec); the design-bug fix makes apply merge only the replicas.
PostScale(c, srv) ==
    \E p \in Pods, n \in Reps :
        /\ res[p] # Absent
        /\ Send(c, NewReq(c, "scale", NoBp, FALSE, 0, 0, p, n, res[p]), srv)

\* PutSecret { name, ciphertext }: a rotation.
PostSecret(c, srv) ==
    /\ "secret" \in Kinds[c]
    /\ Send(c, NewReq(c, "secret", NoBp, FALSE, 0, 0, NoPod, 0, NoSpec), srv)

\* Design-bug fix key_only_on_create: the key is honoured on every write.
KeyHonoured(q) == Mutant # "prefix_key_only_on_create" \/ q.kind = "rollback"
Seen(id) == \E e \in keys : e.id = id
Stored(id) == (CHOOSE e \in keys : e.id = id).resp

Answer(q, resp) == [id |-> <<q.c, q.n>>, kind |-> q.kind, exp |-> q.exp,
                    out |-> resp.out, rev |-> resp.rev, created |-> resp.created]
Unknown(q) == [id |-> <<q.c, q.n>>, kind |-> q.kind, exp |-> q.exp,
               out |-> "unknown", rev |-> 0, created |-> FALSE]

\* The retry submits the identical request. Retained key lookup happens during
\* apply, even when the expected revision is now stale.
Retry(c) ==
    LET q == creq[c] IN
    /\ cst[c] = "unknown"
    /\ props' = props \cup {[q |-> q, via |-> "retry"]}
    /\ cst' = [cst EXCEPT ![c] = "waiting"]
    /\ UNCHANGED <<committed, leaderv, cur, creq, planned, timeouts, dups, ghostv, startv>>

-----------------------------------------------------------------------------
(* apply (Architecture "Writes"): each Commit* applies one proposal in one *)
(* transaction and stores its response under its idempotency key.         *)

RequestId(q) == <<q.c, q.n>>

BpKinds == {"apply", "rollback"}

\* The independent serial contract uses the revision and the resource rows at
\* this log position. Its result checks the actual handler's reply and writes.
ExpectedBlueprintEntry(q, resp, newHistory, newRows) ==
    LET before == Len(hist)
        staleWrite == q.exp # 0 /\ q.exp # before
        missingTarget == q.kind = "rollback" /\ q.k > before
        content == IF q.kind = "apply" THEN q.bp
                   ELSE IF missingTarget THEN NoBp ELSE hist[q.k]
        append == q.kind = "rollback" \/ content # hist[before]
        dropOmitted == q.kind = "rollback" \/ q.prune
        expectedRows == [r \in R |->
            CASE content[r] # Absent -> content[r]
              [] dropOmitted /\ ~(r \in Vols /\ res[r].keep) -> Absent
              [] OTHER -> res[r]]
    IN IF staleWrite \/ missingTarget
       THEN /\ resp = [out |-> IF staleWrite THEN "conflict" ELSE "not_found",
                       rev |-> before, created |-> FALSE]
            /\ newHistory = hist /\ newRows = res
       ELSE /\ resp = [out |-> "success", rev |-> before + (IF append THEN 1 ELSE 0), created |-> append]
            /\ newHistory = IF append THEN Append(hist, content) ELSE hist
            /\ newRows = expectedRows

AuditDelivery(q, resp, mode, newHistory, newRows, replied) ==
    LET id == RequestId(q)
        retained == {entry \in audit.keys : entry.id = id}
        valid == IF retained # {}
                 THEN /\ mode = "replay" /\ [id |-> id, resp |-> resp] \in retained
                      /\ newHistory = hist /\ newRows = res
                 ELSE /\ mode = "fresh"
                      /\ IF q.kind \in BpKinds THEN ExpectedBlueprintEntry(q, resp, newHistory, newRows)
                         ELSE newHistory = hist
        noAppend == (mode = "fresh" /\ q.kind = "apply" /\ q.bp = hist[Len(hist)])
                    => newHistory = hist
    IN audit' = [hist |-> newHistory, rows |-> newRows,
                 keys |-> IF retained = {} THEN audit.keys \cup {[id |-> id, resp |-> resp]} ELSE audit.keys,
                 answers |-> IF replied THEN audit.answers \cup {Answer(q, resp)} ELSE audit.answers,
                 cas |-> audit.cas /\ valid, identicalApply |-> audit.identicalApply /\ noAppend]

ObserveDelivery(q, resp, mode, newHistory, newRows, isRetry, replied) ==
    IF RetainWitnessLog
    THEN entryLog' = Append(entryLog, [
             q |-> q, resp |-> resp, mode |-> mode, after |-> newHistory, rows |-> newRows,
             term |-> IF q.exp > 0 THEN lchanges ELSE 0,
             queued |-> IF mode = "fresh" /\ q.exp > 0
                        THEN {RequestId(p.q) : p \in {r \in props : r.q.exp = q.exp /\ r.q.c # q.c}}
                        ELSE {},
             replied |-> replied, retry |-> isRetry /\ q.exp > 0])
    ELSE UNCHANGED entryLog

RecordDelivery(q, resp, mode, newHistory, newRows, isRetry) ==
    LET replied == cst[q.c] = "waiting" /\ cur[q.c] = q.n IN
    /\ AuditDelivery(q, resp, mode, newHistory, newRows, replied)
    /\ ObserveDelivery(q, resp, mode, newHistory, newRows, isRetry, replied)

RecordEntry(q, resp, mode, newHistory, newRows) ==
    RecordDelivery(q, resp, mode, newHistory, newRows, FALSE)

\* Deliver the response if the client is still waiting on that request.
Reply(q, resp) ==
    IF cst[q.c] = "waiting" /\ cur[q.c] = q.n
    THEN /\ cst' = [cst EXCEPT ![q.c] = "idle"]
         /\ answers' = answers \cup {Answer(q, resp)}
    ELSE UNCHANGED <<cst, answers>>

\* A proposal whose key is already committed: the stored response, no effect.
CommitKnownKey(p) ==
    /\ p \in props
    /\ KeyHonoured(p.q) /\ Seen(<<p.q.c, p.q.n>>)
    /\ props' = props \ {p}
    /\ LET stored == Stored(RequestId(p.q))
           resp == IF Mutant = "prefix_cas_before_retained_key" /\ p.q.exp # 0 /\ p.q.exp # Latest
                   THEN [out |-> "conflict", rev |-> Latest, created |-> FALSE] ELSE stored
       IN /\ Reply(p.q, resp)
          /\ RecordDelivery(p.q, resp, "replay", hist, res, p.via = "retry")
    /\ UNCHANGED <<committed, leaderv, cur, creq, planned, timeouts, dups,
                   commits, intent, pinned, pruned, rotationLog, startv>>

Fresh(p) == p \in props /\ ~(KeyHonoured(p.q) /\ Seen(<<p.q.c, p.q.n>>))

\* B06: an omitted resource is deleted only with prune, a volume only when its
\* own `retain` is false.
PruneAllowed(prune) == IF Mutant = "prune_ignores_flag" THEN TRUE ELSE prune
VolumeDeletable(r) ==
    IF Mutant = "prune_deletes_volumes" THEN TRUE ELSE ~(r \in Vols /\ res[r].keep)
NewRes(bp, prune) ==
    [r \in R |-> IF bp[r] # Absent THEN bp[r]
                 ELSE IF res[r] # Absent /\ PruneAllowed(prune) /\ VolumeDeletable(r)
                      THEN Absent ELSE res[r]]

\* A spec change commits a new generation; a new generation of a pod that
\* references the secret fixes the current secret version (rule "Secrets").
NewGen(nr) == [r \in R |-> IF nr[r] # Absent /\ nr[r] # res[r] THEN gen[r] + 1 ELSE gen[r]]
NewSver(ng, sv) == [r \in R |-> IF r \in SecretRefs /\ ng[r] # gen[r] THEN sv ELSE sver[r]]

\* B02: If-Match. Design-bug fix rollback_without_if_match: rollback checks it too.
Conditional(q) == q.kind = "apply" \/ Mutant # "prefix_rollback_without_if_match"
ExpOK(q) == ~Conditional(q) \/ q.exp = 0 \/ q.exp = Latest

\* B05: an apply equal to the latest canonical revision adds no revision.
Creates(q, content) == q.kind = "rollback" \/ Mutant = "always_new_revision" \/ content # hist[Latest]

\* Write the desired content and reconcile live rows in the same log entry.
WriteContent(q, content, prune) ==
    LET nr == NewRes(content, prune)
        ng == NewGen(nr)
        ns == NewSver(ng, secret)
        cr == Creates(q, content)
        resp == [out |-> "success", rev |-> IF cr THEN Latest + 1 ELSE Latest, created |-> cr]
    IN /\ UNCHANGED <<rotationLog, startv>>
       /\ res' = nr /\ gen' = ng /\ sver' = ns
       /\ hist' = IF cr THEN
                     \* B07 mutant rollback_truncates: rollback moves the pointer back.
                     IF Mutant = "rollback_truncates" /\ q.kind = "rollback"
                     THEN SubSeq(hist, 1, q.k) ELSE Append(hist, content)
                  ELSE hist
       /\ keys' = keys \cup {[id |-> <<q.c, q.n>>, resp |-> resp]}
       /\ Reply(q, resp)
       /\ RecordEntry(q, resp, "fresh", hist', nr)
       /\ commits' = [commits EXCEPT ![<<q.c, q.n>>] = @ + 1]
       /\ intent' = [x \in Pods |-> IF content[x] # Absent THEN content[x] ELSE intent[x]]
       /\ pinned' = pinned \cup Pins(nr, ng, ns)
       /\ pruned' = pruned \cup
            {[r |-> r, prune |-> prune, keep |-> r \in Vols /\ res[r].keep] :
                r \in {x \in R : res[x] # Absent /\ nr[x] = Absent}}
       /\ UNCHANGED secret

Reject(q, out) ==
    LET resp == [out |-> out, rev |-> Latest, created |-> FALSE] IN
    /\ keys' = keys \cup {[id |-> <<q.c, q.n>>, resp |-> resp]}
    /\ Reply(q, resp)
    /\ RecordEntry(q, resp, "fresh", hist, res)
    /\ UNCHANGED <<res, gen, sver, secret, hist, commits, intent, pinned, pruned, rotationLog, startv>>

CommitApply(p) ==
    /\ Fresh(p) /\ p.q.kind = "apply"
    /\ props' = props \ {p}
    /\ IF ExpOK(p.q) THEN WriteContent(p.q, p.q.bp, p.q.prune) ELSE Reject(p.q, "conflict")
    /\ UNCHANGED <<leaderv, cur, creq, planned, timeouts, dups>>

\* Rule "Rollback": a new revision with the old content, never a pointer move.
CommitRollback(p) ==
    /\ Fresh(p) /\ p.q.kind = "rollback"
    /\ props' = props \ {p}
    /\ IF ExpOK(p.q) /\ p.q.k <= Latest
       THEN WriteContent(p.q, hist[p.q.k], TRUE)
       ELSE Reject(p.q, IF ExpOK(p.q) THEN "not_found" ELSE "conflict")
    /\ UNCHANGED <<leaderv, cur, creq, planned, timeouts, dups>>

\* B03: the imperative scale. Design-bug fix scale_full_spec: apply merges the
\* replicas into the committed spec instead of writing the handler's copy.
CommitScale(p) ==
    LET q == p.q
        r == q.pod
        ns == IF Mutant = "prefix_scale_full_spec"
              THEN [q.base EXCEPT !.rep = q.rep] ELSE [res[r] EXCEPT !.rep = q.rep]
        nr == [res EXCEPT ![r] = ns]
        ng == NewGen(nr)
        nv == NewSver(ng, secret)
        resp == [out |-> "success", rev |-> Latest, created |-> FALSE]
    IN
    /\ Fresh(p) /\ q.kind = "scale"
    /\ props' = props \ {p}
    /\ IF res[r] # Absent
       THEN /\ res' = nr /\ gen' = ng /\ sver' = nv
            /\ keys' = keys \cup {[id |-> <<q.c, q.n>>, resp |-> resp]}
            /\ Reply(q, resp)
            /\ RecordEntry(q, resp, "fresh", hist, nr)
            /\ commits' = [commits EXCEPT ![<<q.c, q.n>>] = @ + 1]
            /\ intent' = [intent EXCEPT ![r] = [@ EXCEPT !.rep = q.rep]]
            /\ pinned' = pinned \cup Pins(nr, ng, nv)
            /\ UNCHANGED <<secret, hist, pruned, rotationLog, startv>>
       ELSE Reject(q, "not_found")
    /\ UNCHANGED <<leaderv, cur, creq, planned, timeouts, dups>>

\* B08, rule "Secrets": a rotation commits a new generation of every pod that
\* references the secret, fixing the new version.
CommitSecret(p) ==
    LET q == p.q
        refs == {x \in SecretRefs : res[x] # Absent}
        ng == IF Mutant = "rotate_keeps_generation" THEN gen
              ELSE [r \in R |-> IF r \in refs THEN gen[r] + 1 ELSE gen[r]]
        version == IF Mutant = "handler_allocates_version" THEN q.version + 1 ELSE secret + 1
        nv == [r \in R |-> IF r \in refs THEN version ELSE sver[r]]
        resp == [out |-> "success", rev |-> Latest, created |-> FALSE]
    IN
    /\ Fresh(p) /\ q.kind = "secret"
    /\ props' = props \ {p}
    /\ secret' = version /\ rotationLog' = Append(rotationLog, version) /\ gen' = ng /\ sver' = nv
    /\ keys' = keys \cup {[id |-> <<q.c, q.n>>, resp |-> resp]}
    /\ Reply(q, resp)
    /\ RecordEntry(q, resp, "fresh", hist, res)
    /\ commits' = [commits EXCEPT ![<<q.c, q.n>>] = @ + 1]
    /\ pinned' = pinned \cup Pins(res, ng, nv)
    /\ UNCHANGED <<res, hist, intent, pruned, leaderv, cur, creq, planned, timeouts, dups, startv>>

-----------------------------------------------------------------------------
(* Faults, each with a budget.                                             *)

\* Duplicate request: the API delivers a request twice and it is proposed twice.
DuplicateRequest(p) ==
    /\ p \in props /\ p.via = "orig" /\ dups < MaxDuplicates
    /\ props' = props \cup {[p EXCEPT !.via = "dup"]}
    /\ dups' = dups + 1
    /\ UNCHANGED <<committed, leaderv, clientv, timeouts, ghostv, startv>>

\* Unknown outcome: the client gets no answer. The proposal may still commit.
ClientTimeout(c) ==
    /\ cst[c] = "waiting" /\ timeouts < MaxTimeouts
    /\ cst' = [cst EXCEPT ![c] = "unknown"]
    /\ answers' = answers \cup {Unknown(creq[c])}
    /\ timeouts' = timeouts + 1
    /\ UNCHANGED <<committed, leaderv, props, cur, creq, planned, dups,
                   commits, intent, pinned, pruned, rotationLog, startv>>

\* Leader change: each uncommitted proposal survives into the new leader's log
\* or is lost; clients connected to the old leader see an unknown outcome. The
\* deposed leader keeps serving its stale revision until it notices.
LeaderChange ==
    /\ lchanges < MaxLeaderChanges
    /\ lchanges' = lchanges + 1
    /\ stale' = TRUE /\ staleRev' = Latest
    /\ deposed' = leader
    \* With no transfer left, every successor forwards identically and only
    \* the deposed node can be stale. Use one representative of that class.
    /\ IF lchanges' = MaxLeaderChanges
       THEN leader' = Successor[leader]
       ELSE leader' \in Machines \ {leader}
    /\ \E keep \in SUBSET props : props' = keep
    /\ cst' = [c \in C |-> IF cst[c] = "waiting" THEN "unknown" ELSE cst[c]]
    /\ answers' = answers \cup {Unknown(creq[c]) : c \in {x \in C : cst[x] = "waiting"}}
    /\ UNCHANGED <<committed, cur, creq, planned, timeouts, dups,
                   commits, intent, pinned, pruned, rotationLog, startv>>

\* The deposed leader notices (heartbeat timeout) and fails what it holds.
NoticeDeposed ==
    /\ stale
    /\ stale' = FALSE /\ staleRev' = 0 /\ deposed' = leader
    /\ cst' = [c \in C |-> IF cst[c] = "stale" THEN "unknown" ELSE cst[c]]
    /\ answers' = answers \cup {Unknown(creq[c]) : c \in {x \in C : cst[x] = "stale"}}
    /\ UNCHANGED <<committed, leader, lchanges, props, cur, creq, planned,
                   timeouts, dups, commits, intent, pinned, pruned, rotationLog, startv>>

\* One selected record becomes eligible for expiry (>24h) in this untimed bound.
ExpireIdempotency ==
    /\ expirations < MaxExpirations
    /\ \E e \in keys :
        /\ keys' = keys \ {e}
        /\ expirations' = expirations + 1
        /\ commits' = [commits EXCEPT ![e.id] = 0]
        /\ audit' = [audit EXCEPT !.keys = @ \ {e}, !.cas = @ /\ e \in audit.keys]
        /\ IF RetainWitnessLog
           THEN LET is == {i \in 1..Len(entryLog) : RequestId(entryLog[i].q) = e.id
                                                 /\ entryLog[i].mode = "fresh"}
                    last == CHOOSE i \in is : \A j \in is : i >= j
                IN ObserveDelivery(entryLog[last].q, e.resp, "expire", hist, res, FALSE, FALSE)
           ELSE UNCHANGED entryLog
    /\ UNCHANGED <<res, gen, sver, secret, hist, leaderv, props, clientv, timeouts, dups,
                   answers, intent, pinned, pruned, rotationLog, startv>>

\* Every client is done: terminal stuttering, so deadlock checking stays on.
Finished ==
    /\ \A c \in C : cst[c] = "idle" /\ cur[c] = MaxReq
    /\ UNCHANGED vars

\* One named action per apply case, so coverage reports each.
ApplyKnownKey == \E p \in props : CommitKnownKey(p)
ApplyBlueprintCmd == \E p \in props : CommitApply(p)
ApplyRollbackCmd == \E p \in props : CommitRollback(p)
ApplyScaleCmd == \E p \in props : CommitScale(p)
ApplySecretCmd == \E p \in props : CommitSecret(p)
DuplicateAny == \E p \in props : DuplicateRequest(p)


\* Capture an allocation at its committed version; delayed launch can race a rotation.
AssignAllocation(p) ==
    /\ p \in Pins(res, gen, sver) \ allocated
    /\ allocated' = allocated \cup {p}
    /\ UNCHANGED <<committed, leaderv, clientv, props, timeouts, dups, ghostv, started, startFailures>>

RuntimeStart(p, i) ==
    LET x == <<p[1],p[2],p[3],i>> IN
    /\ x \notin started
    /\ started' = started \cup {x}
    /\ UNCHANGED <<committed, leaderv, clientv, props, timeouts, dups, ghostv, allocated, startFailures>>

RuntimeStartFailure(p) ==
    /\ startFailures < MaxStartFailures
    /\ startFailures' = startFailures + 1
    /\ UNCHANGED <<committed, leaderv, clientv, props, timeouts, dups, ghostv, started, allocated>>

WithoutLogEntry ==
    \/ Runtime /\ (\E p \in Pins(res, gen, sver) : AssignAllocation(p))
    \/ Runtime /\ (\E p \in allocated : RuntimeStartFailure(p) \/ \E i \in 1..2 : RuntimeStart(p,i))
    \/ \E c \in C :
        LET server == Ingress[c] IN
        Plan(c, server) \/ PutBlueprint(c, server) \/ PostRollback(c, server)
        \/ PostScale(c, server) \/ PostSecret(c, server)
    \/ \E c \in C : Retry(c) \/ ClientTimeout(c)
    \/ DuplicateAny
    \/ LeaderChange \/ NoticeDeposed
    \/ Finished

Next ==
    \/ WithoutLogEntry /\ UNCHANGED <<entryLog, audit, expirations>>
    \/ ExpireIdempotency
    \/ /\ (ApplyKnownKey \/ ApplyBlueprintCmd \/ ApplyRollbackCmd \/ ApplyScaleCmd \/ ApplySecretCmd)
       /\ UNCHANGED expirations

\* No liveness rows: no fairness.
Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------
(* Properties (register rows B02-B08).                                     *)

\* The control checks the inductive prefix summary at every reached state.
\* The full revision table is retained. The observation sequence is only a
\* trace aid for witnesses and plays no role in the safety invariant.
BeforeHistory(i) == IF i = 1 THEN <<BP0, BP1>> ELSE entryLog[i - 1].after
BeforeRows(i) == IF i = 1 THEN BP1 ELSE entryLog[i - 1].rows

CON006_NoLostUpdate ==
    /\ audit.cas
    /\ hist = audit.hist /\ res = audit.rows /\ keys = audit.keys
    /\ answers \ {a \in answers : a.out = "unknown"} = audit.answers

\* B03: the committed state of every pod is what a serial order of whole
\* commands (apply, rollback, scale of the replicas) gives: no mix of two writes.
CON007_AppliedAtomically == \A p \in Pods : res[p] # Absent => res[p] = intent[p]

\* B04: a retried request takes effect at most once while its key is retained.
RetryAppliesOnce == \A i \in Ids : commits[i] <= 1

\* B05: an apply never appends an identical canonical blueprint. A rollback
\* explicitly appends a revision even when it restores that content.
IDM007_IdenticalApplyAddsNoRevision == audit.identicalApply

\* B06.
COR032_NoPruneWithoutFlag == \A d \in pruned : d.prune
COR033_NoVolumeDeleteWithoutFlag == \A d \in pruned : d.r \in Vols => ~d.keep

\* B07: the revision history only grows by appending.
COR031_HistoryAppendOnly ==
    [][Len(hist') >= Len(hist) /\ SubSeq(hist', 1, Len(hist)) = hist]_hist

\* B08: each pod generation has one secret version.
CON018_OneSecretVersionPerGeneration ==
    /\ \A x, y \in pinned : (x[1] = y[1] /\ x[2] = y[2]) => x[3] = y[3]
    /\ \A x \in started : <<x[1],x[2],x[3]>> \in pinned

CON019_LastRotationWins ==
    /\ secret = Len(rotationLog) + 1
    /\ \A i \in 1..Len(rotationLog) : rotationLog[i] = i + 1

-----------------------------------------------------------------------------
(* Witness goal (B01): a client plans, then applies with If-Match on the   *)
(* planned revision, and that apply commits a new revision.               *)
ConditionalNoOpAtSameRevision ==
    \E a,b \in answers :
        /\ a.id # b.id /\ a.kind = "apply" /\ b.kind = "apply"
        /\ a.exp = b.exp /\ a.exp > 0
        /\ a.out = "success" /\ b.out = "success"
        /\ ~a.created /\ ~b.created

NotConditionalNoOpAtSameRevision == ~ConditionalNoOpAtSameRevision

OverlapAtRevision(i, j) ==
    LET a == entryLog[i]
        b == entryLog[j]
    IN /\ a.mode = "fresh" /\ b.mode = "fresh"
       /\ a.q.c # b.q.c /\ Ingress[a.q.c] # Ingress[b.q.c]
       /\ RequestId(b.q) \in a.queued
       /\ a.q.kind \in BpKinds /\ b.q.kind \in BpKinds
       /\ a.q.exp = b.q.exp /\ a.q.exp > 0

NoOpThenChange ==
    \E i \in 1..Len(entryLog) : \E j \in (i + 1)..Len(entryLog) :
        /\ OverlapAtRevision(i, j)
        /\ entryLog[i].resp.out = "success" /\ ~entryLog[i].resp.created
        /\ entryLog[j].resp.out = "success" /\ entryLog[j].resp.created
NotNoOpThenChange == ~NoOpThenChange

ChangeThenStaleNoOp ==
    \E i \in 1..Len(entryLog) : \E j \in (i + 1)..Len(entryLog) :
        /\ OverlapAtRevision(i, j)
        /\ entryLog[i].resp.out = "success" /\ entryLog[i].resp.created
        /\ entryLog[j].q.kind = "apply"
        /\ entryLog[j].q.bp = BeforeHistory(i)[entryLog[i].q.exp]
        /\ entryLog[j].resp.out = "conflict"
NotChangeThenStaleNoOp == ~ChangeThenStaleNoOp

LostResultReplayedAfterTransfer ==
    /\ timeouts > 0 /\ dups > 0
    /\ \E i \in 1..Len(entryLog) : \E j \in (i + 1)..Len(entryLog) :
        LET a == entryLog[i]
            b == entryLog[j]
        IN /\ a.mode = "fresh" /\ b.mode = "replay"
           /\ a.q = b.q /\ a.term # b.term /\ ~a.replied /\ b.replied /\ b.retry
           /\ a.resp.out = "success" /\ a.resp.created
           /\ b.q.exp > 0 /\ b.q.exp # Len(BeforeHistory(j))
           /\ Unknown(a.q) \in answers
           /\ Answer(b.q, b.resp) \in answers
NotLostResultReplayedAfterTransfer == ~LostResultReplayedAfterTransfer

ExpiredDuplicateRunsCAS ==
    \E i \in 1..Len(entryLog) : \E j \in (i + 1)..Len(entryLog) : \E k \in (j + 1)..Len(entryLog) :
        LET a == entryLog[i]
            b == entryLog[j]
            c == entryLog[k]
        IN /\ a.q = b.q /\ b.q = c.q /\ a.q.exp > 0
           /\ a.mode = "fresh" /\ b.mode = "expire" /\ c.mode = "fresh"
           /\ a.resp.out = "success" /\ a.resp.created /\ c.resp.out = "conflict"
NotExpiredDuplicateRunsCAS == ~ExpiredDuplicateRunsCAS

CanonicalApplyUndoesScale ==
    \E i \in 1..Len(entryLog) : \E j \in (i + 1)..Len(entryLog) :
        LET a == entryLog[i]
            b == entryLog[j]
        IN /\ a.q.kind = "scale" /\ b.q.kind = "apply"
           /\ b.q.exp = Len(a.after) /\ b.q.bp = a.after[Len(a.after)]
           /\ b.resp.out = "success" /\ ~b.resp.created
           /\ a.rows[a.q.pod].rep # b.rows[a.q.pod].rep
           /\ b.rows[a.q.pod] = b.q.bp[a.q.pod]
NotCanonicalApplyUndoesScale == ~CanonicalApplyUndoesScale

CanonicalApplyCanPrune ==
    \E i \in 1..Len(entryLog) :
        LET e == entryLog[i]
            rows == BeforeRows(i)
        IN /\ e.q.kind = "apply" /\ e.q.prune /\ e.q.exp > 0
           /\ e.resp.out = "success" /\ ~e.resp.created
           /\ \E r \in R : rows[r] # Absent /\ e.rows[r] = Absent
           /\ \E v \in Vols : rows[v] # Absent /\ rows[v].keep
                               /\ e.q.bp[v] = Absent /\ e.rows[v] = rows[v]
NotCanonicalApplyCanPrune == ~CanonicalApplyCanPrune

RollbackOfCurrentStillAppends ==
    \E i \in 1..Len(entryLog) :
        LET e == entryLog[i]
            h == BeforeHistory(i)
        IN /\ e.q.kind = "rollback" /\ e.q.exp > 0
           /\ e.q.k = Len(h) /\ e.resp.out = "success" /\ e.resp.created
           /\ Len(e.after) = Len(h) + 1 /\ e.after[Len(e.after)] = h[Len(h)]
NotRollbackOfCurrentStillAppends == ~RollbackOfCurrentStillAppends

COR028_PlanReadOnly == [][planned' # planned => UNCHANGED committed]_vars

RevisionAdvanced ==
    \E a \in answers : a.kind = "apply" /\ a.out = "success" /\ a.exp > 0 /\ a.created
NotRevisionAdvanced == ~RevisionAdvanced
=============================================================================
