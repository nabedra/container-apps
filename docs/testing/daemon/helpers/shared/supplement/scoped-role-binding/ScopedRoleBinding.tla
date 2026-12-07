-------------------------- MODULE ScopedRoleBinding ---------------------------
EXTENDS Integers

CONSTANTS Mode, Voters, Learner, Candidate, Member, Clients, Admin, MaxVersion,
          MembershipBudget, PartitionBudget, RestartBudget, SnapshotBudget, RestoreBudget, Mutant

VARIABLES role, tokens, origins, active, voters, learners, capable, membership,
          pending, backup, faults, isolated, observation

vars == <<role,tokens,origins,active,voters,learners,capable,membership,
          pending,backup,faults,isolated,observation>>
Peers == Voters \cup {Learner,Candidate}
Ingress == Voters \cup {Member}
Cohort == voters \cup learners
Slots == {"legacy","first","later"}
Versions == 0..MaxVersion
RoleType == [present:BOOLEAN, identity:Versions, tag:Versions, version:Versions, write:BOOLEAN]
BindingType == [Slots -> {-1} \cup Versions]
PendingType == [slot:Slots, version:Versions, membership:0..MembershipBudget]
Headers == {"legacy","1","other"}
NoPending == [slot |-> "legacy", version |-> 0, membership |-> 0]
NoObservation == [actual |-> "none", expected |-> "none", relation |-> "none"]
NoBackup == [captured |-> FALSE, active |-> FALSE, role |-> [present |-> FALSE, identity |-> 0,
                              tag |-> 0, version |-> 0, write |-> FALSE],
             tokens |-> [slot \in Slots |-> -1], origins |-> [slot \in Slots |-> -1]]

Init ==
    /\ role = [present |-> TRUE, identity |-> 1, tag |-> 0, version |-> 1, write |-> TRUE]
    /\ tokens = [slot \in Slots |-> IF slot = "legacy" THEN 0 ELSE -1]
    /\ origins = tokens /\ active = FALSE /\ voters = Voters /\ learners = {Learner}
    /\ capable = Voters /\ membership = 0 /\ pending = NoPending /\ backup = NoBackup
    /\ faults = [partition |-> 0, restart |-> 0, snapshot |-> 0, restore |-> 0,
                 restartedAfterRestore |-> FALSE]
    /\ isolated = {} /\ observation = NoObservation

Report(actual, expected, relation) ==
    observation' = [actual |-> actual, expected |-> expected, relation |-> relation]

UpgradePeer(node) ==
    /\ node \in Cohort \ capable /\ capable' = capable \cup {node}
    /\ UNCHANGED <<role,tokens,origins,active,voters,learners,membership,pending,backup,faults,isolated,observation>>

UpdateRole(client) ==
    /\ client = Admin /\ role.present /\ role.version < MaxVersion
    /\ role' = [role EXCEPT !.version = @ + 1, !.write = ~@,
                 !.tag = IF active /\ Mutant = "bind_to_edit_version" THEN role.version + 1 ELSE @]
    /\ UNCHANGED <<tokens,origins,active,voters,learners,capable,membership,pending,backup,faults,isolated,observation>>

DeleteRole(client) ==
    /\ client = Admin /\ role.present
    /\ role' = [role EXCEPT !.present = FALSE, !.tag = IF Mutant = "reuse_role_birth" THEN @ ELSE 0]
    /\ UNCHANGED <<tokens,origins,active,voters,learners,capable,membership,pending,backup,faults,isolated,observation>>

CreateRole(client) ==
    /\ client = Admin /\ ~role.present /\ role.version < MaxVersion
    /\ role' = [present |-> TRUE, identity |-> role.version + 1, version |-> role.version + 1,
                 tag |-> IF role.tag > 0 THEN role.tag ELSE IF active THEN role.version + 1 ELSE 0, write |-> TRUE]
    /\ UNCHANGED <<tokens,origins,active,voters,learners,capable,membership,pending,backup,faults,isolated,observation>>

ProposeScopedToken(client, slot) ==
    /\ client = Admin /\ pending = NoPending /\ role.present /\ tokens[slot] = -1
    /\ (slot = "first" \/ active)
    /\ LET checked == IF Mutant = "exclude_learner" THEN voters ELSE Cohort
       IN active \/ checked \subseteq (capable \ isolated)
    /\ pending' = [slot |-> slot, version |-> role.version, membership |-> membership]
    /\ UNCHANGED <<role,tokens,origins,active,voters,learners,capable,membership,backup,faults,isolated,observation>>

ApplyScopedToken ==
    /\ pending # NoPending
    /\ LET sameRole == role.present /\ role.version = pending.version
           sameMembership == membership = pending.membership
           valid == sameRole /\ sameMembership
           commit == role.present /\ (sameRole \/ Mutant = "skip_role_version")
                     /\ (sameMembership \/ Mutant = "skip_membership_index")
           tag == IF role.tag = 0 THEN role.version ELSE role.tag
           relation == CASE ~sameRole /\ ~sameMembership -> "stale_role_and_membership"
                         [] ~sameRole /\ sameMembership -> "stale_role"
                         [] sameRole /\ ~sameMembership -> "stale_membership"
                         [] OTHER -> "issue"
       IN /\ role' = IF commit THEN [role EXCEPT !.tag = tag] ELSE role
          /\ tokens' = IF commit THEN [tokens EXCEPT ![pending.slot] = tag] ELSE tokens
          /\ origins' = IF valid THEN [origins EXCEPT ![pending.slot] = role.identity] ELSE origins
          /\ active' = (active \/ commit)
          /\ IF ~valid \/ ~commit THEN Report(IF commit THEN "issued" ELSE "conflict", "conflict", relation)
             ELSE UNCHANGED observation
    /\ pending' = NoPending
    /\ UNCHANGED <<voters,learners,capable,membership,backup,faults,isolated>>

CheckPeerHandshake(header) == ~active \/ header = "1"

AddLearner(header) ==
    /\ Mode = "cluster" /\ Candidate \notin Cohort /\ membership < MembershipBudget
    /\ active \/ pending = NoPending
    /\ LET accepted == CheckPeerHandshake(header) \/ Mutant = "admit_incompatible"
       IN /\ learners' = IF accepted THEN learners \cup {Candidate} ELSE learners
          /\ capable' = IF accepted /\ header = "1" THEN capable \cup {Candidate} ELSE capable
          /\ membership' = IF accepted THEN membership + 1 ELSE membership
          /\ IF accepted /\ CheckPeerHandshake(header) THEN UNCHANGED observation
             ELSE Report(IF accepted THEN "accepted" ELSE "denied", "denied", "learn")
    /\ UNCHANGED <<role,tokens,origins,active,voters,pending,backup,faults,isolated>>

PromoteLearner(node) ==
    /\ Mode = "cluster" /\ node \in learners /\ membership < MembershipBudget
    /\ active \/ pending = NoPending
    /\ (~active \/ node \in capable)
    /\ voters' = voters \cup {node} /\ learners' = learners \ {node} /\ membership' = membership + 1
    /\ UNCHANGED <<role,tokens,origins,active,capable,pending,backup,faults,isolated,observation>>

CheckRaftExchange(header) ==
    /\ active
    /\ Report(IF CheckPeerHandshake(header) \/ Mutant = "accept_old_raft" THEN "accepted" ELSE "denied",
              IF header = "1" THEN "accepted" ELSE "denied", "raft")
    /\ UNCHANGED <<role,tokens,origins,active,voters,learners,capable,membership,pending,backup,faults,isolated>>

\* The preactivation lock serializes membership proposals. The modeled stale
\* index history is a request read before that lock or a later scoped issuance.
\* A supported process restart retains its decoder version and durable state.
RestartRaftPeer ==
    /\ faults.restart < RestartBudget
    /\ faults' = [faults EXCEPT !.restart = @ + 1, !.restartedAfterRestore = faults.restore > 0]
    /\ UNCHANGED <<role,tokens,origins,active,voters,learners,capable,membership,pending,backup,isolated,observation>>

PartitionIngress(node) ==
    /\ isolated = {} /\ faults.partition < PartitionBudget
    /\ isolated' = {node} /\ faults' = [faults EXCEPT !.partition = @ + 1]
    /\ UNCHANGED <<role,tokens,origins,active,voters,learners,capable,membership,pending,backup,observation>>

HealIngress ==
    /\ isolated # {} /\ isolated' = {}
    /\ UNCHANGED <<role,tokens,origins,active,voters,learners,capable,membership,pending,backup,faults,observation>>

InstallPreActivationSnapshot ==
    /\ Mode = "backup" /\ active /\ faults.snapshot < SnapshotBudget
    /\ LET kept == Mutant # "allow_legacy_snapshot"
       IN /\ active' = kept /\ Report(IF kept THEN "denied" ELSE "installed", "denied", "snapshot")
    /\ faults' = [faults EXCEPT !.snapshot = @ + 1]
    /\ UNCHANGED <<role,tokens,origins,voters,learners,capable,membership,pending,backup,isolated>>

CaptureBackup ==
    /\ Mode = "backup" /\ ~backup.captured
    /\ backup' = [captured |-> TRUE, active |-> active, role |-> role, tokens |-> tokens, origins |-> origins]
    /\ UNCHANGED <<role,tokens,origins,active,voters,learners,capable,membership,pending,faults,isolated,observation>>

RestoreFreshGroup ==
    /\ Mode = "backup" /\ backup.captured /\ faults.restore < RestoreBudget
    /\ role' = backup.role /\ active' = backup.active /\ origins' = backup.origins
    /\ tokens' = IF Mutant = "lose_restored_binding"
                 THEN [slot \in Slots |-> IF backup.tokens[slot] > 0 THEN 0 ELSE backup.tokens[slot]] ELSE backup.tokens
    /\ pending' = NoPending /\ faults' = [faults EXCEPT !.restore = @ + 1]
    /\ UNCHANGED <<voters,learners,capable,membership,backup,isolated,observation>>

ExpectedGrant(slot, via) ==
    IF via \in isolated THEN "unavailable"
    ELSE IF active /\ role.present /\ role.write /\ origins[slot] = role.identity THEN "allow" ELSE "denied"

CurrentGrant(slot, via) ==
    IF via \in isolated THEN "unavailable"
    ELSE IF role.present /\ role.write /\
            ((active /\ tokens[slot] > 0 /\ tokens[slot] = role.tag) \/
             (Mutant = "trust_legacy_name" /\ slot = "legacy")) THEN "allow"
    ELSE IF Mutant = "cache_old_member_grant" /\ via = Member /\ slot = "first" /\ tokens[slot] > 0 THEN "allow"
    ELSE "denied"

AuthorizeFromAppliedState(client, slot, via) ==
    /\ client \in Clients \ {Admin}
    /\ Report(CurrentGrant(slot, via), ExpectedGrant(slot, via), slot)
    /\ UNCHANGED <<role,tokens,origins,active,voters,learners,capable,membership,pending,backup,faults,isolated>>

Next ==
    /\ observation = NoObservation
    /\ \/ \E n \in Peers : UpgradePeer(n) \/ PromoteLearner(n)
       \/ \E c \in Clients : UpdateRole(c) \/ DeleteRole(c) \/ CreateRole(c)
       \/ \E c \in Clients, slot \in Slots : ProposeScopedToken(c, slot)
       \/ ApplyScopedToken
       \/ \E header \in Headers : AddLearner(header) \/ CheckRaftExchange(header)
       \/ \E n \in Ingress : PartitionIngress(n)
       \/ HealIngress \/ RestartRaftPeer \/ InstallPreActivationSnapshot \/ CaptureBackup \/ RestoreFreshGroup
       \/ \E c \in Clients, slot \in Slots, ingress \in Ingress : AuthorizeFromAppliedState(c, slot, ingress)

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ role \in RoleType /\ tokens \in BindingType /\ origins \in BindingType /\ active \in BOOLEAN
    /\ voters \subseteq Peers /\ learners \subseteq Peers /\ capable \subseteq Peers /\ isolated \subseteq Ingress
    /\ membership \in 0..MembershipBudget /\ pending \in PendingType
    /\ backup \in [captured:BOOLEAN, active:BOOLEAN, role:RoleType, tokens:BindingType, origins:BindingType]
    /\ faults \in [partition:0..PartitionBudget, restart:0..RestartBudget, snapshot:0..SnapshotBudget,
                  restore:0..RestoreBudget, restartedAfterRestore:BOOLEAN]
    /\ observation \in [actual:STRING, expected:STRING, relation:STRING]

SEC030_CurrentRoleBindingControlsEveryIngress ==
    /\ active => Cohort \subseteq capable
    /\ observation.actual = observation.expected

MixedCohortDefersActivation == ~active /\ Learner \in Cohort \ capable /\ role.version > 1 /\ pending = NoPending
StaleRoleIssueConflicts == observation.relation = "stale_role" /\ observation.actual = "conflict" /\ role.present
StaleMembershipIssueConflicts == observation.relation = "stale_membership" /\ observation.actual = "conflict"
RegrantFollowsPermissionEdit ==
    /\ role.present /\ role.version >= 3 /\ origins["first"] = 1 /\ role.identity = 1
    /\ tokens["first"] = 1
    /\ role.write /\ Member \notin isolated /\ CurrentGrant("first", Member) = "allow"
ForwardedRoleRemovalTakesEffect ==
    /\ active /\ role.present /\ ~role.write /\ origins["first"] = role.identity /\ isolated = {}
    /\ CurrentGrant("first", Member) = "denied"
    /\ \A n \in Voters : CurrentGrant("first", n) = "denied"
OldRoleDeniedAfterRecreation ==
    /\ origins["first"] > 0 /\ role.present /\ role.identity # origins["first"] /\ role.write
    /\ Member \notin isolated /\ CurrentGrant("first", Member) = "denied"
LegacyDeniedAfterRestore ==
    /\ active /\ backup.active /\ faults.restore > 0 /\ role = backup.role /\ role.present /\ role.write
    /\ Member \notin isolated /\ CurrentGrant("legacy", Member) = "denied" /\ CurrentGrant("first", Member) = "allow"
RestartKeepsAuthorization ==
    /\ active /\ backup.active /\ backup.tokens["first"] > 0
    /\ faults.restartedAfterRestore /\ role = backup.role /\ role.present /\ role.write
    /\ isolated = {} /\ CurrentGrant("first", Member) = "allow"
    /\ \A n \in Voters : CurrentGrant("first", n) = "allow"
RestoredRoleKeepsRetirement ==
    /\ active /\ backup.active /\ faults.restore > 0 /\ role = backup.role /\ role.present /\ role.write
    /\ backup.origins["first"] > 0 /\ backup.origins["first"] # role.identity
    /\ backup.origins["later"] = role.identity /\ Member \notin isolated
    /\ CurrentGrant("first", Member) = "denied" /\ CurrentGrant("later", Member) = "allow"
NewLearnerAndPromotion == active /\ Candidate \in voters \cap capable
OldSnapshotRefused == observation.relation = "snapshot" /\ observation.actual = "denied"

NotMixedCohortDefersActivation == ~MixedCohortDefersActivation
NotStaleRoleIssueConflicts == ~StaleRoleIssueConflicts
NotStaleMembershipIssueConflicts == ~StaleMembershipIssueConflicts
NotRegrantFollowsPermissionEdit == ~RegrantFollowsPermissionEdit
NotForwardedRoleRemovalTakesEffect == ~ForwardedRoleRemovalTakesEffect
NotOldRoleDeniedAfterRecreation == ~OldRoleDeniedAfterRecreation
NotLegacyDeniedAfterRestore == ~LegacyDeniedAfterRestore
NotRestartKeepsAuthorization == ~RestartKeepsAuthorization
NotRestoredRoleKeepsRetirement == ~RestoredRoleKeepsRetirement
NotNewLearnerAndPromotion == ~NewLearnerAndPromotion
NotOldSnapshotRefused == ~OldSnapshotRefused

=============================================================================
