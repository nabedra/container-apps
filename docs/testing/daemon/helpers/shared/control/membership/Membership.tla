---------------------------- MODULE Membership ----------------------------
(***************************************************************************)
(* Membership protocol of Nabedra Container Apps 1.0.0 (plans/1.0.0.md,   *)
(* "Design review", spec membership/Membership.tla, register rows M01-M10).*)
(*                                                                         *)
(* Models: join with install_id retries and token accounting (expiry,     *)
(* revocation, max_uses, concurrent joins on one token), address block    *)
(* assignment, voter promotion and replacement (one voter until three     *)
(* machines are enrolled, then three, plus up to two standby learners),   *)
(* drain and leave, forced removal, and SWIM output as an unreliable hint. *)
(*                                                                         *)
(* Raft is not re-modelled: committed state is one linearizable log and   *)
(* every Apply step is atomic and reads only committed state. A commit    *)
(* needs a quorum of the committed voter configuration. Proposals travel *)
(* in set channels, so they are delayed and race; what a proposal assumes *)
(* is re-checked inside apply, including proposals from the old leader.  *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets, Sequences

CONSTANTS
    Machines,         \* physical machines (installations)
    Enrolled,         \* sequence of machines enrolled at Init; Enrolled[1] ran nca init
    InitVoters,       \* committed voter configuration at Init
    InitLearners,     \* standby learners at Init (lagging: not caught up)
    MaxUses,          \* the join token's max_uses
    NumBlocks,        \* address blocks in the pod CIDR
    MaxAllocates,     \* workload: Allocate proposals the scheduler makes
    LeaveSet,         \* workload: machines the operator may ask to leave
    ForceSet,         \* workload: machines the operator may force-remove
    MaxLostReplies,   \* fault budget: lost join replies
    MaxDups,          \* fault budget: duplicated join requests or replies
    MaxJoinCrashes,   \* fault budget: a joiner crashes mid-join
    MaxVoterCrashes,  \* fault budget: a voter (or standby) crashes
    MaxSuspicions,    \* fault budget: SWIM suspects a voter (false suspicion)
    MaxLeaderChanges,
    Mutant            \* "none" in the baselines, a mutant name in mutants/*.cfg

VARIABLES
    \* --- each machine, durable (local.db) ---
    iid,       \* generation of the install_id the machine persisted; install_id = <<m, iid[m]>>
    jst,       \* joiner phase: idle, joining, hasId (identity + cert persisted), joined, rejected, gone
    ident,     \* machine identity it persisted from a join reply (0 = none)
    \* --- each machine, process ---
    up,        \* the daemon is running
    caught,    \* a voter or learner has replicated the log (the leader sees its acks)
    \* --- committed state (the Raft log, state.db) ---
    table,     \* the machine table: Ids -> record
    tokUses,   \* uses_left of the join token
    revoked,   \* the join token is revoked
    voters,    \* committed voter configuration
    learners,  \* standby learners
    allocs,    \* machines that hold allocations
    \* --- leader in memory ---
    now,       \* the leader's clock: 0 before the token's expires_at, 1 after
    suspect,   \* SWIM hints: voters SWIM currently suspects
    \* --- channels ---
    jprop,     \* RegisterMachine proposals
    rep,       \* join replies in flight to joiners
    aprop,     \* Allocate proposals
    vprop,     \* voter configuration changes proposed by the leader
    \* --- fault and workload counters ---
    lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested

vars == <<iid, jst, ident, up, caught, table, tokUses, revoked, voters, learners,
          allocs, now, suspect, jprop, rep, aprop, vprop,
          lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

-----------------------------------------------------------------------------
(* Helpers *)

EnrolledSet == {Enrolled[i] : i \in DOMAIN Enrolled}
Joiners == Machines \ EnrolledSet
Ids == 1..(Len(Enrolled) + Cardinality(Joiners) + 1)
Blocks == 1..NumBlocks
Gens == 0..MaxJoinCrashes
JPhases == {"idle", "joining", "hasId", "joined", "rejected", "gone"}
MStates == {"None", "Active", "Leaving", "Removed"}

Rec == [m : Machines, g : Gens, blk : 0..NumBlocks, st : MStates,
        joined : BOOLEAN, forced : BOOLEAN, ok : BOOLEAN, viaTok : BOOLEAN]
NoRec == [m |-> Enrolled[1], g |-> 0, blk |-> 0, st |-> "None",
          joined |-> FALSE, forced |-> FALSE, ok |-> TRUE, viaTok |-> FALSE]

Live(S) == {v \in S : up[v] /\ caught[v]}
\* A configuration has a quorum when a majority of it is live and caught up.
Quorum(S) == S # {} /\ 2 * Cardinality(Live(S)) > Cardinality(S)
\* Caught up as the leader sees it: running and acknowledging the log.
CaughtUp(l) == up[l] /\ caught[l]

Held(i) == table[i].st \in {"Active", "Leaving"}
UsedBlocks == {table[i].blk : i \in {j \in Ids : Held(j)}}
FreeBlocks == Blocks \ UsedBlocks
MinFree == IF FreeBlocks = {} THEN 0 ELSE CHOOSE b \in FreeBlocks : \A c \in FreeBlocks : b <= c
FreeIds == {i \in Ids : table[i].st = "None"}
NextId == CHOOSE i \in FreeIds : \A j \in FreeIds : i <= j
RecsOf(m, g) == {i \in Ids : table[i].st # "None" /\ table[i].m = m /\ table[i].g = g}

\* The record of the identity a machine holds.
St(m) == IF ident[m] = 0 THEN "None" ELSE table[ident[m]].st
JoinedActive == {m \in Machines : ident[m] # 0 /\ table[ident[m]].st = "Active" /\ table[ident[m]].joined}
\* Voters: one until three machines are enrolled, then three.
Desired == IF Cardinality(JoinedActive) >= 3 THEN 3 ELSE 1

Reply == [m : Machines, g : Gens, res : {"ok", "rej", "gone"}, id : 0..Len(Enrolled) + Cardinality(Joiners) + 1]
JProp == [m : Machines, g : Gens, ts : 0..1, blk : 0..NumBlocks, uok : BOOLEAN]
VProp == [out : SUBSET Machines, in : SUBSET Machines]

TypeOK ==
    /\ iid \in [Machines -> Gens]
    /\ jst \in [Machines -> JPhases]
    /\ ident \in [Machines -> 0..Len(Enrolled) + Cardinality(Joiners) + 1]
    /\ up \in [Machines -> BOOLEAN]
    /\ caught \in [Machines -> BOOLEAN]
    /\ table \in [Ids -> Rec]
    /\ tokUses \in 0..MaxUses
    /\ revoked \in BOOLEAN
    /\ voters \subseteq Machines /\ learners \subseteq Machines
    /\ allocs \subseteq Machines
    /\ now \in 0..1
    /\ suspect \subseteq Machines
    /\ jprop \subseteq JProp
    /\ rep \subseteq Reply
    /\ aprop \subseteq Machines
    /\ vprop \subseteq VProp
    /\ lost \in 0..MaxLostReplies /\ dups \in 0..MaxDups
    /\ jcrashes \in 0..MaxJoinCrashes /\ vcrashes \in 0..MaxVoterCrashes
    /\ susps \in 0..MaxSuspicions /\ nallocs \in 0..MaxAllocates
    /\ leader \in Machines /\ elections \in 0..MaxLeaderChanges
    /\ promoted \subseteq Machines /\ forceRequested \subseteq Ids

IdxOf(m) == CHOOSE i \in DOMAIN Enrolled : Enrolled[i] = m

Init ==
    /\ iid = [m \in Machines |-> 0]
    /\ jst = [m \in Machines |-> IF m \in EnrolledSet THEN "joined" ELSE "idle"]
    /\ ident = [m \in Machines |-> IF m \in EnrolledSet THEN IdxOf(m) ELSE 0]
    /\ up = [m \in Machines |-> TRUE]
    /\ caught = [m \in Machines |-> m \in InitVoters]
    /\ table = [i \in Ids |-> IF i <= Len(Enrolled)
                               THEN [m |-> Enrolled[i], g |-> 0, blk |-> i, st |-> "Active",
                                     joined |-> TRUE, forced |-> FALSE, ok |-> TRUE, viaTok |-> FALSE]
                               ELSE NoRec]
    /\ tokUses = MaxUses
    /\ revoked = FALSE
    /\ voters = InitVoters
    /\ learners = InitLearners
    /\ allocs = {}
    /\ now = 0
    /\ suspect = {}
    /\ jprop = {} /\ rep = {} /\ aprop = {} /\ vprop = {}
    /\ lost = 0 /\ dups = 0 /\ jcrashes = 0 /\ vcrashes = 0 /\ susps = 0 /\ nallocs = 0
    /\ leader \in InitVoters /\ elections = 0 /\ promoted = {} /\ forceRequested = {}

-----------------------------------------------------------------------------
(* Joiner (Trust model: "Join is retry-safe"; Protocol rules: Join). G21.  *)
(* The joiner persists its install_id before its first request.            *)

\* The joiner's request, handled by the leader's API handler: it stamps its
\* clock into the entry and proposes RegisterMachine. blk and uok are what the
\* leader's in-memory index shows; apply re-checks both. (Abstraction: sending
\* and the handler are one step.)
JoinProp(m) == [m |-> m, g |-> iid[m], ts |-> now, blk |-> MinFree, uok |-> tokUses > 0]

\* Operator: sudo nca join. No fairness.
StartJoin(m) ==
    /\ jst[m] = "idle" /\ up[m]
    /\ jst' = [jst EXCEPT ![m] = "joining"]
    /\ jprop' = jprop \cup {JoinProp(m)}
    /\ UNCHANGED <<iid, ident, up, caught, table, tokUses, revoked, voters, learners, allocs,
                   now, suspect, rep, aprop, vprop, lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

\* The joiner's retry timer resends its request, possibly through another
\* member, when it has no answer (a duplicate models a retry racing the first).
RetryJoin(m) ==
    /\ jst[m] = "joining" /\ up[m]
    /\ ~\E p \in jprop : p.m = m
    /\ ~\E x \in rep : x.m = m
    /\ jprop' = jprop \cup {JoinProp(m)}
    /\ UNCHANGED <<iid, jst, ident, up, caught, table, tokUses, revoked, voters, learners, allocs,
                   now, suspect, rep, aprop, vprop, lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

\* A reply reaches the joiner. Only a joiner still joining under the same
\* install_id acts on it; anything else is discarded. keep = a duplicate.
ReceiveReply(x, keep) ==
    /\ x \in rep /\ up[x.m]
    /\ keep => dups < MaxDups
    /\ LET m == x.m
           act == jst[m] = "joining" /\ x.g = iid[m]
       IN /\ jst' = IF act
                    THEN [jst EXCEPT ![m] = CASE x.res = "ok" -> "hasId"
                                              [] x.res = "rej" -> "rejected"
                                              [] OTHER -> "gone"]
                    ELSE jst
          /\ ident' = IF act /\ x.res = "ok" THEN [ident EXCEPT ![m] = x.id] ELSE ident
    /\ rep' = IF keep THEN rep ELSE rep \ {x}
    /\ dups' = IF keep THEN dups + 1 ELSE dups
    /\ UNCHANGED <<iid, up, caught, table, tokUses, revoked, voters, learners, allocs,
                   now, suspect, jprop, aprop, vprop, lost, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

\* The joiner's first peer call with its machine certificate marks it joined,
\* or is answered gone when its record was removed (Boot fencing).
FirstPeerCall(m) ==
    /\ jst[m] = "hasId" /\ up[m]
    /\ Quorum(voters)
    /\ IF table[ident[m]].st = "Removed"
       THEN /\ jst' = [jst EXCEPT ![m] = "gone"]
            /\ UNCHANGED table
       ELSE /\ jst' = [jst EXCEPT ![m] = "joined"]
            /\ table' = [table EXCEPT ![ident[m]].joined = TRUE]
    /\ UNCHANGED <<iid, ident, up, caught, tokUses, revoked, voters, learners, allocs,
                   now, suspect, jprop, rep, aprop, vprop, lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

\* An enrolled machine whose record was removed calls a peer with its old
\* identity: it is answered gone, removes its containers and stops (M08).
PeerCallGone(m) ==
    /\ jst[m] = "joined" /\ up[m]
    /\ St(m) = "Removed"
    /\ jst' = [jst EXCEPT ![m] = "gone"]
    /\ up' = [up EXCEPT ![m] = FALSE]
    /\ UNCHANGED <<iid, ident, caught, table, tokUses, revoked, voters, learners, allocs,
                   now, suspect, jprop, rep, aprop, vprop, lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

-----------------------------------------------------------------------------
(* Leader: join handling (Protocol rules: Time, Join; Networking: block).  *)
(* G21, BlocksDisjoint, NoJoinWithoutValidToken, TokenUsesBounded.         *)

\* apply(RegisterMachine). The token is checked and charged once per
\* install_id, when the record is first committed. A retry for a registered
\* install_id returns the same identity until the machine is joined, even if
\* the token expired or ran out; a revoked token rejects retries as well.
\* keep = a duplicated request: the same request is applied again later.
ApplyReg(p, keep) ==
    /\ p \in jprop
    /\ Quorum(voters)
    /\ keep => dups < MaxDups
    /\ jprop' = IF keep THEN jprop ELSE jprop \ {p}
    /\ dups' = IF keep THEN dups + 1 ELSE dups
    /\ LET ex == IF Mutant = "register_without_dedup" THEN {} ELSE RecsOf(p.m, p.g)
           i == CHOOSE j \in ex : TRUE
           R(res, id) == [m |-> p.m, g |-> p.g, res |-> res, id |-> id]
       IN IF ex # {}
          THEN \* a retry for a registered install_id
               IF table[i].st = "Removed"
               THEN IF Mutant = "reregister_removed"
                    THEN /\ table' = [table EXCEPT ![i].st = "Active"]
                         /\ rep' = rep \cup {R("ok", i)}
                         /\ UNCHANGED tokUses
                    ELSE /\ rep' = rep \cup {R("gone", 0)}
                         /\ UNCHANGED <<table, tokUses, leader, elections, promoted, forceRequested>>
               ELSE IF revoked \/ table[i].joined
               THEN /\ rep' = rep \cup {R("rej", 0)}
                    /\ UNCHANGED <<table, tokUses, leader, elections, promoted, forceRequested>>
               ELSE IF Mutant = "retry_spends_token"
               THEN IF tokUses > 0
                    THEN /\ tokUses' = tokUses - 1
                         /\ rep' = rep \cup {R("ok", i)}
                         /\ UNCHANGED table
                    ELSE /\ rep' = rep \cup {R("rej", 0)}
                         /\ UNCHANGED <<table, tokUses, leader, elections, promoted, forceRequested>>
               ELSE /\ rep' = rep \cup {R("ok", i)}
                    /\ UNCHANGED <<table, tokUses, leader, elections, promoted, forceRequested>>
          ELSE \* first registration of this install_id
               LET usesOk == IF Mutant = "uses_checked_at_proposal" THEN p.uok ELSE tokUses > 0
                   blk == IF Mutant = "block_from_proposal" THEN p.blk ELSE MinFree
                   valid == ~revoked /\ p.ts < 1 /\ tokUses > 0
               IN IF ~revoked /\ (p.ts < 1 \/ Mutant = "no_expiry_check") /\ usesOk /\ blk # 0 /\ FreeIds # {}
                  THEN /\ table' = [table EXCEPT ![NextId] =
                                      [m |-> p.m, g |-> p.g, blk |-> blk, st |-> "Active",
                                       joined |-> FALSE, forced |-> FALSE, ok |-> valid, viaTok |-> TRUE]]
                       /\ tokUses' = IF tokUses > 0 THEN tokUses - 1 ELSE 0
                       /\ rep' = rep \cup {R("ok", NextId)}
                  ELSE /\ rep' = rep \cup {R("rej", 0)}
                       /\ UNCHANGED <<table, tokUses, leader, elections, promoted, forceRequested>>
    /\ UNCHANGED <<iid, jst, ident, up, caught, revoked, voters, learners, allocs,
                   now, suspect, aprop, vprop, lost, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

-----------------------------------------------------------------------------
(* Operator commands and the leader's clock (Protocol rules: Time, Machine *)
(* state, Voters). No fairness on any of them.                             *)

\* The leader's clock passes the token's expires_at.
Tick ==
    /\ now = 0 /\ now' = 1
    /\ UNCHANGED <<iid, jst, ident, up, caught, table, tokUses, revoked, voters, learners, allocs,
                   suspect, jprop, rep, aprop, vprop, lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

\* nca token revoke.
RevokeToken ==
    /\ ~revoked /\ Quorum(voters)
    /\ revoked' = TRUE
    /\ UNCHANGED <<iid, jst, ident, up, caught, table, tokUses, voters, learners, allocs,
                   now, suspect, jprop, rep, aprop, vprop, lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

\* nca machine leave: SetMachineState(Leaving). It drains first; the voter
\* change and the removal follow.
RequestLeave(m) ==
    /\ m \in LeaveSet
    /\ ident[m] # 0
    /\ table[ident[m]].st = "Active" /\ table[ident[m]].joined
    /\ Quorum(voters)
    /\ table' = [table EXCEPT ![ident[m]].st = "Leaving"]
    /\ UNCHANGED <<iid, jst, ident, up, caught, tokUses, revoked, voters, learners, allocs,
                   now, suspect, jprop, rep, aprop, vprop, lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

\* nca machine leave --force: RemoveMachine{force}. The operator asserts the
\* machine is gone (down) or the record never became joined. Removing a voter
\* needs a quorum of the remaining voters. Allocation rows are deleted.
ForceRemove(i) ==
    /\ table[i].st \in {"Active", "Leaving"}
    /\ LET m == table[i].m
       IN /\ m \in ForceSet
          /\ (~up[m] \/ ~table[i].joined)
          /\ forceRequested' = forceRequested \cup {i}
          /\ m \in voters => Quorum(voters \ {m})
          /\ Quorum(voters)
          /\ table' = IF Mutant = "force_requires_joined" /\ ~table[i].joined THEN table
                        ELSE [table EXCEPT ![i].st = "Removed", ![i].forced = TRUE]
          /\ voters' = voters \ {m}
          /\ learners' = learners \ {m}
          /\ allocs' = allocs \ {m}
    /\ UNCHANGED <<iid, jst, ident, up, caught, tokUses, revoked,
                   now, suspect, jprop, rep, aprop, vprop, lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted>>

-----------------------------------------------------------------------------
(* Allocations, only as far as M07 needs (Protocol rules: Machine state,   *)
(* Release). LeaveOnlyWhenEmpty.                                            *)

\* The scheduler proposes Allocate from its index: the machine looked eligible.
ProposeAllocate(m) ==
    /\ nallocs < MaxAllocates
    /\ m \in JoinedActive
    /\ aprop' = aprop \cup {m}
    /\ nallocs' = nallocs + 1
    /\ UNCHANGED <<iid, jst, ident, up, caught, table, tokUses, revoked, voters, learners, allocs,
                   now, suspect, jprop, rep, vprop, lost, dups, jcrashes, vcrashes, susps, leader, elections, promoted, forceRequested>>

\* apply(Allocate) checks eligibility itself: joined and Active.
ApplyAllocate(m) ==
    /\ m \in aprop
    /\ Quorum(voters)
    /\ aprop' = aprop \ {m}
    /\ allocs' = IF m \in JoinedActive \/ Mutant = "allocate_ignores_state"
                 THEN allocs \cup {m} ELSE allocs
    /\ UNCHANGED <<iid, jst, ident, up, caught, table, tokUses, revoked, voters, learners,
                   now, suspect, jprop, rep, vprop, lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

\* Drain: the machine reports its containers removed and the allocation rows
\* are deleted.
ReleaseAllocs(m) ==
    /\ m \in allocs /\ up[m]
    /\ St(m) = "Leaving"
    /\ Quorum(voters)
    /\ allocs' = allocs \ {m}
    /\ UNCHANGED <<iid, jst, ident, up, caught, table, tokUses, revoked, voters, learners,
                   now, suspect, jprop, rep, aprop, vprop, lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

\* RemoveMachine{force: false}: a leaving machine that is no longer a voter
\* and holds no allocation.
RemoveMachine(m) ==
    /\ St(m) = "Leaving"
    /\ m \notin voters
    /\ m \notin allocs
    /\ Quorum(voters)
    /\ table' = [table EXCEPT ![ident[m]].st = "Removed"]
    /\ learners' = learners \ {m}
    /\ UNCHANGED <<iid, jst, ident, up, caught, tokUses, revoked, voters, allocs,
                   now, suspect, jprop, rep, aprop, vprop, lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

-----------------------------------------------------------------------------
(* Voters (Architecture: Voters; Protocol rules: Voters). G09.             *)
(* The leader's membership loop proposes one change at a time per entry;  *)
(* OpenRaft's change_membership commits it. The commit re-checks the      *)
(* proposal against the committed configuration and the leader's current  *)
(* replication state, atomically with the commit.                          *)

\* Keep up to two warm standbys.
AddLearner(m) ==
    /\ m \in JoinedActive
    /\ m \notin voters \cup learners
    /\ Cardinality(learners) < 2
    /\ Quorum(voters)
    /\ learners' = learners \cup {m}
    /\ caught' = [caught EXCEPT ![m] = FALSE]
    /\ UNCHANGED <<iid, jst, ident, up, table, tokUses, revoked, voters, allocs,
                   now, suspect, jprop, rep, aprop, vprop, lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

\* Replication brings a learner (or a lagging voter) up to date.
CatchUp(m) ==
    /\ m \in learners \cup voters
    /\ up[m] /\ ~caught[m]
    /\ caught' = [caught EXCEPT ![m] = TRUE]
    /\ UNCHANGED <<iid, jst, ident, up, table, tokUses, revoked, voters, learners, allocs,
                   now, suspect, jprop, rep, aprop, vprop, lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

\* Promote a caught-up learner while there are fewer voters than desired.
PromoteLearner(l) ==
    /\ l \in learners
    /\ Cardinality(voters) < Desired
    /\ St(l) = "Active" /\ (CaughtUp(l) \/ Mutant = "promote_lagging")
    /\ [out |-> {}, in |-> {l}] \notin vprop
    /\ vprop' = vprop \cup {[out |-> {}, in |-> {l}]}
    /\ UNCHANGED <<iid, jst, ident, up, caught, table, tokUses, revoked, voters, learners, allocs,
                   now, suspect, jprop, rep, aprop, lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

\* A leaving voter is replaced by a caught-up standby first; without one it is
\* removed if the remaining voters keep a quorum. A SWIM hint plays no part.
Leaving(v) ==
    \/ St(v) = "Leaving"
    \/ Mutant = "replace_suspected" /\ v \in suspect

Standbys == {l \in learners : CaughtUp(l) /\ St(l) = "Active"}

ReplaceLeavingVoter(v) ==
    /\ v \in voters /\ Leaving(v)
    /\ \E p \in ({[out |-> {v}, in |-> {s}] : s \in {x \in Standbys : Mutant # "never_replace_leaving_voter"}}
                 \cup (IF Standbys = {} /\ Quorum(voters \ {v})
                       THEN {[out |-> {v}, in |-> {}]} ELSE {})) :
         /\ p \notin vprop
         /\ vprop' = vprop \cup {p}
    /\ UNCHANGED <<iid, jst, ident, up, caught, table, tokUses, revoked, voters, learners, allocs,
                   now, suspect, jprop, rep, aprop, lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

\* Commit a voter change. The re-check: what it removes is still a voter,
\* what it adds is still a caught-up learner, a promotion is still needed,
\* and a removal without replacement still leaves a quorum. Otherwise the
\* change is dropped and the loop proposes again from the new configuration.
VoterChangeOk(p) ==
    LET new == (voters \ p.out) \cup p.in
    IN /\ p.out \subseteq voters
       /\ p.in \subseteq learners
       /\ \A l \in p.in : St(l) = "Active" /\ (CaughtUp(l) \/ Mutant = "promote_lagging")
       /\ p.out = {} => Cardinality(voters) < Desired
       /\ p.in = {} => (Quorum(new)
                         /\ (Standbys = {} \/ Mutant = "prefix_remove_skips_new_standby"))

CommitVoterChange(p) ==
    /\ p \in vprop
    /\ Quorum(voters)
    /\ vprop' = vprop \ {p}
    /\ promoted' = IF VoterChangeOk(p) /\ p.out # {} /\ p.in # {} THEN promoted \cup p.out ELSE promoted
    /\ IF VoterChangeOk(p) \/ Mutant = "voter_change_unchecked"
       THEN /\ voters' = (voters \ p.out) \cup p.in
            /\ learners' = learners \ p.in
       ELSE UNCHANGED <<voters, learners>>
    /\ UNCHANGED <<iid, jst, ident, up, caught, table, tokUses, revoked, allocs,
                   now, suspect, jprop, rep, aprop, lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, forceRequested>>

-----------------------------------------------------------------------------
(* SWIM (Architecture: "liveness hints only, never authoritative"). M05.   *)

\* SWIM suspects a voter; when the voter is up the hint is false.
SwimSuspect(m) ==
    /\ m \in voters /\ m \notin suspect
    /\ susps < MaxSuspicions
    /\ suspect' = suspect \cup {m}
    /\ susps' = susps + 1
    /\ UNCHANGED <<iid, jst, ident, up, caught, table, tokUses, revoked, voters, learners, allocs,
                   now, jprop, rep, aprop, vprop, lost, dups, jcrashes, vcrashes, nallocs, leader, elections, promoted, forceRequested>>

\* The suspected machine refutes the suspicion.
SwimRefute(m) ==
    /\ m \in suspect /\ up[m]
    /\ suspect' = suspect \ {m}
    /\ UNCHANGED <<iid, jst, ident, up, caught, table, tokUses, revoked, voters, learners, allocs,
                   now, jprop, rep, aprop, vprop, lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

-----------------------------------------------------------------------------
(* Faults, each with a budget.                                             *)

LoseReply(x) ==
    /\ x \in rep /\ lost < MaxLostReplies
    /\ rep' = rep \ {x}
    /\ lost' = lost + 1
    /\ UNCHANGED <<iid, jst, ident, up, caught, table, tokUses, revoked, voters, learners, allocs,
                   now, suspect, jprop, aprop, vprop, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

\* A joiner crashes mid-join. Its install_id is on disk.
\* Mutant fresh_install_id: the install_id is kept in memory until the join
\* completes, so the restarted joiner uses a new one.
JoinerCrash(m) ==
    /\ jst[m] \in {"joining", "hasId"} /\ up[m]
    /\ jcrashes < MaxJoinCrashes
    /\ up' = [up EXCEPT ![m] = FALSE]
    /\ iid' = IF Mutant = "fresh_install_id" /\ jst[m] = "joining"
              THEN [iid EXCEPT ![m] = iid[m] + 1] ELSE iid
    /\ jcrashes' = jcrashes + 1
    /\ UNCHANGED <<jst, ident, caught, table, tokUses, revoked, voters, learners, allocs,
                   now, suspect, jprop, rep, aprop, vprop, lost, dups, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

\* systemd Restart=always restarts a crashed joiner; it resumes its join.
JoinerRestart(m) ==
    /\ ~up[m] /\ jst[m] \in {"idle", "joining", "hasId"}
    /\ up' = [up EXCEPT ![m] = TRUE]
    /\ UNCHANGED <<iid, jst, ident, caught, table, tokUses, revoked, voters, learners, allocs,
                   now, suspect, jprop, rep, aprop, vprop, lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

\* A voter or standby crashes. Its Raft log is durable.
VoterCrash(m) ==
    /\ m \in voters \cup learners /\ up[m]
    /\ vcrashes < MaxVoterCrashes
    /\ up' = [up EXCEPT ![m] = FALSE]
    /\ vcrashes' = vcrashes + 1
    /\ UNCHANGED <<iid, jst, ident, caught, table, tokUses, revoked, voters, learners, allocs,
                   now, suspect, jprop, rep, aprop, vprop, lost, dups, jcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

\* An enrolled machine comes back (no fairness: healing is not assumed).
MachineRestart(m) ==
    /\ ~up[m] /\ jst[m] = "joined"
    /\ up' = [up EXCEPT ![m] = TRUE]
    /\ UNCHANGED <<iid, jst, ident, caught, table, tokUses, revoked, voters, learners, allocs,
                   now, suspect, jprop, rep, aprop, vprop, lost, dups, jcrashes, vcrashes, susps, nallocs, leader, elections, promoted, forceRequested>>

-----------------------------------------------------------------------------

\* Nothing is in flight: the run may stop here (explicit terminal stuttering,
\* so deadlock checking stays on).
Done ==
    /\ jprop = {} /\ aprop = {} /\ vprop = {}
    /\ UNCHANGED vars

ChangeLeader(m) ==
    /\ m # leader /\ up[m] /\ Quorum(voters) /\ elections < MaxLeaderChanges
    /\ leader' = m /\ elections' = elections + 1
    /\ UNCHANGED <<iid, jst, ident, up, caught, table, tokUses, revoked, voters, learners,
                   allocs, now, suspect, jprop, rep, aprop, vprop, lost, dups, jcrashes, vcrashes,
                   susps, nallocs, promoted, forceRequested>>

Next ==
    \/ \E m \in Machines :
        \/ StartJoin(m) \/ RetryJoin(m) \/ FirstPeerCall(m) \/ PeerCallGone(m)
        \/ RequestLeave(m) \/ ProposeAllocate(m) \/ ApplyAllocate(m) \/ ReleaseAllocs(m)
        \/ RemoveMachine(m) \/ AddLearner(m) \/ CatchUp(m) \/ PromoteLearner(m)
        \/ ReplaceLeavingVoter(m) \/ SwimSuspect(m) \/ SwimRefute(m)
        \/ JoinerCrash(m) \/ JoinerRestart(m) \/ VoterCrash(m) \/ MachineRestart(m)
    \/ \E x \in rep, keep \in BOOLEAN : ReceiveReply(x, keep)
    \/ \E p \in jprop, keep \in BOOLEAN : ApplyReg(p, keep)
    \/ \E p \in vprop : CommitVoterChange(p)
    \/ \E i \in Ids : ForceRemove(i)
    \/ \E x \in rep : LoseReply(x)
    \/ Tick \/ RevokeToken
    \/ \E m \in voters : ChangeLeader(m)
    \/ Done

Spec == Init /\ [][Next]_vars

\* Fairness: only the mechanisms the frozen liveness table lists for M10.
\* - RetryJoin, FirstPeerCall: the joiner's retry timer (join request, then
\*   its first peer call with the machine certificate);
\* - JoinerRestart: systemd Restart=always restarting a crashed joiner;
\* - ApplyRegFor: the leader handling a delivered request (API handler and
\*   commit; the handler is folded into the joiner's send);
\* - ReceiveReplyFor: delivery of the reply to a retried request (TCP and the
\*   retry). Duplication, loss, crashes and operator commands are not fair.
ApplyRegFor(m) == \E p \in jprop : p.m = m /\ ApplyReg(p, FALSE)
ReceiveReplyFor(m) == \E x \in rep : x.m = m /\ ReceiveReply(x, FALSE)

Fairness ==
    \A m \in Joiners :
        /\ WF_vars(RetryJoin(m))
        /\ WF_vars(FirstPeerCall(m))
        /\ WF_vars(JoinerRestart(m))
        /\ WF_vars(ApplyRegFor(m))
        /\ WF_vars(ReceiveReplyFor(m))

LiveSpec == Spec /\ Fairness

-----------------------------------------------------------------------------
(* Properties *)

\* M02, M03 (G21): one machine identity per installation. Every record of a
\* physical machine and the identity it persisted are one and the same.
G21_OneIdentityPerInstall ==
    \A m \in Machines :
        Cardinality({i \in Ids : table[i].st # "None" /\ table[i].m = m}
                    \cup (IF ident[m] = 0 THEN {} ELSE {ident[m]})) <= 1

\* M02, M08: no two machines that hold a block hold the same one; a block is
\* free again only once its machine is Removed.
BlocksDisjoint ==
    \A i, j \in Ids : (i # j /\ Held(i) /\ Held(j)) => table[i].blk # table[j].blk

\* M04: a record is created only while the token is valid (not revoked, not
\* expired at the stamped time, a use left).
NoJoinWithoutValidToken ==
    \A i \in Ids : table[i].st # "None" => table[i].ok

\* M04: the token registers at most max_uses machines.
TokenUsesBounded ==
    Cardinality({i \in Ids : table[i].st # "None" /\ table[i].viaTok}) <= MaxUses

\* M05: a voter leaves the configuration only after an operator committed
\* its leave (Leaving) or its forced removal (Removed); never on a hint.
NoVoterChangeFromHintAlone ==
    [][\A v \in voters \ voters' : ident[v] # 0 /\ table'[ident[v]].st \in {"Leaving", "Removed"}]_vars

\* M06 (G09): no step that changes the committed voter configuration takes
\* the cluster from having a quorum of live, caught-up voters to not having
\* one. Crashes do not change the configuration, so they may take it away.
G09_QuorumPreserved ==
    [][(voters' # voters /\ Quorum(voters)) => (Quorum(voters))']_vars

\* M07: a machine removed by a (non-forced) leave holds no allocation.
LeaveOnlyWhenEmpty ==
    \A i \in Ids : (table[i].st = "Removed" /\ ~table[i].forced) => table[i].m \notin allocs

\* M08: a removed record stays removed.
RemovedStaysRemoved ==
    [][\A i \in Ids : table[i].st = "Removed" => table'[i].st = "Removed"]_vars

\* M10: a joiner whose join started ends enrolled, or rejected with no record
\* (token never valid for it) or with its token revoked, or answered gone
\* after a forced removal, while it is up and a quorum exists.
NoRecordFor(m) == \A i \in Ids : ~(table[i].st # "None" /\ table[i].m = m)
JoinDone(m) ==
    \/ jst[m] = "joined"
    \/ jst[m] = "gone"
    \/ jst[m] = "rejected" /\ (NoRecordFor(m) \/ revoked)
JHealthy(m) == up[m] /\ Quorum(voters)
JoinEventuallyCompletes ==
    \A m \in Joiners : (jst[m] = "joining" /\ JHealthy(m)) ~> (JoinDone(m) \/ ~JHealthy(m))

-----------------------------------------------------------------------------
(* Witness goals *)

\* M01: init, then two joins: three voters.
ThreeVoters == Cardinality(voters) = 3
NotThreeVoters == ~ThreeVoters

\* M09 (G02): the init machine has left and the cluster still has a quorum.
ClusterServesWithoutInitMachine ==
    /\ table[1].st = "Removed"
    /\ Quorum(voters)
NotClusterServesWithoutInitMachine == ~ClusterServesWithoutInitMachine


CON002_LeaveOnlyWhenEmpty == LeaveOnlyWhenEmpty
COO013_PromoteOnlyCaughtUp ==
    [][\A l \in voters' \ voters : CaughtUp(l)]_vars
COO015_NoVoterChangeFromHintAlone == NoVoterChangeFromHintAlone
COO016_QuorumPreserved == G09_QuorumPreserved
REC010_NeverJoinedRemovable ==
    \A i \in forceRequested : table[i].st = "Removed" /\ table[i].m \notin JoinedActive

ReconcileLeaving == \E v \in voters : ReplaceLeavingVoter(v)
CommitMembership == \E p \in vprop : CommitVoterChange(p)
ReconcileRemoval == \E m \in Machines : RemoveMachine(m)
VoterLiveSpec == Spec /\ WF_vars(ReconcileLeaving) /\ WF_vars(CommitMembership)
                      /\ WF_vars(ReconcileRemoval)
VoterLeaveReady(m) == St(m) = "Leaving" /\ m \in voters /\ Cardinality(voters) = 3
                     /\ up[m] /\ Quorum(voters) /\ Standbys # {} /\ m \notin allocs
COO014_LeavingVoterReplaced ==
    \A m \in LeaveSet : VoterLeaveReady(m) ~>
        ((m \in promoted /\ St(m) = "Removed" /\ Cardinality(voters) = 3)
          \/ ~up[m] \/ ~Quorum(voters) \/ vcrashes > 0)

DelayedPlacementAcrossLeaderChange ==
    elections > 0 /\ \E m \in aprop : St(m) = "Removed"
NotDelayedPlacementAcrossLeaderChange == ~DelayedPlacementAcrossLeaderChange
=============================================================================
