-------------------------- MODULE AdminPageProvenance -------------------------
EXTENDS Integers, FiniteSets

CONSTANTS Nodes, Clients, Learner, Mode, RestartBudget, ReplaceBudget,
          PartitionBudget, SnapshotBudget, RestoreBudget, DelayBudget, Mutant

VARIABLES group, epoch, applied, membership, census, capable, admitted, proof,
          isolated, faults, held, checked, issued, scopeCheck

vars == <<group, epoch, applied, membership, census, capable, admitted, proof,
          isolated, faults, held, checked, issued, scopeCheck>>

\* The voter quorum and authenticated transport are abstract. The lagged copy
\* of the activation marker is durable, while discovery and serving admission
\* describe the currently running incarnations. A census revision covers any
\* change to their authenticated identities, including same-member restart.
Groups == 1..(1 + RestoreBudget)
Epochs == 0..(1 + RestoreBudget)
NoProof == [group |-> 0, membership |-> 0, census |-> 0]
EmptyHeld == [phase |-> "none", client |-> 0, node |-> 0, group |-> 0, epoch |-> 0]
FaultNames == {"restart", "replace", "partition", "snapshot", "delay"}
Budgets == [restart |-> RestartBudget, replace |-> ReplaceBudget,
            partition |-> PartitionBudget, snapshot |-> SnapshotBudget, delay |-> DelayBudget]
NoCheck == [kind |-> "none", node |-> 0, offered |-> -1, actual |-> "", expected |-> ""]
OKCheck == [NoCheck EXCEPT !.kind = "ok"]

Namespaces == {"cluster_a", "cluster_b", "daemon_local"}
Routes == {"apps", "events", "machines", "pod_a_instances", "pod_b_instances"}
FiltersFor(route) == CASE route = "events" -> {"types_ab", "types_ba_dup", "types_ac"}
                         [] route = "machines" -> {"label_prod", "label_prod_and_stage"}
                         [] OTHER -> {"none"}
Filters == UNION {FiltersFor(route) : route \in Routes}
Styles == {"direct", "relay"}
Formats == {"signed", "tampered", "truncated", "unknown_version", "untrusted", "raw"}
CanonicalFilter(filter) == IF filter = "types_ba_dup" THEN "types_ab" ELSE filter
SigningKeys == 1..2
LimitInputs == {"default", "one", "cap", "oversized", "zero", "negative", "decimal", "text"}
NoIssuer == [namespace |-> "", route |-> "", filter |-> "", key |-> 0,
             client |-> 0, node |-> 0, style |-> "", limit |-> 0]
NoScopeCheck == [kind |-> "none", relation |-> "none", actual |-> "", expected |-> ""]

Init ==
    /\ group = 1 /\ epoch = 0
    /\ applied = [n \in Nodes |-> [group |-> 1, epoch |-> 0]]
    /\ membership = 0 /\ census = 0
    /\ capable = Nodes \ {Learner} /\ admitted = Nodes /\ proof = NoProof
    /\ isolated = {} /\ faults = [f \in FaultNames |-> 0]
    /\ held = EmptyHeld /\ checked = NoCheck
    /\ issued = NoIssuer /\ scopeCheck = NoScopeCheck

DiscoverPeerCapability ==
    /\ LET peers == IF Mutant = "omit_learner" THEN Nodes \ {Learner} ELSE Nodes
       IN peers \subseteq (capable \cap admitted) \ isolated
    /\ epoch = 0 /\ proof # [group |-> group, membership |-> membership, census |-> census]
    /\ proof' = [group |-> group, membership |-> membership, census |-> census]
    /\ UNCHANGED <<group, epoch, applied, membership, census, capable, admitted,
                   isolated, faults, held, checked, issued, scopeCheck>>

ApplyPaginationActivation ==
    /\ epoch = 0 /\ proof.group = group
    /\ proof.membership = membership \/ Mutant = "ignore_membership_position"
    /\ proof.census = census \/ Mutant \in {"ignore_incarnation", "ignore_membership_position"}
    /\ epoch' = IF group > 1 /\ Mutant = "reuse_restore_epoch" THEN group - 1 ELSE group
    /\ UNCHANGED <<group, applied, membership, census, capable, admitted, proof,
                   isolated, faults, held, checked, issued, scopeCheck>>

MayAdmit(newBinary) ==
    \/ (group = 1 /\ epoch = 0) \/ newBinary \/ Mutant = "admit_old_after_activation"

UpgradePeer(n) ==
    /\ n \notin capable
    /\ capable' = capable \cup {n} /\ admitted' = admitted \cup {n}
    /\ census' = census + 1
    /\ UNCHANGED <<group, epoch, applied, membership, proof, isolated, faults,
                   held, checked, issued, scopeCheck>>

RestartPeer(n, newBinary) ==
    /\ faults.restart < RestartBudget
    /\ capable' = (capable \ {n}) \cup (IF newBinary THEN {n} ELSE {})
    /\ admitted' = (admitted \ {n}) \cup (IF MayAdmit(newBinary) THEN {n} ELSE {})
    /\ census' = census + 1 /\ faults' = [faults EXCEPT !.restart = @ + 1]
    /\ UNCHANGED <<group, epoch, applied, membership, proof, isolated, held, checked, issued, scopeCheck>>

ReplaceServingMember(n, newBinary) ==
    /\ faults.replace < ReplaceBudget
    /\ capable' = (capable \ {n}) \cup (IF newBinary THEN {n} ELSE {})
    /\ admitted' = (admitted \ {n}) \cup (IF MayAdmit(newBinary) THEN {n} ELSE {})
    /\ applied' = [applied EXCEPT ![n] = [group |-> 0, epoch |-> 0]]
    /\ membership' = membership + 1 /\ census' = census + 1
    /\ faults' = [faults EXCEPT !.replace = @ + 1]
    /\ UNCHANGED <<group, epoch, proof, isolated, held, checked, issued, scopeCheck>>

PartitionPeer(n) ==
    /\ faults.partition < PartitionBudget /\ isolated = {}
    /\ isolated' = {n} /\ faults' = [faults EXCEPT !.partition = @ + 1]
    /\ UNCHANGED <<group, epoch, applied, membership, census, capable, admitted, proof,
                   held, checked, issued, scopeCheck>>

HealPeer ==
    /\ isolated # {} /\ isolated' = {}
    /\ UNCHANGED <<group, epoch, applied, membership, census, capable, admitted, proof,
                   faults, held, checked, issued, scopeCheck>>

ApplyReplicaProgress(n) ==
    /\ n \in admitted \ isolated /\ applied[n] # [group |-> group, epoch |-> epoch]
    /\ applied' = [applied EXCEPT ![n] = [group |-> group, epoch |-> epoch]]
    /\ UNCHANGED <<group, epoch, membership, census, capable, admitted, proof,
                   isolated, faults, held, checked, issued, scopeCheck>>

InstallLaggedSnapshot(n) ==
    /\ faults.snapshot < SnapshotBudget /\ n \in admitted \ isolated
    /\ applied[n].group = group /\ applied[n].epoch > 0
    /\ \E sender \in (admitted \ isolated) \ {n} : applied[sender].group = group /\ applied[sender].epoch = 0
    /\ LET installed == IF Mutant = "downgrade_snapshot" THEN 0 ELSE applied[n].epoch
       IN /\ applied' = [applied EXCEPT ![n].epoch = installed]
          /\ checked' = IF installed = applied[n].epoch THEN checked ELSE
                [kind |-> "snapshot", node |-> n, offered |-> 0, actual |-> "downgrade", expected |-> "reject"]
    /\ faults' = [faults EXCEPT !.snapshot = @ + 1]
    /\ UNCHANGED <<group, epoch, membership, census, capable, admitted, proof, isolated,
                   held, issued, scopeCheck>>

RestoreFreshGroup ==
    /\ group < 1 + RestoreBudget /\ epoch > 0
    /\ group' = group + 1 /\ epoch' = 0 /\ proof' = NoProof
    /\ admitted' = admitted \cap capable
    /\ UNCHANGED <<applied, membership, census, capable, isolated, faults,
                   held, checked, issued, scopeCheck>>

\* -1 means the endpoint cannot serve at the required read position. 0 is the
\* legacy decoder. Positive values are signed decoder epochs. A new process
\* with a legacy marker asks the quorum for its read position.
ServingEpoch(n) ==
    IF n \notin admitted THEN -1
    ELSE IF applied[n].group # group /\ Mutant # "ignore_group_fence" THEN -1
    ELSE IF applied[n].epoch > 0 THEN applied[n].epoch
    ELSE IF group > 1 /\ epoch = 0 THEN -1
    ELSE IF n \notin capable \/ Mutant = "stale_local_mode" THEN 0
    ELSE IF n \in isolated THEN -1
    ELSE epoch

\* The public response abstracts the token of a page with further results.
PageOutcome(mode, offered, allowRaw) ==
    IF mode = -1 THEN "unavailable"
    ELSE IF offered # -1 /\ offered # mode /\ ~(allowRaw /\ offered = 0) THEN "invalid"
    ELSE IF mode = 0 THEN "legacy"
    ELSE IF mode = 1 THEN "signed_1"
    ELSE "signed_new_epoch"

OracleOutcome(n, offered) ==
    IF \/ n \notin admitted
       \/ applied[n].group # group
       \/ group > 1 /\ epoch = 0
       \/ n \in isolated /\ n \in capable /\ applied[n].epoch = 0
    THEN "unavailable"
    ELSE PageOutcome(epoch, offered, FALSE)

RespondToPage(n, offered) == PageOutcome(ServingEpoch(n), offered, Mutant = "accept_legacy_active")

ListProtocolPage(n, offered) ==
    LET actual == RespondToPage(n, offered)
        expected == OracleOutcome(n, offered)
    IN /\ checked' = IF actual = expected THEN OKCheck ELSE
             [kind |-> "page", node |-> n, offered |-> offered, actual |-> actual, expected |-> expected]
       /\ UNCHANGED <<group, epoch, applied, membership, census, capable, admitted,
                      proof, isolated, faults, held, issued, scopeCheck>>

HoldPageResponse(client, n) ==
    /\ held = EmptyHeld /\ faults.delay < DelayBudget /\ ServingEpoch(n) = 0
    /\ held' = [phase |-> "held", client |-> client, node |-> n, group |-> group, epoch |-> epoch]
    /\ faults' = [faults EXCEPT !.delay = @ + 1]
    /\ UNCHANGED <<group, epoch, applied, membership, census, capable, admitted, proof,
                   isolated, checked, issued, scopeCheck>>

DeliverPageResponse ==
    /\ held.phase = "held"
    /\ held' = [held EXCEPT !.phase = IF held.group = group THEN "delivered" ELSE "discarded"]
    /\ UNCHANGED <<group, epoch, applied, membership, census, capable, admitted, proof,
                   isolated, faults, checked, issued, scopeCheck>>

ProtocolNext ==
    \/ /\ checked = NoCheck
       /\ \/ DiscoverPeerCapability \/ ApplyPaginationActivation \/ HealPeer \/ RestoreFreshGroup
          \/ \E n \in Nodes : UpgradePeer(n) \/ ApplyReplicaProgress(n) \/ PartitionPeer(n)
                                \/ InstallLaggedSnapshot(n)
          \/ \E n \in Nodes, newBinary \in BOOLEAN : RestartPeer(n, newBinary) \/ ReplaceServingMember(n, newBinary)
          \/ \E client \in Clients, n \in Nodes : HoldPageResponse(client, n)
          \/ \E n \in Nodes, offered \in {-1} \cup Epochs : ListProtocolPage(n, offered)
    \/ DeliverPageResponse

\* A signed input denotes one issued tuple. No client can create an additional
\* valid tag; the untrusted envelope classes exercise decode rejection.
IssueSignedPage(client, node, namespace, route, filter, key, style, limit) ==
    /\ issued = NoIssuer /\ scopeCheck = NoScopeCheck
    /\ issued' = [namespace |-> namespace, route |-> route, filter |-> filter,
                  key |-> key, client |-> client, node |-> node, style |-> style, limit |-> limit]
    /\ UNCHANGED <<group, epoch, applied, membership, census, capable, admitted,
                   proof, isolated, faults, held, checked, scopeCheck>>

ListScopedPage(client, node, namespace, route, filter, key, style, limit, format) ==
    /\ issued # NoIssuer /\ scopeCheck = NoScopeCheck
    /\ LET sameFilter == CanonicalFilter(issued.filter) = CanonicalFilter(filter)
           actual == /\ format = "signed" \/ (format = "untrusted" /\ Mutant = "trust_unissued")
                     /\ issued.namespace = namespace \/ Mutant = "omit_namespace"
                     /\ issued.route = route \/ Mutant = "omit_route"
                     /\ sameFilter \/ Mutant = "omit_filter"
                     /\ issued.key = key \/ Mutant = "omit_key"
                     /\ Mutant # "bind_ingress" \/ (node = issued.node /\ style = issued.style)
           expected == /\ format = "signed" /\ issued.namespace = namespace /\ issued.route = route
                       /\ sameFilter /\ issued.key = key
           sameRoute == issued.route = route
           sameNamespace == issued.namespace = namespace
           sameKey == issued.key = key
           relation == CASE format # "signed" /\ sameRoute /\ sameNamespace /\ sameKey /\ sameFilter -> format
                         [] format # "signed" -> "several_differences"
                         [] ~sameNamespace /\ sameRoute /\ sameKey /\ sameFilter ->
                                 IF "daemon_local" \in {issued.namespace, namespace}
                                 THEN "other_namespace" ELSE "other_cluster"
                         [] ~sameRoute /\ sameNamespace /\ sameKey /\ sameFilter -> "other_route"
                         [] ~sameFilter /\ sameNamespace /\ sameRoute /\ sameKey ->
                                 IF filter = "label_prod" /\ issued.filter = "label_prod_and_stage"
                                 THEN "contradictory_filter" ELSE "other_filter"
                         [] ~sameKey /\ sameNamespace /\ sameRoute /\ sameFilter -> "other_key"
                         [] /\ expected /\ node # issued.node /\ client # issued.client /\ style # issued.style
                            /\ limit # issued.limit /\ filter # issued.filter -> "equivalent_cross_ingress"
                         [] OTHER -> IF expected THEN "same" ELSE "several_differences"
       IN scopeCheck' = [kind |-> "scope", relation |-> relation,
                        actual |-> IF actual THEN "ok" ELSE "invalid",
                        expected |-> IF expected THEN "ok" ELSE "invalid"]
    /\ UNCHANGED <<group, epoch, applied, membership, census, capable, admitted,
                   proof, isolated, faults, held, checked, issued>>

PageLimit(input) ==
    IF input = "default" \/ (input = "zero" /\ Mutant = "zero_is_default") THEN "default"
    ELSE IF input \in {"zero", "negative", "decimal", "text"} THEN "invalid"
    ELSE IF input = "oversized" THEN "cap" ELSE input

ExpectedLimits == [default |-> "default", one |-> "one", cap |-> "cap", oversized |-> "cap",
                   zero |-> "invalid", negative |-> "invalid", decimal |-> "invalid", text |-> "invalid"]

ValidatePageLimit(input) ==
    /\ scopeCheck' = [kind |-> "limit", relation |-> input, actual |-> PageLimit(input),
                      expected |-> ExpectedLimits[input]]
    /\ UNCHANGED <<group, epoch, applied, membership, census, capable, admitted,
                   proof, isolated, faults, held, checked, issued>>

ScopeNext ==
    /\ scopeCheck = NoScopeCheck
    /\ \/ IF issued = NoIssuer THEN
             \E client \in Clients, node \in Nodes, namespace \in Namespaces, route \in Routes,
                key \in SigningKeys, style \in Styles, limit \in {1, 2} :
                 \E filter \in FiltersFor(route) : IssueSignedPage(client, node, namespace, route, filter, key, style, limit)
          ELSE
             \E client \in Clients, node \in Nodes, namespace \in Namespaces, route \in Routes,
                key \in SigningKeys, style \in Styles, limit \in {1, 2}, format \in Formats :
                 \E filter \in FiltersFor(route) : ListScopedPage(client, node, namespace, route, filter, key, style, limit, format)
       \/ \E input \in LimitInputs : ValidatePageLimit(input)

Next == IF Mode = "protocol" THEN ProtocolNext ELSE ScopeNext
Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ group \in Groups /\ epoch \in Epochs
    /\ applied \in [Nodes -> [group : Groups \cup {0}, epoch : Epochs]]
    /\ membership \in 0..ReplaceBudget /\ census \in 0..(Cardinality(Nodes) * (1 + RestartBudget + ReplaceBudget))
    /\ capable \subseteq Nodes /\ admitted \subseteq Nodes /\ isolated \subseteq Nodes
    /\ proof \in {NoProof} \cup [group : Groups, membership : 0..membership, census : 0..census]
    /\ faults \in [FaultNames -> 0..(RestartBudget + ReplaceBudget + PartitionBudget + SnapshotBudget + DelayBudget)]
    /\ \A f \in FaultNames : faults[f] <= Budgets[f]
    /\ held \in {EmptyHeld} \cup [phase : {"held", "delivered", "discarded"}, client : Clients,
                                node : Nodes, group : Groups, epoch : Epochs]
    /\ checked \in {NoCheck, OKCheck} \cup [kind : {"page", "snapshot"}, node : Nodes,
                   offered : Epochs \cup {-1}, actual : STRING, expected : STRING]
    /\ issued \in {NoIssuer} \cup [namespace : Namespaces, route : Routes, filter : Filters,
                                 key : SigningKeys, client : Clients, node : Nodes, style : Styles, limit : {1, 2}]
    /\ scopeCheck \in [kind : {"none", "scope", "limit"}, relation : STRING, actual : STRING, expected : STRING]

EDGE008_PageTokenProvenance ==
    /\ epoch > 0 => epoch = group /\ admitted \subseteq capable
    /\ held.phase # "none" => held.epoch = 0 /\ held.group = 1
    /\ checked.actual = checked.expected
    /\ scopeCheck.actual = scopeCheck.expected

EquivalentCrossIngress == scopeCheck.relation = "equivalent_cross_ingress" /\ scopeCheck.actual = "ok"
ForeignClusterRejected == scopeCheck.relation = "other_cluster" /\ scopeCheck.actual = "invalid"
UntrustedEnvelopeRejected == scopeCheck.relation = "untrusted" /\ scopeCheck.actual = "invalid"
LocalNamespaceRejected == scopeCheck.relation = "other_namespace" /\ scopeCheck.actual = "invalid"
ContradictoryFilterRejected ==
    /\ scopeCheck.relation = "contradictory_filter"
    /\ scopeCheck.actual = "invalid"
OldPeerServesLegacy ==
    /\ epoch = 0 /\ group = 1 /\ Learner \in admitted \ capable /\ held.node = Learner
    /\ held.phase = "delivered"
DelayedLegacyResponse ==
    /\ epoch = 1 /\ group = 1 /\ held.phase = "delivered"
    /\ \E other \in Clients \ {held.client}, node \in Nodes \ {held.node} :
        RespondToPage(node, 0) = "invalid"
StaleVoterFenced ==
    /\ epoch = 1 /\ group = 1
    /\ \E node \in (Nodes \ {Learner}) \cap isolated \cap capable \cap admitted :
        /\ applied[node].group = group /\ applied[node].epoch = 0
        /\ RespondToPage(node, 0) = "unavailable"
RollbackAdmissionDenied ==
    /\ epoch > 0 /\ faults.restart > 0 /\ Nodes \ admitted # {}
MembershipAndIncarnationChanged ==
    /\ epoch > 0 /\ membership > 0 /\ faults.restart > 0 /\ proof.census = census
RestoreRejectsOldEpoch ==
    /\ group > 1 /\ epoch = group
    /\ \E node \in Nodes :
        /\ applied[node].group = group /\ PageOutcome(ServingEpoch(node), 1, FALSE) = "invalid"
        /\ PageOutcome(ServingEpoch(node), group, FALSE) = "signed_new_epoch"
RestoreFencesOldProcess ==
    /\ group > 1 /\ epoch = 0
    /\ \E node \in admitted : applied[node].epoch = 1 /\ ServingEpoch(node) = -1
SnapshotCannotDowngrade == faults.snapshot > 0 /\ checked = NoCheck

NotEquivalentCrossIngress == ~EquivalentCrossIngress
NotForeignClusterRejected == ~ForeignClusterRejected
NotUntrustedEnvelopeRejected == ~UntrustedEnvelopeRejected
NotLocalNamespaceRejected == ~LocalNamespaceRejected
NotContradictoryFilterRejected == ~ContradictoryFilterRejected
NotOldPeerServesLegacy == ~OldPeerServesLegacy
NotDelayedLegacyResponse == ~DelayedLegacyResponse
NotStaleVoterFenced == ~StaleVoterFenced
NotRollbackAdmissionDenied == ~RollbackAdmissionDenied
NotMembershipAndIncarnationChanged == ~MembershipAndIncarnationChanged
NotRestoreRejectsOldEpoch == ~RestoreRejectsOldEpoch
NotRestoreFencesOldProcess == ~RestoreFencesOldProcess
NotSnapshotCannotDowngrade == ~SnapshotCannotDowngrade

=============================================================================
