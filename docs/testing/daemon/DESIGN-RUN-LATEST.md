# PR2 Actions design evidence

Run for commit 446bc924e7d5782ffbd127256f3cc50ed5e3f14a. Workflow completed: failure. [GitHub Actions](https://github.com/nabedra/container-apps/actions/runs/47676608649)

Retrieved 24 of 24 module summaries from artifacts or exact job logs. Absent summaries have no result here. The runner's verdict applies to the settings listed in the module artifact, including each configured fault budget and INIT or SPECIFICATION.

| Module | Runner verdict | Executed | Failed | Actions job | Artifact name |
| --- | --- | ---: | ---: | --- | --- |
| [Admin](#admin) | pass | 34 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809937) | daemon-tla-control-admin-Admin |
| [AuthorizationChange](#authorizationchange) | pass | 21 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809957) | daemon-tla-supplement-authorization-change-AuthorizationChange |
| [Blueprint](#blueprint) | pass | 31 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809895) | daemon-tla-services-blueprint-Blueprint |
| [Capacity](#capacity) | not-run | 9 | 0 | [completed failure](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809925) | daemon-tla-services-capacity-Capacity |
| [CapacityReissue](#capacityreissue) | pass | 8 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809896) | daemon-tla-services-capacity-reissue-CapacityReissue |
| [Cron](#cron) | fail | 51 | 1 | [completed failure](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809849) | daemon-tla-services-cron-Cron |
| [DaemonWebhook](#daemonwebhook) | pass | 7 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809860) | daemon-tla-services-daemon-webhook-DaemonWebhook |
| [Drain](#drain) | pass | 13 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809910) | daemon-tla-control-drain-Drain |
| [Election](#election) | pass | 13 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809814) | daemon-tla-control-election-Election |
| [Events](#events) | pass | 7 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167810000) | daemon-tla-services-events-Events |
| [Gossip](#gossip) | pass | 13 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809875) | daemon-tla-control-gossip-Gossip |
| [JobCancel](#jobcancel) | pass | 18 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809942) | daemon-tla-supplement-job-cancel-JobCancel |
| [Jobs](#jobs) | pass | 16 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809930) | daemon-tla-services-jobs-Jobs |
| [Join](#join) | pass | 20 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809836) | daemon-tla-control-join-Join |
| [Journal](#journal) | pass | 23 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809903) | daemon-tla-control-journal-Journal |
| [Membership](#membership) | pass | 25 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809873) | daemon-tla-control-membership-Membership |
| [Restore](#restore) | pass | 12 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809879) | daemon-tla-control-restore-Restore |
| [Webhook](#webhook) | fail | 44 | 2 | [completed failure](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167810001) | daemon-tla-services-webhook-Webhook |
| [WebhookEdit](#webhookedit) | pass | 15 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809948) | daemon-tla-supplement-webhook-edit-WebhookEdit |
| [WorkloadNetwork](#workloadnetwork) | pass | 11 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167810035) | daemon-tla-workloads-network-WorkloadNetwork |
| [WorkloadPlacement](#workloadplacement) | pass | 62 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167810139) | daemon-tla-workloads-placement-WorkloadPlacement |
| [WorkloadReconcile](#workloadreconcile) | pass | 51 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167810086) | daemon-tla-workloads-reconcile-WorkloadReconcile |
| [WorkloadRecovery](#workloadrecovery) | pass | 39 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167810106) | daemon-tla-workloads-recovery-WorkloadRecovery |
| [WorkloadRollout](#workloadrollout) | pass | 23 | 0 | [completed success](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167810030) | daemon-tla-workloads-rollout-WorkloadRollout |

## Admin

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809937)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Admin.cfg | pass | 28308 | 16 | 0 | 6.3 |  |
| Admin.cas.cfg | pass | 84327 | 14 | 0 | 3.2 |  |
| Admin.create.cfg | pass | 40296 | 13 | 0 | 2.3 |  |
| Admin.keyConflict.cfg | pass | 426741 | 16 | 0 | 12.1 |  |
| Admin.relay.cfg | pass | 16480 | 17 | 0 | 1.5 |  |
| Admin.retry.cfg | pass | 446709 | 17 | 0 | 13 |  |
| Admin.timeout.cfg | pass | 604008 | 20 | 0 | 11.8 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| cas_checked_in_handler | CON004_OneWinnerPerVersion | CON004_OneWinnerPerVersion | Admin.cas.cfg | True | 4 | invariant CON004_OneWinnerPerVersion violated, counterexample of 4 states |
| create_upsert_at_apply | CON005_OneCreatePerName | CON005_OneCreatePerName | Admin.create.cfg | True | 4 | invariant CON005_OneCreatePerName violated, counterexample of 4 states |
| ignore_request_hash | IDM005_KeyBindsRequestFingerprint | IDM005_KeyBindsRequestFingerprint | Admin.keyConflict.cfg | True | 5 | invariant IDM005_KeyBindsRequestFingerprint violated, counterexample of 5 states |
| key_checked_in_handler | IDM006_RetryCommitsOnceAcrossLeaders | IDM006_RetryCommitsOnceAcrossLeaders | Admin.retry.cfg | True | 4 | invariant IDM006_RetryCommitsOnceAcrossLeaders violated, counterexample of 4 states |
| keys_in_leader_memory | IDM006_RetryCommitsOnceAcrossLeaders | IDM006_RetryCommitsOnceAcrossLeaders | Admin.retry.cfg | True | 6 | invariant IDM006_RetryCommitsOnceAcrossLeaders violated, counterexample of 6 states |
| prefix_key_only_on_create | IDM004_ExactReplayUsesStoredResponse | IDM004_ExactReplayUsesStoredResponse | Admin.retry.cfg | True | 4 | invariant IDM004_ExactReplayUsesStoredResponse violated, counterexample of 4 states |
| relay_answers_before_local_apply | COO005_ReadYourWrites | COO005_ReadYourWrites | Admin.relay.cfg | True | 5 | invariant COO005_ReadYourWrites violated, counterexample of 5 states |
| success_before_commit | COO004_WritesLinearizable | COO004_WritesLinearizable | Admin.cfg | True | 3 | invariant COO004_WritesLinearizable violated, counterexample of 3 states |
| unavailable_on_propose_timeout | FT008_UnavailableMeansNotCommitted | FT008_UnavailableMeansNotCommitted | Admin.timeout.cfg | True | 3 | invariant FT008_UnavailableMeansNotCommitted violated, counterexample of 3 states |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- Admin.cfg. SPECIFICATION Spec; Clients = { c1 , c2 }; FaultBudget = 1; Mode = "write"; Mutant = "none"; Nodes = { n1 , n2 , n3 }; Profile = "linear"
  - Spec. Spec == Init /\ [][Next]_vars
- Admin.cas.cfg. SPECIFICATION Spec; Clients = { c1 , c2 }; FaultBudget = 1; Mode = "cas"; Mutant = "none"; Nodes = { n1 , n2 , n3 }; Profile = "resource"
  - Spec. Spec == Init /\ [][Next]_vars
- Admin.create.cfg. SPECIFICATION Spec; Clients = { c1 , c2 }; FaultBudget = 1; Mode = "create"; Mutant = "none"; Nodes = { n1 , n2 , n3 }; Profile = "resource"
  - Spec. Spec == Init /\ [][Next]_vars
- Admin.keyConflict.cfg. SPECIFICATION Spec; Clients = { c1 , c2 }; FaultBudget = 1; Mode = "keyConflict"; Mutant = "none"; Nodes = { n1 , n2 , n3 }; Profile = "resource"
  - Spec. Spec == Init /\ [][Next]_vars
- Admin.relay.cfg. SPECIFICATION Spec; Clients = { c1 , c2 }; FaultBudget = 1; Mode = "write"; Mutant = "none"; Nodes = { n1 , n2 , n3 }; Profile = "relay"
  - Spec. Spec == Init /\ [][Next]_vars
- Admin.retry.cfg. SPECIFICATION Spec; Clients = { c1 , c2 }; FaultBudget = 1; Mode = "retry"; Mutant = "none"; Nodes = { n1 , n2 , n3 }; Profile = "resource"
  - Spec. Spec == Init /\ [][Next]_vars
- Admin.timeout.cfg. SPECIFICATION Spec; Clients = { c1 , c2 }; FaultBudget = 1; Mode = "write"; Mutant = "none"; Nodes = { n1 , n2 , n3 }; Profile = "timeout"
  - Spec. Spec == Init /\ [][Next]_vars

</details>

## AuthorizationChange

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809957)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| AuthorizationChange.cfg | pass | 722640 | 21 | 0 | 26.4 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| cache_role_past_deadline | SEC030_RoleChangesFenceRelay | SEC030_RoleChangesFenceRelay | AuthorizationChange.cfg | True | 6 | invariant SEC030_RoleChangesFenceRelay violated, counterexample of 6 states |
| cache_token_past_deadline | SEC029_RevocationFencesRequests | SEC029_RevocationFencesRequests | AuthorizationChange.cfg | True | 6 | invariant SEC029_RevocationFencesRequests violated, counterexample of 6 states |
| ignore_deleted_role | SEC030_RoleChangesFenceRelay | SEC030_RoleChangesFenceRelay | AuthorizationChange.cfg | True | 8 | invariant SEC030_RoleChangesFenceRelay violated, counterexample of 8 states |
| ignore_role_regrant | SEC030_RoleChangesFenceRelay | SEC030_RoleChangesFenceRelay | AuthorizationChange.cfg | True | 6 | invariant SEC030_RoleChangesFenceRelay violated, counterexample of 6 states |
| keep_revoked_stream | SEC029_RevocationClosesStreams | SEC029_RevocationClosesStreams | AuthorizationChange.cfg | True | 9 | liveness property SEC029_RevocationClosesStreams violated, counterexample of 9 states (lasso) |
| reply_before_auth_fence | SEC029_RevocationFencesRequests | SEC029_RevocationFencesRequests | AuthorizationChange.cfg | True | 4 | invariant SEC029_RevocationFencesRequests violated, counterexample of 4 states |
| trust_role_relay | SEC030_RoleChangesFenceRelay | SEC030_RoleChangesFenceRelay | AuthorizationChange.cfg | True | 5 | invariant SEC030_RoleChangesFenceRelay violated, counterexample of 5 states |
| trust_token_relay | SEC029_RevocationFencesRequests | SEC029_RevocationFencesRequests | AuthorizationChange.cfg | True | 5 | invariant SEC029_RevocationFencesRequests violated, counterexample of 5 states |

| Witness | Goal | Observed | Verdict | Trace states | Trace file |
| --- | --- | --- | --- | ---: | --- |
| RevokedLocalStream | RevokedLocalStream | NotRevokedLocalStream | pass | 5 | witness-RevokedLocalStream.cex.json |
| RevokedRemoteAfterLoss | RevokedRemoteAfterLoss | NotRevokedRemoteAfterLoss | pass | 8 | witness-RevokedRemoteAfterLoss.cex.json |
| RoleDeletedOnMember | RoleDeletedOnMember | NotRoleDeletedOnMember | pass | 10 | witness-RoleDeletedOnMember.cex.json |
| RoleReducedWhileRelayed | RoleReducedWhileRelayed | NotRoleReducedWhileRelayed | pass | 4 | witness-RoleReducedWhileRelayed.cex.json |
| RoleRegrantedOnMember | RoleRegrantedOnMember | NotRoleRegrantedOnMember | pass | 8 | witness-RoleRegrantedOnMember.cex.json |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- AuthorizationChange.cfg. SPECIFICATION Spec; Clients = { "admin" , "requester" }; MaxLoss = 1; MaxPartition = 1; Members = { "m1" , "m2" }; Mutant = "none"; Voters = { "v1" , "v2" , "v3" }
  - Spec. Spec ==     /\ Init /\ [][Next]_vars     /\ WF_vars(TickAuthAge) /\ WF_vars(InvalidateStream)     /\ WF_vars(BeginAuthRefresh) /\ WF_vars(ApplyAuthRefresh)
- RevokedLocalStream.cfg. SPECIFICATION Spec; Clients = { "admin" , "requester" }; MaxLoss = 1; MaxPartition = 1; Members = { "m1" , "m2" }; Mutant = "none"; Voters = { "v1" , "v2" , "v3" }
  - Spec. Spec ==     /\ Init /\ [][Next]_vars     /\ WF_vars(TickAuthAge) /\ WF_vars(InvalidateStream)     /\ WF_vars(BeginAuthRefresh) /\ WF_vars(ApplyAuthRefresh)
- RevokedRemoteAfterLoss.cfg. SPECIFICATION Spec; Clients = { "admin" , "requester" }; MaxLoss = 1; MaxPartition = 1; Members = { "m1" , "m2" }; Mutant = "none"; Voters = { "v1" , "v2" , "v3" }
  - Spec. Spec ==     /\ Init /\ [][Next]_vars     /\ WF_vars(TickAuthAge) /\ WF_vars(InvalidateStream)     /\ WF_vars(BeginAuthRefresh) /\ WF_vars(ApplyAuthRefresh)
- RoleDeletedOnMember.cfg. SPECIFICATION Spec; Clients = { "admin" , "requester" }; MaxLoss = 1; MaxPartition = 1; Members = { "m1" , "m2" }; Mutant = "none"; Voters = { "v1" , "v2" , "v3" }
  - Spec. Spec ==     /\ Init /\ [][Next]_vars     /\ WF_vars(TickAuthAge) /\ WF_vars(InvalidateStream)     /\ WF_vars(BeginAuthRefresh) /\ WF_vars(ApplyAuthRefresh)
- RoleReducedWhileRelayed.cfg. SPECIFICATION Spec; Clients = { "admin" , "requester" }; MaxLoss = 1; MaxPartition = 1; Members = { "m1" , "m2" }; Mutant = "none"; Voters = { "v1" , "v2" , "v3" }
  - Spec. Spec ==     /\ Init /\ [][Next]_vars     /\ WF_vars(TickAuthAge) /\ WF_vars(InvalidateStream)     /\ WF_vars(BeginAuthRefresh) /\ WF_vars(ApplyAuthRefresh)
- RoleRegrantedOnMember.cfg. SPECIFICATION Spec; Clients = { "admin" , "requester" }; MaxLoss = 1; MaxPartition = 1; Members = { "m1" , "m2" }; Mutant = "none"; Voters = { "v1" , "v2" , "v3" }
  - Spec. Spec ==     /\ Init /\ [][Next]_vars     /\ WF_vars(TickAuthAge) /\ WF_vars(InvalidateStream)     /\ WF_vars(BeginAuthRefresh) /\ WF_vars(ApplyAuthRefresh)

</details>

## Blueprint

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809895)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Blueprint.cfg | pass | 2959167 | 13 | 0 | 365.9 |  |
| Blueprint.rotation.cfg | pass | 19756 | 13 | 0 | 5.5 |  |
| Blueprint.runtime.cfg | pass | 849284 | 21 | 0 | 105.2 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| always_new_revision | IDM007_IdenticalApplyAddsNoRevision | IDM007_IdenticalApplyAddsNoRevision | Blueprint.cfg | True | 3 | invariant IDM007_IdenticalApplyAddsNoRevision violated, counterexample of 3 states |
| handler_allocates_version | CON019_LastRotationWins | CON019_LastRotationWins | Blueprint.rotation.cfg | True | 5 | invariant CON019_LastRotationWins violated, counterexample of 5 states |
| plan_writes_revision | COR028_PlanReadOnly | COR028_PlanReadOnly | Blueprint.cfg | True | 2 | action property COR028_PlanReadOnly violated, counterexample of 2 states |
| prefix_key_only_on_create | RetryAppliesOnce | RetryAppliesOnce | Blueprint.cfg | True | 5 | invariant RetryAppliesOnce violated, counterexample of 5 states |
| prefix_rollback_without_if_match | CON006_NoLostUpdate | CON006_NoLostUpdate | Blueprint.cfg | True | 7 | invariant CON006_NoLostUpdate violated, counterexample of 7 states |
| prefix_scale_full_spec | CON007_AppliedAtomically | CON007_AppliedAtomically | Blueprint.cfg | True | 5 | invariant CON007_AppliedAtomically violated, counterexample of 5 states |
| prune_deletes_volumes | COR033_NoVolumeDeleteWithoutFlag | COR033_NoVolumeDeleteWithoutFlag | Blueprint.cfg | True | 4 | invariant COR033_NoVolumeDeleteWithoutFlag violated, counterexample of 4 states |
| prune_ignores_flag | COR032_NoPruneWithoutFlag | COR032_NoPruneWithoutFlag | Blueprint.cfg | True | 3 | invariant COR032_NoPruneWithoutFlag violated, counterexample of 3 states |
| rollback_truncates | COR031_HistoryAppendOnly | COR031_HistoryAppendOnly | Blueprint.cfg | True | 3 | action property COR031_HistoryAppendOnly violated, counterexample of 3 states |
| rotate_keeps_generation | CON018_OneSecretVersionPerGeneration | CON018_OneSecretVersionPerGeneration | Blueprint.runtime.cfg | True | 3 | invariant CON018_OneSecretVersionPerGeneration violated, counterexample of 3 states |

| Witness | Goal | Observed | Verdict | Trace states | Trace file |
| --- | --- | --- | --- | ---: | --- |
| plan_then_apply | RevisionAdvanced | NotRevisionAdvanced | pass | 4 | witness-plan_then_apply.cex.json |
| two_conditional_noops | ConditionalNoOpAtSameRevision | NotConditionalNoOpAtSameRevision | pass | 7 | witness-two_conditional_noops.cex.json |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- Blueprint.cfg. SPECIFICATION Spec; BP0 <- MCBP0; BP1 <- MCBP1; Blueprints <- MCBlueprints; C <- MCC; Kinds <- MCKinds; Machines <- MCMachines; MaxDuplicates = 1; MaxLeaderChanges = 1; MaxReq = 1; MaxStartFailures = 1; MaxTimeouts = 1; Mutant = "none"; Pods <- MCPods; R <- MCR; Reps <- MCReps; Runtime = FALSE; SecretRefs <- MCSecretRefs; Vols <- MCVols; symmetry=MCSymmetry
  - MCBP0. MCBP0 == Bp(P(1, 1), P(1, 1), V(TRUE))
  - MCBP1. MCBP1 == Bp(P(2, 1), P(1, 1), V(TRUE))
  - MCBlueprints. MCBlueprints == {MCBP1, MCBPA, MCBPB}
  - MCC. MCC == {"c1", "c2"}
  - MCKinds. MCKinds == [c \in MCC \|-> IF c = "c1" THEN {"apply", "rollback"}                           ELSE {"apply", "scale"}]
  - MCMachines. MCMachines == {m1,m2,m3}
  - MCPods. MCPods == {"r1", "r2"}
  - MCR. MCR == {"r1", "r2", "r3"}
  - MCReps. MCReps == {2}
  - Spec. Spec == Init /\ [][Next]_vars
  - MCSecretRefs. MCSecretRefs == {"r1"}
  - MCVols. MCVols == {"r3"}
- Blueprint.rotation.cfg. SPECIFICATION Spec; BP0 <- MCBP0; BP1 <- MCBP1; Blueprints <- MCBlueprints; C <- MCC; Kinds <- MCRotations; Machines <- MCMachines; MaxDuplicates = 1; MaxLeaderChanges = 1; MaxReq = 1; MaxStartFailures = 1; MaxTimeouts = 1; Mutant = "none"; Pods <- MCPods; R <- MCR; Reps <- MCReps; Runtime = FALSE; SecretRefs <- MCSecretRefs; Vols <- MCVols; symmetry=MCSymmetry
  - MCBP0. MCBP0 == Bp(P(1, 1), P(1, 1), V(TRUE))
  - MCBP1. MCBP1 == Bp(P(2, 1), P(1, 1), V(TRUE))
  - MCBlueprints. MCBlueprints == {MCBP1, MCBPA, MCBPB}
  - MCC. MCC == {"c1", "c2"}
  - MCRotations. MCRotations == [c \in MCC \|-> {"secret"}]
  - MCMachines. MCMachines == {m1,m2,m3}
  - MCPods. MCPods == {"r1", "r2"}
  - MCR. MCR == {"r1", "r2", "r3"}
  - MCReps. MCReps == {2}
  - Spec. Spec == Init /\ [][Next]_vars
  - MCSecretRefs. MCSecretRefs == {"r1"}
  - MCVols. MCVols == {"r3"}
- Blueprint.runtime.cfg. SPECIFICATION Spec; BP0 <- MCBP0; BP1 <- MCBP1; Blueprints <- MCBlueprints; C <- MCC; Kinds <- MCSecrets; Machines <- MCMachines; MaxDuplicates = 0; MaxLeaderChanges = 1; MaxReq = 1; MaxStartFailures = 1; MaxTimeouts = 0; Mutant = "none"; Pods <- MCPods; R <- MCR; Reps <- MCReps; Runtime = TRUE; SecretRefs <- MCSecretRefs; Vols <- MCVols; symmetry=MCSymmetry
  - MCBP0. MCBP0 == Bp(P(1, 1), P(1, 1), V(TRUE))
  - MCBP1. MCBP1 == Bp(P(2, 1), P(1, 1), V(TRUE))
  - MCBlueprints. MCBlueprints == {MCBP1, MCBPA, MCBPB}
  - MCC. MCC == {"c1", "c2"}
  - MCSecrets. MCSecrets == [c \in MCC \|-> IF c = "c1" THEN {"apply"} ELSE {"secret"}]
  - MCMachines. MCMachines == {m1,m2,m3}
  - MCPods. MCPods == {"r1", "r2"}
  - MCR. MCR == {"r1", "r2", "r3"}
  - MCReps. MCReps == {2}
  - Spec. Spec == Init /\ [][Next]_vars
  - MCSecretRefs. MCSecretRefs == {"r1"}
  - MCVols. MCVols == {"r3"}
- plan_then_apply.cfg. SPECIFICATION Spec; BP0 <- MCBP0; BP1 <- MCBP1; Blueprints <- MCBlueprints; C <- MCC; Kinds <- MCKinds; Machines <- MCMachines; MaxDuplicates = 1; MaxLeaderChanges = 1; MaxReq = 1; MaxStartFailures = 1; MaxTimeouts = 1; Mutant = "none"; Pods <- MCPods; R <- MCR; Reps <- MCReps; Runtime = FALSE; SecretRefs <- MCSecretRefs; Vols <- MCVols; symmetry=MCSymmetry
  - MCBP0. MCBP0 == Bp(P(1, 1), P(1, 1), V(TRUE))
  - MCBP1. MCBP1 == Bp(P(2, 1), P(1, 1), V(TRUE))
  - MCBlueprints. MCBlueprints == {MCBP1, MCBPA, MCBPB}
  - MCC. MCC == {"c1", "c2"}
  - MCKinds. MCKinds == [c \in MCC \|-> IF c = "c1" THEN {"apply", "rollback"}                           ELSE {"apply", "scale"}]
  - MCMachines. MCMachines == {m1,m2,m3}
  - MCPods. MCPods == {"r1", "r2"}
  - MCR. MCR == {"r1", "r2", "r3"}
  - MCReps. MCReps == {2}
  - Spec. Spec == Init /\ [][Next]_vars
  - MCSecretRefs. MCSecretRefs == {"r1"}
  - MCVols. MCVols == {"r3"}
- two_conditional_noops.cfg. SPECIFICATION Spec; BP0 <- MCBP0; BP1 <- MCBP1; Blueprints <- MCBlueprints; C <- MCC; Kinds <- MCKinds; Machines <- MCMachines; MaxDuplicates = 1; MaxLeaderChanges = 1; MaxReq = 1; MaxStartFailures = 1; MaxTimeouts = 1; Mutant = "none"; Pods <- MCPods; R <- MCR; Reps <- MCReps; Runtime = FALSE; SecretRefs <- MCSecretRefs; Vols <- MCVols; symmetry=MCSymmetry
  - MCBP0. MCBP0 == Bp(P(1, 1), P(1, 1), V(TRUE))
  - MCBP1. MCBP1 == Bp(P(2, 1), P(1, 1), V(TRUE))
  - MCBlueprints. MCBlueprints == {MCBP1, MCBPA, MCBPB}
  - MCC. MCC == {"c1", "c2"}
  - MCKinds. MCKinds == [c \in MCC \|-> IF c = "c1" THEN {"apply", "rollback"}                           ELSE {"apply", "scale"}]
  - MCMachines. MCMachines == {m1,m2,m3}
  - MCPods. MCPods == {"r1", "r2"}
  - MCR. MCR == {"r1", "r2", "r3"}
  - MCReps. MCReps == {2}
  - Spec. Spec == Init /\ [][Next]_vars
  - MCSecretRefs. MCSecretRefs == {"r1"}
  - MCVols. MCVols == {"r3"}

</details>

## Capacity

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809925)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Capacity.cfg | incomplete | 10261932 | 15 | 5715583 | 902.5 |  |
| Capacity.limit.cfg | incomplete | 19704887 | 17 | 8950630 | 902.9 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| ack_resurrects | IDM013_AckIdempotent |  | Capacity.cfg | False | — | not caught: its control Capacity.cfg did not finish: incomplete |
| apply_skips_coverage | RES021_NoDuplicateShortageCoverage |  | Capacity.cfg | False | — | not caught: its control Capacity.cfg did not finish: incomplete |
| join_reuses_token | IDM014_OneMachinePerRequest |  | Capacity.cfg | False | — | not caught: its control Capacity.cfg did not finish: incomplete |
| no_count_check | RES021_NoDuplicateShortageCoverage |  | Capacity.cfg | False | — | not caught: its control Capacity.cfg did not finish: incomplete |
| omit_max_machines | RES023_MaxMachines |  | Capacity.limit.cfg | False | — | not caught: its control Capacity.limit.cfg did not finish: incomplete |
| second_fail_overwrites | IDM013_AckIdempotent |  | Capacity.cfg | False | — | not caught: its control Capacity.cfg did not finish: incomplete |
| terminate_before_drain | RES022_NoTerminateBeforeDrain |  | Capacity.cfg | False | — | not caught: its control Capacity.cfg did not finish: incomplete |

Properties with a declared mutation exemption: TypeOK.

- baseline Capacity.cfg. stopped at the 900 s time budget with 5715583 states left on queue

- baseline Capacity.limit.cfg. stopped at the 900 s time budget with 8950630 states left on queue

- coverage. no baseline completed, so coverage was not evaluated

- mutant ack_resurrects. not caught: its control Capacity.cfg did not finish: incomplete

- mutant apply_skips_coverage. not caught: its control Capacity.cfg did not finish: incomplete

- mutant join_reuses_token. not caught: its control Capacity.cfg did not finish: incomplete

- mutant no_count_check. not caught: its control Capacity.cfg did not finish: incomplete

- mutant omit_max_machines. not caught: its control Capacity.limit.cfg did not finish: incomplete

- mutant second_fail_overwrites. not caught: its control Capacity.cfg did not finish: incomplete

- mutant terminate_before_drain. not caught: its control Capacity.cfg did not finish: incomplete

<details>
<summary>Baseline and witness settings</summary>

- Capacity.cfg. SPECIFICATION Spec; InitActive <- MCInitActive; InitAlloc <- MCInitAlloc; Instances <- MCInstances; Machines <- MCMachines; MaxDupDeliveries = 1; MaxDuplicateProposals = 1; MaxLateAlloc = 1; MaxLeaderChanges = 1; MaxMachines = 5; MaxProvisionerFailures = 1; MaxRequests = 2; MinMachines = 2; Mutant = "none"; Voters <- MCVoters; symmetry=MCSymmetry
  - MCInitActive. MCInitActive == {m1,m2,m3}
  - MCInitAlloc. MCInitAlloc == [d \in MCInstances \|-> CASE d=d1 -> m1 [] d=d2 -> m2 [] d=d3 -> m3 [] OTHER -> None]
  - MCInstances. MCInstances == {d1,d2,d3,d4,d5}
  - MCMachines. MCMachines == {m1, m2, m3, m4, m5}
  - Spec. Spec == Init /\ [][Next]_vars
  - MCVoters. MCVoters == {m1,m2}
- Capacity.limit.cfg. SPECIFICATION Spec; InitActive <- MCInitActive; InitAlloc <- MCInitAlloc; Instances <- MCInstances; Machines <- MCMachines; MaxDupDeliveries = 1; MaxDuplicateProposals = 1; MaxLateAlloc = 1; MaxLeaderChanges = 1; MaxMachines = 4; MaxProvisionerFailures = 1; MaxRequests = 2; MinMachines = 2; Mutant = "none"; Voters <- MCVoters; symmetry=MCSymmetry
  - MCInitActive. MCInitActive == {m1,m2,m3}
  - MCInitAlloc. MCInitAlloc == [d \in MCInstances \|-> CASE d=d1 -> m1 [] d=d2 -> m2 [] d=d3 -> m3 [] OTHER -> None]
  - MCInstances. MCInstances == {d1,d2,d3,d4,d5}
  - MCMachines. MCMachines == {m1, m2, m3, m4, m5}
  - Spec. Spec == Init /\ [][Next]_vars
  - MCVoters. MCVoters == {m1,m2}

</details>

## CapacityReissue

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809896)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| CapacityReissue.cfg | pass | 21876 | 21 | 0 | 4.7 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| failed_request_still_covers | FT035_ShortageEventuallyReissued | FT035_ShortageEventuallyReissued | CapacityReissue.cfg | True | 8 | liveness property FT035_ShortageEventuallyReissued violated, counterexample of 8 states (lasso) |

| Witness | Goal | Observed | Verdict | Trace states | Trace file |
| --- | --- | --- | --- | ---: | --- |
| reissue_beyond_concrete_ids | ReissueBeyondConcreteIds | NotReissueBeyondConcreteIds | pass | 7 | witness-reissue_beyond_concrete_ids.cex.json |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- CapacityReissue.cfg. SPECIFICATION Spec; Clients = { "c1" , "c2" }; MaxLeaderChanges = 1; MaxProvisionerFailures = 1; Mutant = "none"; Nodes = { "m1" , "m2" , "m3" }
  - Spec. Spec ==     /\ Init /\ [][Next]_vars     /\ WF_vars(Elect)     /\ \A c \in Clients : WF_vars(CapacityPass(c)) /\ WF_vars(ExpireRequest(c))
- reissue_beyond_concrete_ids.cfg. SPECIFICATION Spec; Clients = { "c1" , "c2" }; MaxLeaderChanges = 1; MaxProvisionerFailures = 1; Mutant = "none"; Nodes = { "m1" , "m2" , "m3" }
  - Spec. Spec ==     /\ Init /\ [][Next]_vars     /\ WF_vars(Elect)     /\ \A c \in Clients : WF_vars(CapacityPass(c)) /\ WF_vars(ExpireRequest(c))

</details>

## Cron

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809849)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Cron.cfg | pass | 42462 | 20 | 0 | 8.1 |  |
| Cron.catch-up.cfg | pass | 3335 | 18 | 0 | 1.4 |  |
| Cron.forbid-unknown.cfg | pass | 826 | 16 | 0 | 1.1 |  |
| Cron.forbid.cfg | pass | 36110 | 20 | 0 | 2.4 |  |
| Cron.live-allow.cfg | pass | 49833 | 20 | 0 | 14.1 |  |
| Cron.live-forbid.cfg | pass | 41584 | 20 | 0 | 11.9 |  |
| Cron.live-replace.cfg | pass | 53224 | 20 | 0 | 13.6 |  |
| Cron.pause.cfg | pass | 1990 | 17 | 0 | 1.1 |  |
| Cron.replace-stop.cfg | pass | 1078 | 16 | 0 | 1 |  |
| Cron.replace.cfg | pass | 45038 | 20 | 0 | 2.5 |  |
| Cron.short-gap-current.cfg | temporal | 20651 | 11 | 6797 | 4.1 | liveness property FT031_DueOccurrenceEventuallyRecorded violated, counterexample of 10 states (lasso) |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| allow_apply_no_recheck | CON020_OneRunPerOccurrence | CON020_OneRunPerOccurrence | Cron.cfg | True | 6 | invariant CON020_OneRunPerOccurrence violated, counterexample of 6 states |
| allow_ignore_newest_recorded | FT030_OneRunPerOccurrence | FT030_OneRunPerOccurrence | Cron.cfg | True | 6 | invariant FT030_OneRunPerOccurrence violated, counterexample of 6 states |
| catch-up_record_every_missed | REC022_CatchUpAtMostOne | REC022_CatchUpAtMostOne | Cron.catch-up.cfg | True | 8 | action property REC022_CatchUpAtMostOne violated, counterexample of 8 states |
| forbid-unknown_unreachable_attempt_ended | FT032_ForbidNeverOverlaps | FT032_ForbidNeverOverlaps | Cron.forbid-unknown.cfg | True | 9 | action property FT032_ForbidNeverOverlaps violated, counterexample of 9 states |
| forbid_apply_no_recheck | CON020_OneRunPerOccurrence | CON020_OneRunPerOccurrence | Cron.forbid.cfg | True | 7 | invariant CON020_OneRunPerOccurrence violated, counterexample of 7 states |
| forbid_ignore_newest_recorded | FT030_OneRunPerOccurrence | FT030_OneRunPerOccurrence | Cron.forbid.cfg | True | 7 | invariant FT030_OneRunPerOccurrence violated, counterexample of 7 states |
| live-allow_fire_on_exact_tick | FT031_DueOccurrenceEventuallyRecorded | FT031_DueOccurrenceEventuallyRecorded | Cron.live-allow.cfg | True | 10 | liveness property FT031_DueOccurrenceEventuallyRecorded violated, counterexample of 10 states (lasso) |
| live-allow_new_leader_ignores_unstarted | REC021_RecordedOccurrenceStarted | REC021_RecordedOccurrenceStarted | Cron.live-allow.cfg | True | 12 | liveness property REC021_RecordedOccurrenceStarted violated, counterexample of 12 states (lasso) |
| live-forbid_fire_on_exact_tick | FT031_DueOccurrenceEventuallyRecorded | FT031_DueOccurrenceEventuallyRecorded | Cron.live-forbid.cfg | True | 10 | liveness property FT031_DueOccurrenceEventuallyRecorded violated, counterexample of 10 states (lasso) |
| live-forbid_new_leader_ignores_unstarted | REC021_RecordedOccurrenceStarted | REC021_RecordedOccurrenceStarted | Cron.live-forbid.cfg | True | 12 | liveness property REC021_RecordedOccurrenceStarted violated, counterexample of 12 states (lasso) |
| live-replace_fire_on_exact_tick | FT031_DueOccurrenceEventuallyRecorded | FT031_DueOccurrenceEventuallyRecorded | Cron.live-replace.cfg | True | 10 | liveness property FT031_DueOccurrenceEventuallyRecorded violated, counterexample of 10 states (lasso) |
| live-replace_new_leader_ignores_unstarted | REC021_RecordedOccurrenceStarted | REC021_RecordedOccurrenceStarted | Cron.live-replace.cfg | True | 13 | liveness property REC021_RecordedOccurrenceStarted violated, counterexample of 13 states (lasso) |
| pause_resume_keeps_cursor | COR102_NoOccurrenceWhilePaused | COR102_NoOccurrenceWhilePaused | Cron.pause.cfg | True | 4 | action property COR102_NoOccurrenceWhilePaused violated, counterexample of 4 states |
| replace-stop_replace_no_wait | COR100_ReplaceStopsBeforeStart | COR100_ReplaceStopsBeforeStart | Cron.replace-stop.cfg | True | 9 | action property COR100_ReplaceStopsBeforeStart violated, counterexample of 9 states |
| replace_apply_no_recheck | CON020_OneRunPerOccurrence | CON020_OneRunPerOccurrence | Cron.replace.cfg | True | 6 | invariant CON020_OneRunPerOccurrence violated, counterexample of 6 states |
| replace_ignore_newest_recorded | FT030_OneRunPerOccurrence | FT030_OneRunPerOccurrence | Cron.replace.cfg | True | 6 | invariant FT030_OneRunPerOccurrence violated, counterexample of 6 states |

| Witness | Goal | Observed | Verdict | Trace states | Trace file |
| --- | --- | --- | --- | ---: | --- |
| occurrence_completed | OccurrenceCompleted | NotOccurrenceCompleted | pass | 6 | witness-occurrence_completed.cex.json |
| recovered_occurrence | RecoveredOccurrence | NotRecoveredOccurrence | pass | 7 | witness-recovered_occurrence.cex.json |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- Cron.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; LastTick = 2; MaxChanges = 1; MaxCrashes = 1; MaxDrift = 1; MaxDuplicates = 1; MaxLoss = 0; MaxPause = 0; MaxQuorumLoss = 0; Mutant = "none"; Nodes <- MCNodes; Policy = "allow"; ScheduleMode = "legacy"; symmetry=MCSymmetry
  - MCNodes. MCNodes == {m1,m2,m3}
  - Spec. Spec == Init /\ [][Next]_vars
- Cron.catch-up.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; LastTick = 2; MaxChanges = 1; MaxCrashes = 0; MaxDrift = 0; MaxDuplicates = 0; MaxLoss = 0; MaxPause = 0; MaxQuorumLoss = 1; Mutant = "none"; Nodes <- MCNodes; Policy = "allow"; ScheduleMode = "legacy"; symmetry=MCSymmetry
  - MCNodes. MCNodes == {m1,m2,m3}
  - Spec. Spec == Init /\ [][Next]_vars
- Cron.forbid-unknown.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; LastTick = 2; MaxChanges = 1; MaxCrashes = 0; MaxDrift = 0; MaxDuplicates = 0; MaxLoss = 1; MaxPause = 0; MaxQuorumLoss = 0; Mutant = "none"; Nodes <- MCNodes; Policy = "forbid"; ScheduleMode = "legacy"; symmetry=MCSymmetry
  - MCNodes. MCNodes == {m1,m2,m3}
  - Spec. Spec == Init /\ [][Next]_vars
- Cron.forbid.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; LastTick = 2; MaxChanges = 1; MaxCrashes = 1; MaxDrift = 1; MaxDuplicates = 1; MaxLoss = 0; MaxPause = 0; MaxQuorumLoss = 0; Mutant = "none"; Nodes <- MCNodes; Policy = "forbid"; ScheduleMode = "legacy"; symmetry=MCSymmetry
  - MCNodes. MCNodes == {m1,m2,m3}
  - Spec. Spec == Init /\ [][Next]_vars
- Cron.live-allow.cfg. SPECIFICATION LiveSpec; Clients = { 1 , 2 }; LastTick = 2; MaxChanges = 1; MaxCrashes = 2; MaxDrift = 1; MaxDuplicates = 0; MaxLoss = 0; MaxPause = 0; MaxQuorumLoss = 0; Mutant = "none"; Nodes <- MCNodes; Policy = "allow"; ScheduleMode = "short-gap"
  - MCNodes. MCNodes == {m1,m2,m3}
  - LiveSpec. LiveSpec == Spec /\ Fairness
- Cron.live-forbid.cfg. SPECIFICATION LiveSpec; Clients = { 1 , 2 }; LastTick = 2; MaxChanges = 1; MaxCrashes = 2; MaxDrift = 1; MaxDuplicates = 0; MaxLoss = 0; MaxPause = 0; MaxQuorumLoss = 0; Mutant = "none"; Nodes <- MCNodes; Policy = "forbid"; ScheduleMode = "short-gap"
  - MCNodes. MCNodes == {m1,m2,m3}
  - LiveSpec. LiveSpec == Spec /\ Fairness
- Cron.live-replace.cfg. SPECIFICATION LiveSpec; Clients = { 1 , 2 }; LastTick = 2; MaxChanges = 1; MaxCrashes = 2; MaxDrift = 1; MaxDuplicates = 0; MaxLoss = 0; MaxPause = 0; MaxQuorumLoss = 0; Mutant = "none"; Nodes <- MCNodes; Policy = "replace"; ScheduleMode = "short-gap"
  - MCNodes. MCNodes == {m1,m2,m3}
  - LiveSpec. LiveSpec == Spec /\ Fairness
- Cron.pause.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; LastTick = 2; MaxChanges = 1; MaxCrashes = 0; MaxDrift = 0; MaxDuplicates = 0; MaxLoss = 0; MaxPause = 1; MaxQuorumLoss = 0; Mutant = "none"; Nodes <- MCNodes; Policy = "allow"; ScheduleMode = "legacy"; symmetry=MCSymmetry
  - MCNodes. MCNodes == {m1,m2,m3}
  - Spec. Spec == Init /\ [][Next]_vars
- Cron.replace-stop.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; LastTick = 2; MaxChanges = 1; MaxCrashes = 0; MaxDrift = 0; MaxDuplicates = 0; MaxLoss = 1; MaxPause = 0; MaxQuorumLoss = 0; Mutant = "none"; Nodes <- MCNodes; Policy = "replace"; ScheduleMode = "legacy"; symmetry=MCSymmetry
  - MCNodes. MCNodes == {m1,m2,m3}
  - Spec. Spec == Init /\ [][Next]_vars
- Cron.replace.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; LastTick = 2; MaxChanges = 1; MaxCrashes = 1; MaxDrift = 1; MaxDuplicates = 1; MaxLoss = 0; MaxPause = 0; MaxQuorumLoss = 0; Mutant = "none"; Nodes <- MCNodes; Policy = "replace"; ScheduleMode = "legacy"; symmetry=MCSymmetry
  - MCNodes. MCNodes == {m1,m2,m3}
  - Spec. Spec == Init /\ [][Next]_vars
- Cron.short-gap-current.cfg. SPECIFICATION LiveSpec; Clients = { 1 , 2 }; LastTick = 2; MaxChanges = 1; MaxCrashes = 2; MaxDrift = 1; MaxDuplicates = 0; MaxLoss = 0; MaxPause = 0; MaxQuorumLoss = 0; Mutant = "none"; Nodes <- MCNodes; Policy = "allow"; ScheduleMode = "short-gap-legacy"
  - MCNodes. MCNodes == {m1,m2,m3}
  - LiveSpec. LiveSpec == Spec /\ Fairness
- occurrence_completed.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; LastTick = 2; MaxChanges = 0; MaxCrashes = 0; MaxDrift = 0; MaxDuplicates = 0; MaxLoss = 0; MaxPause = 0; MaxQuorumLoss = 0; Mutant = "none"; Nodes <- MCNodes; Policy = "allow"; ScheduleMode = "legacy"; symmetry=MCSymmetry
  - MCNodes. MCNodes == {m1,m2,m3}
  - Spec. Spec == Init /\ [][Next]_vars
- recovered_occurrence.cfg. SPECIFICATION LiveSpec; Clients = { 1 , 2 }; LastTick = 2; MaxChanges = 1; MaxCrashes = 2; MaxDrift = 1; MaxDuplicates = 0; MaxLoss = 0; MaxPause = 0; MaxQuorumLoss = 0; Mutant = "none"; Nodes <- MCNodes; Policy = "replace"; ScheduleMode = "short-gap"
  - MCNodes. MCNodes == {m1,m2,m3}
  - LiveSpec. LiveSpec == Spec /\ Fairness

</details>

## DaemonWebhook

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809860)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| DaemonWebhook.cfg | pass | 1323 | 27 | 0 | 1.2 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| daemon_cursor_in_memory | REC025_DaemonWebhookResumes | REC025_DaemonWebhookResumes | DaemonWebhook.cfg | True | 7 | liveness property REC025_DaemonWebhookResumes violated, counterexample of 7 states (lasso) |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- DaemonWebhook.cfg. SPECIFICATION Spec; Clients = { "c1" , "c2" }; MaxCrashes = 1; MaxFailures = 1; Mutant = "none"; Nodes = { "m1" , "m2" , "m3" }; RetryLimit = 10
  - Spec. Spec == Init /\ [][Next]_vars /\ WF_vars(DaemonRestart) /\ WF_vars(Deliver)

</details>

## Drain

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809910)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Drain.cfg | pass | 5031 | 19 | 0 | 6.9 |  |
| Drain.recovery.cfg | pass | 5031 | 19 | 0 | 2.9 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| allocate_on_draining_machine | CON003_ConcurrentDrainsFinish | CON003_ConcurrentDrainsFinish | Drain.cfg | True | 16 | liveness property CON003_ConcurrentDrainsFinish violated, counterexample of 16 states (lasso) |
| drain_state_in_memory | REC009_DrainEventuallyCompletes | REC009_DrainEventuallyCompletes | Drain.recovery.cfg | True | 13 | liveness property REC009_DrainEventuallyCompletes violated, counterexample of 13 states (lasso) |
| gone_as_unavailable | REC008_RemovedStaysRemoved | REC008_RemovedStaysRemoved | Drain.recovery.cfg | True | 15 | liveness property REC008_RemovedStaysRemoved violated, counterexample of 15 states (lasso) |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- Drain.cfg. SPECIFICATION ConcurrentSpec; Clients = { c1 , c2 }; FaultBudget = 1; Mutant = "none"; Nodes = { n1 , n2 , n3 }
  - ConcurrentSpec. ConcurrentSpec == Spec /\ DrainFairness
- Drain.recovery.cfg. SPECIFICATION RecoverSpec; Clients = { c1 , c2 }; FaultBudget = 1; Mutant = "none"; Nodes = { n1 , n2 , n3 }
  - RecoverSpec. RecoverSpec == ConcurrentSpec /\ \A n \in Nodes :     WF_vars(Restart(n)) /\ WF_vars(ConfirmView(n)) /\ WF_vars(StopFencedDaemon(n))

</details>

## Election

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809814)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Election.cfg | pass | 689255 | 24 | 0 | 18.6 |  |
| Election.boot.cfg | pass | 12936960 | 23 | 0 | 381.1 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| accept_removed_votes | COO018_RemovedVoterSilent | COO018_RemovedVoterSilent | Election.boot.cfg | True | 4 | invariant COO018_RemovedVoterSilent violated, counterexample of 4 states |
| relay_leader_gone | COO017_GoneOnlyAboutCaller | COO017_GoneOnlyAboutCaller | Election.boot.cfg | True | 4 | invariant COO017_GoneOnlyAboutCaller violated, counterexample of 4 states |
| single_vote_quorum | COO003_OneLeaderPerTerm | COO003_OneLeaderPerTerm | Election.cfg | True | 5 | invariant COO003_OneLeaderPerTerm violated, counterexample of 5 states |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- Election.cfg. SPECIFICATION Spec; Clients = { c1 , c2 }; FaultBudget = 1; Mutant = "none"; Nodes = { n1 , n2 , n3 , n4 }; Profile = "election"
  - Spec. Spec == Init /\ [][Next]_vars
- Election.boot.cfg. SPECIFICATION Spec; Clients = { c1 , c2 }; FaultBudget = 1; Mutant = "none"; Nodes = { n1 , n2 , n3 , n4 }; Profile = "boot"
  - Spec. Spec == Init /\ [][Next]_vars

</details>

## Events

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167810000)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Events.cfg | pass | 9840 | 18 | 0 | 9.7 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| lost_on_suspicion | COR105_OneEventPerTransition | COR105_OneEventPerTransition | Events.cfg | True | 5 | invariant COR105_OneEventPerTransition violated, counterexample of 5 states |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- Events.cfg. SPECIFICATION Spec; Clients = { "c1" , "c2" }; MaxLeaderChanges = 1; MaxPartitions = 1; Mutant = "none"; Nodes = { "m1" , "m2" , "m3" }; Subject = "m3"
  - Spec. Spec == Init /\ [][Next]_vars

</details>

## Gossip

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809875)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Gossip.cfg | pass | 114240 | 23 | 0 | 3.7 |  |
| Gossip.live.cfg | pass | 114240 | 23 | 0 | 8 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| accept_untagged | SEC006_GossipForgeryInert | SEC006_GossipForgeryInert | Gossip.cfg | True | 3 | action property SEC006_GossipForgeryInert violated, counterexample of 3 states |
| commit_on_dead_hint | COO002_HintsNeverCommit | COO002_HintsNeverCommit | Gossip.cfg | True | 2 | action property COO002_HintsNeverCommit violated, counterexample of 2 states |
| reachable_only_on_timer | REC004_ReachableAgainOnContact | REC004_ReachableAgainOnContact | Gossip.live.cfg | True | 15 | liveness property REC004_ReachableAgainOnContact violated, counterexample of 15 states (lasso) |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- Gossip.cfg. SPECIFICATION Spec; Clients = { c1 , c2 }; FaultBudget = 1; Mutant = "none"; Nodes = { n1 , n2 , n3 }
  - Spec. Spec == Init /\ [][Next]_vars
- Gossip.live.cfg. SPECIFICATION LiveSpec; Clients = { c1 , c2 }; FaultBudget = 1; Mutant = "none"; Nodes = { n1 , n2 , n3 }
  - LiveSpec. LiveSpec == Spec /\ \A c \in Clients : WF_vars(Contact(Subject(c)))

</details>

## JobCancel

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809942)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| JobCancel.cfg | pass | 12652 | 20 | 0 | 2.5 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| apply_late_reply | COR095_CancelIsFinal | COR095_CancelIsFinal | JobCancel.cfg | True | 6 | invariant COR095_CancelIsFinal violated, counterexample of 6 states |
| cancel_as_failure | COR095_NoNewAttempt | COR095_NoNewAttempt | JobCancel.cfg | True | 6 | invariant COR095_NoNewAttempt violated, counterexample of 6 states |
| commit_stale_attempt | COR095_CancelIsFinal | COR095_CancelIsFinal | JobCancel.cfg | True | 4 | invariant COR095_CancelIsFinal violated, counterexample of 4 states |
| forget_runtime_stop | COR095_CancelStopsContainer | COR095_CancelStopsContainer | JobCancel.cfg | True | 15 | liveness property COR095_CancelStopsContainer violated, counterexample of 15 states (lasso) |
| launch_stale_ticket | COR095_CancelIsFinal | COR095_CancelIsFinal | JobCancel.cfg | True | 5 | invariant COR095_CancelIsFinal violated, counterexample of 5 states |

| Witness | Goal | Observed | Verdict | Trace states | Trace file |
| --- | --- | --- | --- | ---: | --- |
| CancelledContainerGoneAfterHeal | CancelledContainerGoneAfterHeal | NotCancelledContainerGoneAfterHeal | pass | 11 | witness-CancelledContainerGoneAfterHeal.cex.json |
| GoneAfterLostReply | GoneAfterLostReply | NotGoneAfterLostReply | pass | 10 | witness-GoneAfterLostReply.cex.json |
| LateStartReplyReached | LateStartReplyReached | NotLateStartReplyReached | pass | 5 | witness-LateStartReplyReached.cex.json |
| RetryRacesCancel | RetryRacesCancel | NotRetryRacesCancel | pass | 10 | witness-RetryRacesCancel.cex.json |
| WaitingCancelReached | WaitingCancelReached | NotWaitingCancelReached | pass | 3 | witness-WaitingCancelReached.cex.json |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- JobCancel.cfg. SPECIFICATION Spec; Clients = { "c1" , "c2" }; MaxLoss = 1; MaxPartition = 1; Mutant = "none"; Nodes = { "n1" , "n2" , "n3" }
  - Spec. Spec == Init /\ [][Next]_vars /\ WF_vars(RetryTerminate) /\ WF_vars(Tick) /\ WF_vars(KillTimer)
- CancelledContainerGoneAfterHeal.cfg. SPECIFICATION Spec; Clients = { "c1" , "c2" }; MaxLoss = 1; MaxPartition = 1; Mutant = "none"; Nodes = { "n1" , "n2" , "n3" }
  - Spec. Spec == Init /\ [][Next]_vars /\ WF_vars(RetryTerminate) /\ WF_vars(Tick) /\ WF_vars(KillTimer)
- GoneAfterLostReply.cfg. SPECIFICATION Spec; Clients = { "c1" , "c2" }; MaxLoss = 1; MaxPartition = 1; Mutant = "none"; Nodes = { "n1" , "n2" , "n3" }
  - Spec. Spec == Init /\ [][Next]_vars /\ WF_vars(RetryTerminate) /\ WF_vars(Tick) /\ WF_vars(KillTimer)
- LateStartReplyReached.cfg. SPECIFICATION Spec; Clients = { "c1" , "c2" }; MaxLoss = 1; MaxPartition = 1; Mutant = "none"; Nodes = { "n1" , "n2" , "n3" }
  - Spec. Spec == Init /\ [][Next]_vars /\ WF_vars(RetryTerminate) /\ WF_vars(Tick) /\ WF_vars(KillTimer)
- RetryRacesCancel.cfg. SPECIFICATION Spec; Clients = { "c1" , "c2" }; MaxLoss = 1; MaxPartition = 1; Mutant = "none"; Nodes = { "n1" , "n2" , "n3" }
  - Spec. Spec == Init /\ [][Next]_vars /\ WF_vars(RetryTerminate) /\ WF_vars(Tick) /\ WF_vars(KillTimer)
- WaitingCancelReached.cfg. SPECIFICATION Spec; Clients = { "c1" , "c2" }; MaxLoss = 1; MaxPartition = 1; Mutant = "none"; Nodes = { "n1" , "n2" , "n3" }
  - Spec. Spec == Init /\ [][Next]_vars /\ WF_vars(RetryTerminate) /\ WF_vars(Tick) /\ WF_vars(KillTimer)

</details>

## Jobs

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809930)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Jobs.cfg | pass | 73178 | 16 | 0 | 3.9 |  |
| Jobs.retry1.cfg | pass | 279194 | 24 | 0 | 8 |  |
| Jobs.retry3.cfg | pass | 1084922 | 40 | 0 | 23.7 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| attempt_id_unchecked | COR093_AttemptIdsDistinct | COR093_AttemptIdsDistinct | Jobs.retry1.cfg | True | 7 | invariant COR093_AttemptIdsDistinct violated, counterexample of 7 states |
| retry_off_by_one | COR093_AttemptsBounded | COR093_AttemptsBounded | Jobs.retry1.cfg | True | 13 | invariant COR093_AttemptsBounded violated, counterexample of 13 states |
| timeout_deletes_unreachable_attempt | FT029_UnreachableAttemptUnknown | FT029_UnreachableAttemptUnknown | Jobs.retry1.cfg | True | 5 | invariant FT029_UnreachableAttemptUnknown violated, counterexample of 5 states |

| Witness | Goal | Observed | Verdict | Trace states | Trace file |
| --- | --- | --- | --- | ---: | --- |
| lost_start_reply | LostStartRecovered | NotLostStartRecovered | pass | 8 | witness-lost_start_reply.cex.json |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- Jobs.cfg. SPECIFICATION Spec; Clients = { "c1" , "c2" }; MaxLostStarts = 1; MaxPartitions = 1; MaxTimeouts = 1; Mutant = "none"; Nodes = { "m1" , "m2" , "m3" }; Retries = 0
  - Spec. Spec == Init /\ [][Next]_vars
- Jobs.retry1.cfg. SPECIFICATION Spec; Clients = { "c1" , "c2" }; MaxLostStarts = 1; MaxPartitions = 1; MaxTimeouts = 1; Mutant = "none"; Nodes = { "m1" , "m2" , "m3" }; Retries = 1
  - Spec. Spec == Init /\ [][Next]_vars
- Jobs.retry3.cfg. SPECIFICATION Spec; Clients = { "c1" , "c2" }; MaxLostStarts = 1; MaxPartitions = 1; MaxTimeouts = 1; Mutant = "none"; Nodes = { "m1" , "m2" , "m3" }; Retries = 3
  - Spec. Spec == Init /\ [][Next]_vars
- lost_start_reply.cfg. SPECIFICATION Spec; Clients = { "c1" , "c2" }; MaxLostStarts = 1; MaxPartitions = 1; MaxTimeouts = 1; Mutant = "none"; Nodes = { "m1" , "m2" , "m3" }; Retries = 1
  - Spec. Spec == Init /\ [][Next]_vars

</details>

## Join

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809836)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Join.cfg | pass | 1152792 | 19 | 0 | 28 |  |
| Join.live.cfg | pass | 207312 | 16 | 0 | 33.9 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| keys_before_register_commit | SEC005_KeysOnlyToRegistered | SEC005_KeysOnlyToRegistered | Join.cfg | True | 2 | invariant SEC005_KeysOnlyToRegistered violated, counterexample of 2 states |
| no_expiry_check | SEC002_NoJoinWithoutValidToken | SEC002_NoJoinWithoutValidToken | Join.cfg | True | 5 | invariant SEC002_NoJoinWithoutValidToken violated, counterexample of 5 states |
| no_resume_after_crash | REC003_JoinCompletesAfterCrash | REC003_JoinCompletesAfterCrash | Join.live.cfg | True | 6 | liveness property REC003_JoinCompletesAfterCrash violated, counterexample of 6 states (lasso) |
| retry_skips_revocation | SEC003_RevokedJoinRejectsRetries | SEC003_RevokedJoinRejectsRetries | Join.cfg | True | 5 | invariant SEC003_RevokedJoinRejectsRetries violated, counterexample of 5 states |
| retry_spends_token | IDM002_JoinRetrySpendsOnce | IDM002_JoinRetrySpendsOnce | control-retry_spends_token.cfg | True | 4 | invariant IDM002_JoinRetrySpendsOnce violated, counterexample of 4 states |
| uses_checked_at_proposal | CON001_TokenUsesBounded | CON001_TokenUsesBounded | Join.cfg | True | 5 | invariant CON001_TokenUsesBounded violated, counterexample of 5 states |

| Witness | Goal | Observed | Verdict | Trace states | Trace file |
| --- | --- | --- | --- | ---: | --- |
| overlapping_retries | OverlappingRetries | NotOverlappingRetries | pass | 10 | witness-overlapping_retries.cex.json |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- Join.cfg. SPECIFICATION Spec; Clients = { c1 , c2 }; EnableElection = TRUE; EnableFailedCommit = TRUE; EnableRevoke = TRUE; FaultBudget = 1; MaxUses = 1; Mutant = "none"; Nodes = { n1 , n2 , n3 }
  - Spec. Spec == Init /\ [][Next]_vars
- Join.live.cfg. SPECIFICATION LiveSpec; Clients = { c1 , c2 }; EnableElection = FALSE; EnableFailedCommit = FALSE; EnableRevoke = TRUE; FaultBudget = 1; MaxUses = 1; Mutant = "none"; Nodes = { n1 , n2 , n3 }
  - LiveSpec. LiveSpec == Spec /\ \A c \in Clients :     /\ WF_vars(Retry(c)) /\ WF_vars(ApplyFor(c)) /\ WF_vars(JoinerRestart(c))     /\ WF_vars(ReceiveJoinReply(c)) /\ WF_vars(ApplyFirstPeerCall(c))
- overlapping_retries.cfg. SPECIFICATION Spec; Clients = { c1 , c2 }; EnableElection = TRUE; EnableFailedCommit = TRUE; EnableRevoke = TRUE; FaultBudget = 1; MaxUses = 1; Mutant = "none"; Nodes = { n1 , n2 , n3 }
  - Spec. Spec == Init /\ [][Next]_vars

</details>

## Journal

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809903)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Journal.cfg | pass | 480454 | 45 | 0 | 17.5 |  |
| Journal.replicate.cfg | pass | 1431850 | 34 | 0 | 37.3 |  |
| Journal.snapshot.cfg | pass | 79451 | 33 | 0 | 12.3 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| ack_before_commit | REC005_NoAckedWriteLost | REC005_NoAckedWriteLost | Journal.replicate.cfg | True | 4 | invariant REC005_NoAckedWriteLost violated, counterexample of 4 states |
| ack_before_write | FT005_NoAckWithoutPersist | FT005_NoAckWithoutPersist | Journal.replicate.cfg | True | 6 | invariant FT005_NoAckWithoutPersist violated, counterexample of 6 states |
| commit_per_command | REC006_ApplyAtEntryBoundary | REC006_ApplyAtEntryBoundary | Journal.cfg | True | 10 | invariant REC006_ApplyAtEntryBoundary violated, counterexample of 10 states |
| no_snapshot_to_lagging | REC007_StandbyCatchesUp | REC007_StandbyCatchesUp | Journal.snapshot.cfg | True | 18 | liveness property REC007_StandbyCatchesUp violated, counterexample of 18 states (lasso) |
| one_savepoint_for_batch | COO008_BatchEqualsSequence | COO008_BatchEqualsSequence | Journal.cfg | True | 12 | invariant COO008_BatchEqualsSequence violated, counterexample of 12 states |
| serve_after_core_stop | FT004_DeadCoreServesNothing | FT004_DeadCoreServesNothing | Journal.cfg | True | 3 | invariant FT004_DeadCoreServesNothing violated, counterexample of 3 states |
| storage_error_as_command_rejection | COO009_EntryAtomic | COO009_EntryAtomic | Journal.cfg | True | 9 | invariant COO009_EntryAtomic violated, counterexample of 9 states |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- Journal.cfg. SPECIFICATION Spec; Clients = { c1 , c2 }; FaultBudget = 1; Learner = n4; Mutant = "none"; Nodes = { n1 , n2 , n3 }; Profile = "apply"; Voters = { n1 , n2 , n3 }
  - Spec. Spec == Init /\ [][Next]_vars
- Journal.replicate.cfg. SPECIFICATION Spec; Clients = { c1 , c2 }; FaultBudget = 1; Learner = n4; Mutant = "none"; Nodes = { n1 , n2 , n3 }; Profile = "replicate"; Voters = { n1 , n2 , n3 }
  - Spec. Spec == Init /\ [][Next]_vars
- Journal.snapshot.cfg. SPECIFICATION LiveSpec; Clients = { c1 , c2 }; FaultBudget = 1; Learner = n4; Mutant = "none"; Nodes = { n1 , n2 , n3 , n4 }; Profile = "snapshot"; Voters = { n1 , n2 , n3 }
  - LiveSpec. LiveSpec == Spec /\ WF_vars(Restart(Learner))                  /\ WF_vars(InstallSnapshot(Learner)) /\ WF_vars(AppendEntries(Learner))                  /\ WF_vars(PersistLog(Learner)) /\ WF_vars(ApplyReplicatedEntry(Learner))

</details>

## Membership

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809873)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Membership.cfg | pass | 2024190 | 32 | 0 | 75.9 |  |
| Membership.live.cfg | pass | 208320 | 19 | 0 | 22.2 |  |
| Membership.voters.cfg | pass | 3775848 | 25 | 0 | 171.9 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| allocate_ignores_state | CON002_LeaveOnlyWhenEmpty | CON002_LeaveOnlyWhenEmpty | Membership.voters.cfg | True | 7 | invariant CON002_LeaveOnlyWhenEmpty violated, counterexample of 7 states |
| force_requires_joined | REC010_NeverJoinedRemovable | REC010_NeverJoinedRemovable | Membership.cfg | True | 5 | invariant REC010_NeverJoinedRemovable violated, counterexample of 5 states |
| never_replace_leaving_voter | COO014_LeavingVoterReplaced | COO014_LeavingVoterReplaced | Membership.live.cfg | True | 7 | liveness property COO014_LeavingVoterReplaced violated, counterexample of 7 states (lasso) |
| prefix_remove_skips_new_standby | COO014_LeavingVoterReplaced | COO014_LeavingVoterReplaced | Membership.live.cfg | True | 7 | liveness property COO014_LeavingVoterReplaced violated, counterexample of 7 states (lasso) |
| promote_lagging | COO013_PromoteOnlyCaughtUp | COO013_PromoteOnlyCaughtUp | Membership.voters.cfg | True | 6 | action property COO013_PromoteOnlyCaughtUp violated, counterexample of 6 states |
| replace_suspected | COO015_NoVoterChangeFromHintAlone | COO015_NoVoterChangeFromHintAlone | Membership.voters.cfg | True | 4 | action property COO015_NoVoterChangeFromHintAlone violated, counterexample of 4 states |
| voter_change_unchecked | COO016_QuorumPreserved | COO016_QuorumPreserved | Membership.voters.cfg | True | 5 | action property COO016_QuorumPreserved violated, counterexample of 5 states |

| Witness | Goal | Observed | Verdict | Trace states | Trace file |
| --- | --- | --- | --- | ---: | --- |
| init_machine_leaves | ClusterServesWithoutInitMachine | NotClusterServesWithoutInitMachine | pass | 11 | witness-init_machine_leaves.cex.json |
| late_allocation | DelayedPlacementAcrossLeaderChange | NotDelayedPlacementAcrossLeaderChange | pass | 5 | witness-late_allocation.cex.json |
| three_voters | ThreeVoters | NotThreeVoters | pass | 17 | witness-three_voters.cex.json |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- Membership.cfg. SPECIFICATION Spec; Enrolled <- MCEnrolledInit; ForceSet = { m2 , m3 }; InitLearners <- MCNone; InitVoters <- MCVotersInit; LeaveSet = { }; Machines <- MCMachines3; MaxAllocates = 0; MaxDups = 1; MaxJoinCrashes = 1; MaxLeaderChanges = 1; MaxLostReplies = 1; MaxSuspicions = 1; MaxUses = 2; MaxVoterCrashes = 1; Mutant = "none"; NumBlocks = 3
  - MCEnrolledInit. MCEnrolledInit == <<m1>>
  - MCNone. MCNone == {}
  - MCVotersInit. MCVotersInit == {m1}
  - MCMachines3. MCMachines3 == {m1, m2, m3}
  - Spec. Spec == Init /\ [][Next]_vars
- Membership.live.cfg. SPECIFICATION VoterLiveSpec; Enrolled <- MCEnrolled4; ForceSet = { }; InitLearners <- MCLearners1; InitVoters <- MCVoters3; LeaveSet = { m1 }; Machines <- MCMachines4; MaxAllocates = 1; MaxDups = 1; MaxJoinCrashes = 1; MaxLeaderChanges = 1; MaxLostReplies = 1; MaxSuspicions = 1; MaxUses = 1; MaxVoterCrashes = 1; Mutant = "none"; NumBlocks = 4
  - MCEnrolled4. MCEnrolled4 == <<m1, m2, m3, m4>>
  - MCLearners1. MCLearners1 == {m4}
  - MCVoters3. MCVoters3 == {m1, m2, m3}
  - MCMachines4. MCMachines4 == {m1, m2, m3, m4}
  - VoterLiveSpec. VoterLiveSpec == Spec /\ WF_vars(ReconcileLeaving) /\ WF_vars(CommitMembership)                       /\ WF_vars(ReconcileRemoval)
- Membership.voters.cfg. SPECIFICATION Spec; Enrolled <- MCEnrolled4; ForceSet = { m3 }; InitLearners <- MCLearners1; InitVoters <- MCVoters3; LeaveSet = { m1 , m2 }; Machines <- MCMachines4; MaxAllocates = 1; MaxDups = 1; MaxJoinCrashes = 1; MaxLeaderChanges = 1; MaxLostReplies = 1; MaxSuspicions = 1; MaxUses = 1; MaxVoterCrashes = 1; Mutant = "none"; NumBlocks = 4
  - MCEnrolled4. MCEnrolled4 == <<m1, m2, m3, m4>>
  - MCLearners1. MCLearners1 == {m4}
  - MCVoters3. MCVoters3 == {m1, m2, m3}
  - MCMachines4. MCMachines4 == {m1, m2, m3, m4}
  - Spec. Spec == Init /\ [][Next]_vars
- init_machine_leaves.cfg. SPECIFICATION Spec; Enrolled <- MCEnrolledInit; ForceSet = { m2 , m3 }; InitLearners <- MCNone; InitVoters <- MCVotersInit; LeaveSet = { m1 }; Machines <- MCMachines3; MaxAllocates = 0; MaxDups = 1; MaxJoinCrashes = 1; MaxLeaderChanges = 1; MaxLostReplies = 1; MaxSuspicions = 1; MaxUses = 2; MaxVoterCrashes = 1; Mutant = "none"; NumBlocks = 3
  - MCEnrolledInit. MCEnrolledInit == <<m1>>
  - MCNone. MCNone == {}
  - MCVotersInit. MCVotersInit == {m1}
  - MCMachines3. MCMachines3 == {m1, m2, m3}
  - Spec. Spec == Init /\ [][Next]_vars
- late_allocation.cfg. SPECIFICATION Spec; Enrolled <- MCEnrolled4; ForceSet = { m3 }; InitLearners <- MCLearners1; InitVoters <- MCVoters3; LeaveSet = { m1 , m2 }; Machines <- MCMachines4; MaxAllocates = 1; MaxDups = 1; MaxJoinCrashes = 1; MaxLeaderChanges = 1; MaxLostReplies = 1; MaxSuspicions = 1; MaxUses = 1; MaxVoterCrashes = 1; Mutant = "none"; NumBlocks = 4
  - MCEnrolled4. MCEnrolled4 == <<m1, m2, m3, m4>>
  - MCLearners1. MCLearners1 == {m4}
  - MCVoters3. MCVoters3 == {m1, m2, m3}
  - MCMachines4. MCMachines4 == {m1, m2, m3, m4}
  - Spec. Spec == Init /\ [][Next]_vars
- three_voters.cfg. SPECIFICATION Spec; Enrolled <- MCEnrolledInit; ForceSet = { m2 , m3 }; InitLearners <- MCNone; InitVoters <- MCVotersInit; LeaveSet = { }; Machines <- MCMachines3; MaxAllocates = 0; MaxDups = 1; MaxJoinCrashes = 1; MaxLeaderChanges = 1; MaxLostReplies = 1; MaxSuspicions = 1; MaxUses = 2; MaxVoterCrashes = 1; Mutant = "none"; NumBlocks = 3
  - MCEnrolledInit. MCEnrolledInit == <<m1>>
  - MCNone. MCNone == {}
  - MCVotersInit. MCVotersInit == {m1}
  - MCMachines3. MCMachines3 == {m1, m2, m3}
  - Spec. Spec == Init /\ [][Next]_vars

</details>

## Restore

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809879)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Restore.cfg | pass | 115540 | 26 | 0 | 3.2 |  |
| Restore.live.cfg | pass | 115540 | 26 | 0 | 8 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| restore_admits_old_voters | REC028_RestoreFencesOldCluster | REC028_RestoreFencesOldCluster | Restore.cfg | True | 6 | invariant REC028_RestoreFencesOldCluster violated, counterexample of 6 states |
| restore_keeps_old_reachable | REC027_RestoredClusterRunsWorkloads | REC027_RestoredClusterRunsWorkloads | Restore.live.cfg | True | 18 | liveness property REC027_RestoredClusterRunsWorkloads violated, counterexample of 18 states (lasso) |

| Witness | Goal | Observed | Verdict | Trace states | Trace file |
| --- | --- | --- | --- | ---: | --- |
| older_committed_index | RestoreToOlderCommittedIndex | NotRestoreToOlderCommittedIndex | pass | 15 | witness-older_committed_index.cex.json |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- Restore.cfg. SPECIFICATION Spec; Clients = { writer , operator }; FaultBudget = 1; Mutant = "none"; Nodes = { oldLeader , lostVoterA , lostVoterB , oldMember , fresh }
  - Spec. Spec == Init /\ [][Next]_vars
- Restore.live.cfg. SPECIFICATION LiveSpec; Clients = { writer , operator }; FaultBudget = 1; Mutant = "none"; Nodes = { oldLeader , lostVoterA , lostVoterB , oldMember , fresh }
  - LiveSpec. LiveSpec == Spec /\ WF_vars(ElectRestoredVoter) /\ WF_vars(RescheduleTimeout)                  /\ WF_vars(AllocateStateless) /\ WF_vars(StartStateless)
- older_committed_index.cfg. SPECIFICATION Spec; Clients = { writer , operator }; FaultBudget = 1; Mutant = "none"; Nodes = { oldLeader , lostVoterA , lostVoterB , oldMember , fresh }
  - Spec. Spec == Init /\ [][Next]_vars

</details>

## Webhook

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167810001)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Webhook.cfg | pass | 1535206 | 29 | 0 | 206.1 |  |
| Webhook.live-w05.cfg | pass | 85425 | 22 | 0 | 35.4 |  |
| Webhook.live.cfg | pass | 182846 | 22 | 0 | 75.5 |  |
| Webhook.proposed-quiet-tail.cfg | pass | 12084 | 15 | 0 | 6.8 |  |
| Webhook.proposed-resend.cfg | pass | 2850 | 14 | 0 | 4.3 |  |
| Webhook.quiet-tail.cfg | temporal | 5592 | 11 | 2136 | 4.4 | liveness property QuietTailRemoved violated, counterexample of 10 states (lasso) |
| Webhook.resend.cfg | temporal | 3996 | 14 | 0 | 4.9 | liveness property REC024_ResendAfterCrashBeforeAck violated, counterexample of 13 states (lasso) |
| Webhook.trim.cfg | pass | 30040 | 22 | 0 | 8 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| ack_overwrites | CON021_CursorMonotonic | CON021_CursorMonotonic | Webhook.cfg | True | 13 | action property CON021_CursorMonotonic violated, counterexample of 13 states |
| advance_on_failure | CursorNeverSkips | CursorNeverSkips | Webhook.cfg | True | 6 | invariant CursorNeverSkips violated, counterexample of 6 states |
| dead_letter_early | DeadLetterRecorded | DeadLetterRecorded | Webhook.cfg | True | 4 | invariant DeadLetterRecorded violated, counterexample of 4 states |
| id_per_attempt | IDM012_StableEventId | IDM012_StableEventId | Webhook.cfg | True | 6 | invariant IDM012_StableEventId violated, counterexample of 6 states |
| no_retry_after_failure | FT033_EveryEventDelivered | FT033_EveryEventDelivered | control-no_retry_after_failure.cfg | True | 3 | liveness property FT033_EveryEventDelivered violated, counterexample of 3 states (lasso) |
| prefix_dead_letter_local | CursorNeverSkips | CursorNeverSkips | Webhook.cfg | True | 6 | invariant CursorNeverSkips violated, counterexample of 6 states |
| resume_from_oldest | REC023_WatchNoGap | REC023_WatchNoGap | Webhook.cfg | True | 6 | invariant REC023_WatchNoGap violated, counterexample of 6 states |
| resume_from_sent | REC024_ResendAfterCrashBeforeAck | REC024_ResendAfterCrashBeforeAck | Webhook.proposed-resend.cfg | True | 11 | liveness property REC024_ResendAfterCrashBeforeAck violated, counterexample of 11 states (lasso) |
| retention_never_trims | QuietTailRemoved | QuietTailRemoved | Webhook.proposed-quiet-tail.cfg | True | 10 | liveness property QuietTailRemoved violated, counterexample of 10 states (lasso) |
| retry_forever | FT034_LaterEventsEventuallyDelivered | FT034_LaterEventsEventuallyDelivered | control-retry_forever.cfg | True | 10 | liveness property FT034_LaterEventsEventuallyDelivered violated, counterexample of 10 states (lasso) |
| trim_past_webhook | CursorNeverSkips | CursorNeverSkips | Webhook.cfg | True | 5 | invariant CursorNeverSkips violated, counterexample of 5 states |
| trim_to_acknowledged_webhook | RES020_RetainedForAllSubscribers | RES020_RetainedForAllSubscribers | Webhook.trim.cfg | True | 5 | invariant RES020_RetainedForAllSubscribers violated, counterexample of 5 states |

| Witness | Goal | Observed | Verdict | Trace states | Trace file |
| --- | --- | --- | --- | ---: | --- |
| concurrent_replay | ConcurrentReplay | NotConcurrentReplay | pass | 14 | witness-concurrent_replay.cex.json |
| delivered | Delivered | NotDelivered | pass | 8 | witness-delivered.cex.json |
| two_subscribers | BothSubscribersProtected | NotBothSubscribersProtected | pass | 7 | witness-two_subscribers.cex.json |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- Webhook.cfg. SPECIFICATION Spec; KeepBoundary = FALSE; Machines <- MCMachines; MaxDeposed = 1; MaxLeaderCrashes = 1; MaxLostAcks = 1; MaxReceiverDown = 1; Mutant = "none"; NoLeader = "none"; NumEvents = 3; OmittedEvent = 0; Poison = 2; ReplayBarrier = FALSE; Retention = TRUE; RetryLimit = 2; TrackReceipts = FALSE; Watchers <- MCWatchers; Watching = TRUE; Webhooks <- MCWebhooks; symmetry=MCSymmetry
  - MCMachines. MCMachines == {m1, m2, m3}
  - Spec. Spec == Init /\ [][Next]_vars
  - MCWatchers. MCWatchers == {"w1", "w2"}
  - MCWebhooks. MCWebhooks == {"h1"}
- Webhook.live-w05.cfg. SPECIFICATION LiveSpec; KeepBoundary = FALSE; Machines <- MCMachines; MaxDeposed = 1; MaxLeaderCrashes = 1; MaxLostAcks = 1; MaxReceiverDown = 1; Mutant = "none"; NoLeader = "none"; NumEvents = 3; OmittedEvent = 0; Poison = 2; ReplayBarrier = FALSE; Retention = FALSE; RetryLimit = 2; TrackReceipts = FALSE; Watchers <- MCWatchers; Watching = FALSE; Webhooks <- MCWebhooks
  - MCMachines. MCMachines == {m1, m2, m3}
  - LiveSpec. LiveSpec == Spec /\ Fairness
  - MCWatchers. MCWatchers == {"w1", "w2"}
  - MCWebhooks. MCWebhooks == {"h1"}
- Webhook.live.cfg. SPECIFICATION LiveSpec; KeepBoundary = FALSE; Machines <- MCMachines; MaxDeposed = 1; MaxLeaderCrashes = 1; MaxLostAcks = 1; MaxReceiverDown = 1; Mutant = "none"; NoLeader = "none"; NumEvents = 3; OmittedEvent = 0; Poison = 0; ReplayBarrier = FALSE; Retention = FALSE; RetryLimit = 2; TrackReceipts = FALSE; Watchers <- MCWatchers; Watching = FALSE; Webhooks <- MCWebhooks
  - MCMachines. MCMachines == {m1, m2, m3}
  - LiveSpec. LiveSpec == Spec /\ Fairness
  - MCWatchers. MCWatchers == {"w1", "w2"}
  - MCWebhooks. MCWebhooks == {"h1"}
- Webhook.proposed-quiet-tail.cfg. SPECIFICATION RetentionLiveSpec; KeepBoundary = FALSE; Machines <- MCMachines; MaxDeposed = 1; MaxLeaderCrashes = 0; MaxLostAcks = 0; MaxReceiverDown = 1; Mutant = "none"; NoLeader = "none"; NumEvents = 1; OmittedEvent = 0; Poison = 0; ReplayBarrier = FALSE; Retention = TRUE; RetryLimit = 2; TrackReceipts = FALSE; Watchers <- MCWatchers; Watching = FALSE; Webhooks <- MCPair
  - MCMachines. MCMachines == {m1, m2, m3}
  - RetentionLiveSpec. RetentionLiveSpec == LiveSpec /\ WF_vars(TrimLog)
  - MCWatchers. MCWatchers == {"w1", "w2"}
  - MCPair. MCPair == {"h1", "h2"}
- Webhook.proposed-resend.cfg. SPECIFICATION LiveSpec; KeepBoundary = FALSE; Machines <- MCMachines; MaxDeposed = 0; MaxLeaderCrashes = 1; MaxLostAcks = 1; MaxReceiverDown = 0; Mutant = "none"; NoLeader = "none"; NumEvents = 2; OmittedEvent = 0; Poison = 0; ReplayBarrier = TRUE; Retention = FALSE; RetryLimit = 2; TrackReceipts = FALSE; Watchers <- MCWatchers; Watching = FALSE; Webhooks <- MCPair
  - MCMachines. MCMachines == {m1, m2, m3}
  - LiveSpec. LiveSpec == Spec /\ Fairness
  - MCWatchers. MCWatchers == {"w1", "w2"}
  - MCPair. MCPair == {"h1", "h2"}
- Webhook.quiet-tail.cfg. SPECIFICATION RetentionLiveSpec; KeepBoundary = TRUE; Machines <- MCMachines; MaxDeposed = 1; MaxLeaderCrashes = 0; MaxLostAcks = 0; MaxReceiverDown = 1; Mutant = "none"; NoLeader = "none"; NumEvents = 1; OmittedEvent = 0; Poison = 0; ReplayBarrier = FALSE; Retention = TRUE; RetryLimit = 2; TrackReceipts = FALSE; Watchers <- MCWatchers; Watching = FALSE; Webhooks <- MCPair
  - MCMachines. MCMachines == {m1, m2, m3}
  - RetentionLiveSpec. RetentionLiveSpec == LiveSpec /\ WF_vars(TrimLog)
  - MCWatchers. MCWatchers == {"w1", "w2"}
  - MCPair. MCPair == {"h1", "h2"}
- Webhook.resend.cfg. SPECIFICATION LiveSpec; KeepBoundary = FALSE; Machines <- MCMachines; MaxDeposed = 0; MaxLeaderCrashes = 1; MaxLostAcks = 1; MaxReceiverDown = 0; Mutant = "none"; NoLeader = "none"; NumEvents = 2; OmittedEvent = 0; Poison = 0; ReplayBarrier = FALSE; Retention = FALSE; RetryLimit = 2; TrackReceipts = FALSE; Watchers <- MCWatchers; Watching = FALSE; Webhooks <- MCPair
  - MCMachines. MCMachines == {m1, m2, m3}
  - LiveSpec. LiveSpec == Spec /\ Fairness
  - MCWatchers. MCWatchers == {"w1", "w2"}
  - MCPair. MCPair == {"h1", "h2"}
- Webhook.trim.cfg. SPECIFICATION Spec; KeepBoundary = TRUE; Machines <- MCMachines; MaxDeposed = 1; MaxLeaderCrashes = 0; MaxLostAcks = 0; MaxReceiverDown = 1; Mutant = "none"; NoLeader = "none"; NumEvents = 2; OmittedEvent = 0; Poison = 0; ReplayBarrier = FALSE; Retention = TRUE; RetryLimit = 2; TrackReceipts = FALSE; Watchers <- MCWatchers; Watching = FALSE; Webhooks <- MCPair; symmetry=MCSymmetry
  - MCMachines. MCMachines == {m1, m2, m3}
  - Spec. Spec == Init /\ [][Next]_vars
  - MCWatchers. MCWatchers == {"w1", "w2"}
  - MCPair. MCPair == {"h1", "h2"}
- concurrent_replay.cfg. SPECIFICATION LiveSpec; KeepBoundary = FALSE; Machines <- MCMachines; MaxDeposed = 0; MaxLeaderCrashes = 1; MaxLostAcks = 1; MaxReceiverDown = 0; Mutant = "none"; NoLeader = "none"; NumEvents = 2; OmittedEvent = 0; Poison = 0; ReplayBarrier = TRUE; Retention = FALSE; RetryLimit = 2; TrackReceipts = FALSE; Watchers <- MCWatchers; Watching = FALSE; Webhooks <- MCPair
  - MCMachines. MCMachines == {m1, m2, m3}
  - LiveSpec. LiveSpec == Spec /\ Fairness
  - MCWatchers. MCWatchers == {"w1", "w2"}
  - MCPair. MCPair == {"h1", "h2"}
- delivered.cfg. SPECIFICATION Spec; KeepBoundary = FALSE; Machines <- MCMachines; MaxDeposed = 0; MaxLeaderCrashes = 0; MaxLostAcks = 0; MaxReceiverDown = 0; Mutant = "none"; NoLeader = "none"; NumEvents = 3; OmittedEvent = 2; Poison = 0; ReplayBarrier = FALSE; Retention = FALSE; RetryLimit = 2; TrackReceipts = TRUE; Watchers <- MCWatchers; Watching = FALSE; Webhooks <- MCWebhooks; symmetry=MCSymmetry
  - MCMachines. MCMachines == {m1, m2, m3}
  - Spec. Spec == Init /\ [][Next]_vars
  - MCWatchers. MCWatchers == {"w1", "w2"}
  - MCWebhooks. MCWebhooks == {"h1"}
- two_subscribers.cfg. SPECIFICATION Spec; KeepBoundary = TRUE; Machines <- MCMachines; MaxDeposed = 1; MaxLeaderCrashes = 0; MaxLostAcks = 0; MaxReceiverDown = 1; Mutant = "none"; NoLeader = "none"; NumEvents = 2; OmittedEvent = 0; Poison = 0; ReplayBarrier = FALSE; Retention = TRUE; RetryLimit = 2; TrackReceipts = FALSE; Watchers <- MCWatchers; Watching = FALSE; Webhooks <- MCPair; symmetry=MCSymmetry
  - MCMachines. MCMachines == {m1, m2, m3}
  - Spec. Spec == Init /\ [][Next]_vars
  - MCWatchers. MCWatchers == {"w1", "w2"}
  - MCPair. MCPair == {"h1", "h2"}

</details>

## WebhookEdit

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167809948)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| WebhookEdit.cfg | pass | 14280 | 11 | 0 | 1.5 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| accept_stale_generation | COR110_DeliveryFollowsSubscription | COR110_DeliveryFollowsSubscription | WebhookEdit.cfg | True | 5 | invariant COR110_DeliveryFollowsSubscription violated, counterexample of 5 states |
| ack_stale_generation | COR110_DeliveryFollowsSubscription | COR110_DeliveryFollowsSubscription | WebhookEdit.cfg | True | 6 | invariant COR110_DeliveryFollowsSubscription violated, counterexample of 6 states |
| forget_receiver_receipt | COR110_DeliveryFollowsSubscription | COR110_DeliveryFollowsSubscription | WebhookEdit.cfg | True | 6 | invariant COR110_DeliveryFollowsSubscription violated, counterexample of 6 states |
| list_stale_config | COR110_DeliveryFollowsSubscription | COR110_DeliveryFollowsSubscription | WebhookEdit.cfg | True | 3 | invariant COR110_DeliveryFollowsSubscription violated, counterexample of 3 states |
| send_worker_snapshot | COR110_DeliveryFollowsSubscription | COR110_DeliveryFollowsSubscription | WebhookEdit.cfg | True | 4 | invariant COR110_DeliveryFollowsSubscription violated, counterexample of 4 states |

| Witness | Goal | Observed | Verdict | Trace states | Trace file |
| --- | --- | --- | --- | ---: | --- |
| DeletedInFlightRejected | DeletedInFlightRejected | NotDeletedInFlightRejected | pass | 5 | witness-DeletedInFlightRejected.cex.json |
| EditFiltersEvent | EditFiltersEvent | NotEditFiltersEvent | pass | 3 | witness-EditFiltersEvent.cex.json |
| EditedBacklogDelivered | EditedBacklogDelivered | NotEditedBacklogDelivered | pass | 6 | witness-EditedBacklogDelivered.cex.json |
| LostAckRecovered | LostAckRecovered | NotLostAckRecovered | pass | 7 | witness-LostAckRecovered.cex.json |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- WebhookEdit.cfg. SPECIFICATION Spec; Clients = { "c1" , "c2" }; MaxElections = 1; MaxLoss = 1; MaxOutage = 1; Mutant = "none"; Nodes = { "n1" , "n2" , "n3" }
  - Spec. Spec == Init /\ [][Next]_vars
- DeletedInFlightRejected.cfg. SPECIFICATION Spec; Clients = { "c1" , "c2" }; MaxElections = 1; MaxLoss = 1; MaxOutage = 1; Mutant = "none"; Nodes = { "n1" , "n2" , "n3" }
  - Spec. Spec == Init /\ [][Next]_vars
- EditFiltersEvent.cfg. SPECIFICATION Spec; Clients = { "c1" , "c2" }; MaxElections = 1; MaxLoss = 1; MaxOutage = 1; Mutant = "none"; Nodes = { "n1" , "n2" , "n3" }
  - Spec. Spec == Init /\ [][Next]_vars
- EditedBacklogDelivered.cfg. SPECIFICATION Spec; Clients = { "c1" , "c2" }; MaxElections = 1; MaxLoss = 1; MaxOutage = 1; Mutant = "none"; Nodes = { "n1" , "n2" , "n3" }
  - Spec. Spec == Init /\ [][Next]_vars
- LostAckRecovered.cfg. SPECIFICATION Spec; Clients = { "c1" , "c2" }; MaxElections = 1; MaxLoss = 1; MaxOutage = 1; Mutant = "none"; Nodes = { "n1" , "n2" , "n3" }
  - Spec. Spec == Init /\ [][Next]_vars

</details>

## WorkloadNetwork

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167810035)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| WorkloadNetwork.cfg | pass | 18420 | 17 | 0 | 2.7 |  |
| WorkloadNetwork.res017.cfg | pass | 2106 | 13 | 0 | 1.5 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| release_block_on_leaving | RES017_UniqueAddressOwnership | RES017_UniqueAddressOwnership | WorkloadNetwork.res017.cfg | True | 3 | invariant RES017_UniqueAddressOwnership violated, counterexample of 3 states |
| reuse_after_row_delete | SEC017_NoStaleAllowAfterReuse | SEC017_NoStaleAllowAfterReuse | WorkloadNetwork.cfg | True | 4 | invariant SEC017_NoStaleAllowAfterReuse violated, counterexample of 4 states |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- WorkloadNetwork.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; DelayBudget = 1; LeaderBudget = 1; LostReplyBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "policy"; Mutant = "none"; PartitionBudget = 1; ReorderBudget = 1
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadNetwork.res017.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; DelayBudget = 0; LeaderBudget = 0; LostReplyBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "block"; Mutant = "none"; PartitionBudget = 0; ReorderBudget = 0
  - Spec. Spec == Init /\ [][Next]_vars

</details>

## WorkloadPlacement

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167810139)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| WorkloadPlacement.cfg | pass | 104692 | 20 | 0 | 22.3 |  |
| WorkloadPlacement.con009.cfg | pass | 9397862 | 22 | 0 | 467.4 |  |
| WorkloadPlacement.con010.cfg | pass | 49742 | 10 | 0 | 4 |  |
| WorkloadPlacement.con011.cfg | pass | 7022 | 9 | 0 | 2.7 |  |
| WorkloadPlacement.con012.cfg | pass | 3590 | 15 | 0 | 2.1 |  |
| WorkloadPlacement.cor034.cfg | pass | 7424 | 18 | 0 | 5.3 |  |
| WorkloadPlacement.cor042.cfg | pass | 814 | 8 | 0 | 1.4 |  |
| WorkloadPlacement.rec011.cfg | pass | 10026 | 13 | 0 | 3.7 |  |
| WorkloadPlacement.res006.cfg | pass | 2549726 | 26 | 0 | 180.3 |  |
| WorkloadPlacement.res008.cfg | pass | 1802934 | 17 | 0 | 73.4 |  |
| WorkloadPlacement.res009.cfg | pass | 17558 | 11 | 0 | 2.7 |  |
| WorkloadPlacement.res011.cfg | pass | 2592 | 13 | 0 | 2.5 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| allocate_without_pod | CON009_NothingAfterDelete | CON009_NothingAfterDelete | WorkloadPlacement.con009.cfg | True | 4 | invariant CON009_NothingAfterDelete violated, counterexample of 4 states |
| commit_noop_scale | CON008_OrdinalsWithinReplicas | CON008_OrdinalsWithinReplicas | WorkloadPlacement.cfg | True | 2 | invariant CON008_OrdinalsWithinReplicas violated, counterexample of 2 states |
| ignore_depends_on | COR042_DependsOnOrder | COR042_DependsOnOrder | WorkloadPlacement.cor042.cfg | True | 4 | invariant COR042_DependsOnOrder violated, counterexample of 4 states |
| leave_scaled_down_ordinals | CON008_OrdinalsEventuallyConverge | CON008_OrdinalsEventuallyConverge | WorkloadPlacement.cfg | True | 8 | liveness property CON008_OrdinalsEventuallyConverge violated, counterexample of 8 states (lasso) |
| never_start_listed | COR034_AllInstancesEventuallyRunning | COR034_AllInstancesEventuallyRunning | WorkloadPlacement.cor034.cfg | True | 13 | liveness property COR034_AllInstancesEventuallyRunning violated, counterexample of 13 states (lasso) |
| no_capacity_check_in_apply | RES009_NoOverCapacity | RES009_NoOverCapacity | WorkloadPlacement.res009.cfg | True | 5 | invariant RES009_NoOverCapacity violated, counterexample of 5 states |
| no_eligibility_check_in_apply | CON010_NoAllocationOnIneligibleMachine | CON010_NoAllocationOnIneligibleMachine | WorkloadPlacement.con010.cfg | True | 4 | invariant CON010_NoAllocationOnIneligibleMachine violated, counterexample of 4 states |
| no_isolation_check_in_apply | CON011_IsolationHeld | CON011_IsolationHeld | WorkloadPlacement.con011.cfg | True | 5 | invariant CON011_IsolationHeld violated, counterexample of 5 states |
| no_owner_check_in_apply | CON012_SingleOwner | CON012_SingleOwner | WorkloadPlacement.con012.cfg | True | 5 | invariant CON012_SingleOwner violated, counterexample of 5 states |
| no_repropose_after_reject | REC011_PendingEventuallyRuns | REC011_PendingEventuallyRuns | WorkloadPlacement.rec011.cfg | True | 7 | liveness property REC011_PendingEventuallyRuns violated, counterexample of 7 states (lasso) |
| no_shortage_dedupe | RES011_OneCapacityEventPerShortage | RES011_OneCapacityEventPerShortage | WorkloadPlacement.res011.cfg | True | 3 | invariant RES011_OneCapacityEventPerShortage violated, counterexample of 3 states |
| quota_from_scheduler | RES008_AppQuotaHeld | RES008_AppQuotaHeld | WorkloadPlacement.res008.cfg | True | 7 | invariant RES008_AppQuotaHeld violated, counterexample of 7 states |
| release_leaks_reservation | RES006_NoLeakedReservation | RES006_NoLeakedReservation | WorkloadPlacement.res006.cfg | True | 5 | invariant RES006_NoLeakedReservation violated, counterexample of 5 states |
| skip_shortage_event | RES011_PersistentShortageEmitsEvent | RES011_PersistentShortageEmitsEvent | WorkloadPlacement.res011.cfg | True | 9 | liveness property RES011_PersistentShortageEmitsEvent violated, counterexample of 9 states (lasso) |
| status_ignores_pod_incarnation | CON009_NothingAfterDelete | CON009_NothingAfterDelete | WorkloadPlacement.con009.cfg | True | 6 | invariant CON009_NothingAfterDelete violated, counterexample of 6 states |
| trust_scheduler_ordinal | CON008_OrdinalsWithinReplicas | CON008_OrdinalsWithinReplicas | WorkloadPlacement.cfg | True | 4 | invariant CON008_OrdinalsWithinReplicas violated, counterexample of 4 states |

| Witness | Goal | Observed | Verdict | Trace states | Trace file |
| --- | --- | --- | --- | ---: | --- |
| all_instances_running | AllInstancesRunning | NotAllInstancesRunning | pass | 17 | witness-all_instances_running.cex.json |
| pending_recovers_after_stale_reject | PendingRecoveredAfterStaleReject | NotPendingRecoveredAfterStaleReject | pass | 12 | witness-pending_recovers_after_stale_reject.cex.json |
| racing_scales_converge | RacingScalesConverge | NotRacingScalesConverge | pass | 11 | witness-racing_scales_converge.cex.json |
| shortages_recur_after_scale | ShortagesRecurAfterScale | NotShortagesRecurAfterScale | pass | 9 | witness-shortages_recur_after_scale.cex.json |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- WorkloadPlacement.cfg. SPECIFICATION OrdinalSpec; Clients = { 1 , 2 }; CordonBudget = 0; CrashBudget = 0; DelayBudget = 1; DuplicateBudget = 0; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "ordinals"; Mutant = "none"; QuorumBudget = 0; StartFailureBudget = 0; SuspicionBudget = 0
  - OrdinalSpec. OrdinalSpec == LiveSpec /\ (\A i \in Items : WF_vars(ReleaseStopping(i)))
- WorkloadPlacement.con009.cfg. SPECIFICATION Spec; Clients = { c1 , c2 }; CordonBudget = 0; CrashBudget = 0; DelayBudget = 1; DuplicateBudget = 1; LeaderBudget = 0; Machines = { m1 , m2 , m3 }; Mode = "delete"; Mutant = "none"; QuorumBudget = 0; StartFailureBudget = 0; SuspicionBudget = 0; symmetry=PlacementSymmetry
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadPlacement.con010.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; CordonBudget = 0; CrashBudget = 0; DelayBudget = 1; DuplicateBudget = 0; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "eligibility"; Mutant = "none"; QuorumBudget = 0; StartFailureBudget = 0; SuspicionBudget = 1
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadPlacement.con011.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; CordonBudget = 0; CrashBudget = 0; DelayBudget = 1; DuplicateBudget = 0; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "isolation"; Mutant = "none"; QuorumBudget = 0; StartFailureBudget = 0; SuspicionBudget = 0
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadPlacement.con012.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; CordonBudget = 0; CrashBudget = 0; DelayBudget = 1; DuplicateBudget = 1; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "owner"; Mutant = "none"; QuorumBudget = 0; StartFailureBudget = 0; SuspicionBudget = 0
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadPlacement.cor034.cfg. SPECIFICATION LiveSpec; Clients = { 1 , 2 }; CordonBudget = 0; CrashBudget = 0; DelayBudget = 0; DuplicateBudget = 0; LeaderBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "app"; Mutant = "none"; QuorumBudget = 0; StartFailureBudget = 0; SuspicionBudget = 0
  - LiveSpec. LiveSpec == Spec /\ WF_vars(RecoverQuorum) /\ WF_vars(CommitHeld)             /\ (\A c \in Clients : WF_vars(CommitQueued(c)))             /\ (\A i \in Items : WF_vars(Retry(i)) /\ WF_vars(ReconcileStart(i)))
- WorkloadPlacement.cor042.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; CordonBudget = 0; CrashBudget = 0; DelayBudget = 0; DuplicateBudget = 0; LeaderBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "dependency"; Mutant = "none"; QuorumBudget = 0; StartFailureBudget = 0; SuspicionBudget = 0
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadPlacement.rec011.cfg. SPECIFICATION LiveSpec; Clients = { 1 , 2 }; CordonBudget = 1; CrashBudget = 0; DelayBudget = 1; DuplicateBudget = 0; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "pending"; Mutant = "none"; QuorumBudget = 1; StartFailureBudget = 0; SuspicionBudget = 0
  - LiveSpec. LiveSpec == Spec /\ WF_vars(RecoverQuorum) /\ WF_vars(CommitHeld)             /\ (\A c \in Clients : WF_vars(CommitQueued(c)))             /\ (\A i \in Items : WF_vars(Retry(i)) /\ WF_vars(ReconcileStart(i)))
- WorkloadPlacement.res006.cfg. SPECIFICATION Spec; Clients = { c1 , c2 }; CordonBudget = 0; CrashBudget = 1; DelayBudget = 0; DuplicateBudget = 1; LeaderBudget = 1; Machines = { m1 , m2 , m3 }; Mode = "reservation"; Mutant = "none"; QuorumBudget = 0; StartFailureBudget = 1; SuspicionBudget = 1; symmetry=PlacementSymmetry
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadPlacement.res008.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; CordonBudget = 0; CrashBudget = 0; DelayBudget = 1; DuplicateBudget = 0; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "quota"; Mutant = "none"; QuorumBudget = 0; StartFailureBudget = 0; SuspicionBudget = 0
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadPlacement.res009.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; CordonBudget = 0; CrashBudget = 0; DelayBudget = 1; DuplicateBudget = 1; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "capacity"; Mutant = "none"; QuorumBudget = 0; StartFailureBudget = 0; SuspicionBudget = 0
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadPlacement.res011.cfg. SPECIFICATION ShortageSpec; Clients = { 1 , 2 }; CordonBudget = 0; CrashBudget = 0; DelayBudget = 0; DuplicateBudget = 1; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "shortage"; Mutant = "none"; QuorumBudget = 0; StartFailureBudget = 0; SuspicionBudget = 0
  - ShortageSpec. ShortageSpec == Spec /\ (\A i \in Items : WF_vars(RecordShortage(i)))
- all_instances_running.cfg. SPECIFICATION LiveSpec; Clients = { 1 , 2 }; CordonBudget = 0; CrashBudget = 0; DelayBudget = 0; DuplicateBudget = 0; LeaderBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "app"; Mutant = "none"; QuorumBudget = 0; StartFailureBudget = 0; SuspicionBudget = 0
  - LiveSpec. LiveSpec == Spec /\ WF_vars(RecoverQuorum) /\ WF_vars(CommitHeld)             /\ (\A c \in Clients : WF_vars(CommitQueued(c)))             /\ (\A i \in Items : WF_vars(Retry(i)) /\ WF_vars(ReconcileStart(i)))
- pending_recovers_after_stale_reject.cfg. SPECIFICATION LiveSpec; Clients = { 1 , 2 }; CordonBudget = 1; CrashBudget = 0; DelayBudget = 1; DuplicateBudget = 0; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "pending"; Mutant = "none"; QuorumBudget = 1; StartFailureBudget = 0; SuspicionBudget = 0
  - LiveSpec. LiveSpec == Spec /\ WF_vars(RecoverQuorum) /\ WF_vars(CommitHeld)             /\ (\A c \in Clients : WF_vars(CommitQueued(c)))             /\ (\A i \in Items : WF_vars(Retry(i)) /\ WF_vars(ReconcileStart(i)))
- racing_scales_converge.cfg. SPECIFICATION OrdinalSpec; Clients = { 1 , 2 }; CordonBudget = 0; CrashBudget = 0; DelayBudget = 1; DuplicateBudget = 0; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "ordinals"; Mutant = "none"; QuorumBudget = 0; StartFailureBudget = 0; SuspicionBudget = 0
  - OrdinalSpec. OrdinalSpec == LiveSpec /\ (\A i \in Items : WF_vars(ReleaseStopping(i)))
- shortages_recur_after_scale.cfg. SPECIFICATION ShortageSpec; Clients = { 1 , 2 }; CordonBudget = 0; CrashBudget = 0; DelayBudget = 0; DuplicateBudget = 1; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "shortage"; Mutant = "none"; QuorumBudget = 0; StartFailureBudget = 0; SuspicionBudget = 0
  - ShortageSpec. ShortageSpec == Spec /\ (\A i \in Items : WF_vars(RecordShortage(i)))

</details>

## WorkloadReconcile

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167810086)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| WorkloadReconcile.cfg | pass | 6414 | 14 | 0 | 1.5 |  |
| WorkloadReconcile.con017.cfg | pass | 3754320 | 25 | 0 | 90.5 |  |
| WorkloadReconcile.ft013.cfg | pass | 180 | 7 | 0 | 0.9 |  |
| WorkloadReconcile.ft015.cfg | pass | 3258 | 11 | 0 | 1.3 |  |
| WorkloadReconcile.ft016.cfg | pass | 54 | 5 | 0 | 1 |  |
| WorkloadReconcile.idm010.cfg | pass | 180 | 8 | 0 | 1 |  |
| WorkloadReconcile.rec001.cfg | pass | 36 | 5 | 0 | 0.9 |  |
| WorkloadReconcile.rec014.cfg | pass | 174 | 9 | 0 | 1 |  |
| WorkloadReconcile.rec015.cfg | pass | 126 | 7 | 0 | 1 |  |
| WorkloadReconcile.rec016.cfg | pass | 774 | 11 | 0 | 1 |  |
| WorkloadReconcile.rec017.cfg | pass | 22452 | 15 | 0 | 3 |  |
| WorkloadReconcile.res016.cfg | pass | 26532 | 17 | 0 | 2.3 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| adopt_only_recorded | REC014_NoDuplicateContainer | REC014_NoDuplicateContainer | WorkloadReconcile.rec014.cfg | True | 7 | invariant REC014_NoDuplicateContainer violated, counterexample of 7 states |
| apply_older_delta | CON016_ViewNeverRunsReleasedAllocation | CON016_ViewNeverRunsReleasedAllocation | WorkloadReconcile.cfg | True | 5 | invariant CON016_ViewNeverRunsReleasedAllocation violated, counterexample of 5 states |
| failed_list_is_empty | FT013_NoConfirmWithoutRuntime | FT013_NoConfirmWithoutRuntime | WorkloadReconcile.ft013.cfg | True | 3 | invariant FT013_NoConfirmWithoutRuntime violated, counterexample of 3 states |
| ignore_digest_mismatch | REC017_ViewConvergesAfterMismatch | REC017_ViewConvergesAfterMismatch | WorkloadReconcile.rec017.cfg | True | 8 | liveness property REC017_ViewConvergesAfterMismatch violated, counterexample of 8 states (lasso) |
| prefix_fence_on_host_boot_only | REC016_BootFencing | REC016_BootFencing | WorkloadReconcile.rec016.cfg | True | 5 | invariant REC016_BootFencing violated, counterexample of 5 states |
| prefix_report_names_allocation | CON017_StatusOnlyForCurrentAllocation | CON017_StatusOnlyForCurrentAllocation | WorkloadReconcile.con017.cfg | True | 4 | invariant CON017_StatusOnlyForCurrentAllocation violated, counterexample of 4 states |
| record_every_report | IDM010_RepeatedStatusHasNoEffect | IDM010_RepeatedStatusHasNoEffect | WorkloadReconcile.idm010.cfg | True | 5 | invariant IDM010_RepeatedStatusHasNoEffect violated, counterexample of 5 states |
| recreate_on_adopt | REC001_AdoptNeverRestarts | REC001_AdoptNeverRestarts | WorkloadReconcile.rec001.cfg | True | 4 | invariant REC001_AdoptNeverRestarts violated, counterexample of 4 states |
| restart_needs_voter | FT016_ListedContainerRestarted | FT016_ListedContainerRestarted | WorkloadReconcile.ft016.cfg | True | 3 | liveness property FT016_ListedContainerRestarted violated, counterexample of 3 states (lasso) |
| start_before_remove | RES016_NoPhysicalOvercommit | RES016_NoPhysicalOvercommit | WorkloadReconcile.res016.cfg | True | 5 | invariant RES016_NoPhysicalOvercommit violated, counterexample of 5 states |
| stop_on_poll_failure | FT015_NoStopWithoutCommit | FT015_NoStopWithoutCommit | WorkloadReconcile.ft015.cfg | True | 4 | invariant FT015_NoStopWithoutCommit violated, counterexample of 4 states |
| wait_for_voter_always | REC015_StatelessStartFromCache | REC015_StatelessStartFromCache | WorkloadReconcile.rec015.cfg | True | 3 | liveness property REC015_StatelessStartFromCache violated, counterexample of 3 states (lasso) |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- WorkloadReconcile.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; CrashBudget = 0; DelayBudget = 1; DuplicateBudget = 1; ExitBudget = 0; ForceBudget = 0; LeaderBudget = 0; LossBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "views"; Mutant = "none"; PartitionBudget = 0; QuorumBudget = 0; RebootBudget = 0; ReorderBudget = 1; RuntimeBudget = 0; SuspectBudget = 0
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadReconcile.con017.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; CrashBudget = 0; DelayBudget = 1; DuplicateBudget = 1; ExitBudget = 0; ForceBudget = 0; LeaderBudget = 0; LossBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "status"; Mutant = "none"; PartitionBudget = 0; QuorumBudget = 0; RebootBudget = 0; ReorderBudget = 0; RuntimeBudget = 0; SuspectBudget = 1
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadReconcile.ft013.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; CrashBudget = 0; DelayBudget = 0; DuplicateBudget = 0; ExitBudget = 0; ForceBudget = 0; LeaderBudget = 0; LossBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "runtime"; Mutant = "none"; PartitionBudget = 0; QuorumBudget = 0; RebootBudget = 0; ReorderBudget = 0; RuntimeBudget = 1; SuspectBudget = 0
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadReconcile.ft015.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; CrashBudget = 0; DelayBudget = 1; DuplicateBudget = 0; ExitBudget = 0; ForceBudget = 0; LeaderBudget = 0; LossBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "quorum"; Mutant = "none"; PartitionBudget = 0; QuorumBudget = 1; RebootBudget = 0; ReorderBudget = 0; RuntimeBudget = 0; SuspectBudget = 1
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadReconcile.ft016.cfg. SPECIFICATION LiveSpec; Clients = { 1 , 2 }; CrashBudget = 0; DelayBudget = 0; DuplicateBudget = 0; ExitBudget = 1; ForceBudget = 0; LeaderBudget = 0; LossBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "restart"; Mutant = "none"; PartitionBudget = 0; QuorumBudget = 1; RebootBudget = 0; ReorderBudget = 0; RuntimeBudget = 0; SuspectBudget = 0
  - LiveSpec. LiveSpec == Spec /\ WF_vars(MachineDaemonRestart) /\ WF_vars(ServeView)                  /\ WF_vars(ReconcileStart) /\ WF_vars(RecoverRuntime)
- WorkloadReconcile.idm010.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; CrashBudget = 0; DelayBudget = 0; DuplicateBudget = 1; ExitBudget = 0; ForceBudget = 0; LeaderBudget = 1; LossBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "dedupe"; Mutant = "none"; PartitionBudget = 0; QuorumBudget = 0; RebootBudget = 0; ReorderBudget = 0; RuntimeBudget = 0; SuspectBudget = 0
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadReconcile.rec001.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; CrashBudget = 1; DelayBudget = 0; DuplicateBudget = 0; ExitBudget = 0; ForceBudget = 0; LeaderBudget = 0; LossBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "adopt"; Mutant = "none"; PartitionBudget = 0; QuorumBudget = 0; RebootBudget = 0; ReorderBudget = 0; RuntimeBudget = 0; SuspectBudget = 0
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadReconcile.rec014.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; CrashBudget = 1; DelayBudget = 0; DuplicateBudget = 0; ExitBudget = 0; ForceBudget = 0; LeaderBudget = 0; LossBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "duplicate"; Mutant = "none"; PartitionBudget = 0; QuorumBudget = 0; RebootBudget = 0; ReorderBudget = 0; RuntimeBudget = 0; SuspectBudget = 0
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadReconcile.rec015.cfg. SPECIFICATION LiveSpec; Clients = { 1 , 2 }; CrashBudget = 0; DelayBudget = 0; DuplicateBudget = 0; ExitBudget = 0; ForceBudget = 0; LeaderBudget = 0; LossBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "cache"; Mutant = "none"; PartitionBudget = 1; QuorumBudget = 0; RebootBudget = 1; ReorderBudget = 0; RuntimeBudget = 0; SuspectBudget = 0
  - LiveSpec. LiveSpec == Spec /\ WF_vars(MachineDaemonRestart) /\ WF_vars(ServeView)                  /\ WF_vars(ReconcileStart) /\ WF_vars(RecoverRuntime)
- WorkloadReconcile.rec016.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; CrashBudget = 1; DelayBudget = 0; DuplicateBudget = 0; ExitBudget = 0; ForceBudget = 1; LeaderBudget = 0; LossBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "boot"; Mutant = "none"; PartitionBudget = 0; QuorumBudget = 1; RebootBudget = 1; ReorderBudget = 0; RuntimeBudget = 0; SuspectBudget = 0
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadReconcile.rec017.cfg. SPECIFICATION LiveSpec; Clients = { 1 , 2 }; CrashBudget = 0; DelayBudget = 1; DuplicateBudget = 1; ExitBudget = 0; ForceBudget = 0; LeaderBudget = 0; LossBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "views"; Mutant = "none"; PartitionBudget = 0; QuorumBudget = 0; RebootBudget = 0; ReorderBudget = 1; RuntimeBudget = 0; SuspectBudget = 0
  - LiveSpec. LiveSpec == Spec /\ WF_vars(MachineDaemonRestart) /\ WF_vars(ServeView)                  /\ WF_vars(ReconcileStart) /\ WF_vars(RecoverRuntime)
- WorkloadReconcile.res016.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; CrashBudget = 1; DelayBudget = 1; DuplicateBudget = 0; ExitBudget = 0; ForceBudget = 0; LeaderBudget = 0; LossBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "capacity"; Mutant = "none"; PartitionBudget = 1; QuorumBudget = 0; RebootBudget = 0; ReorderBudget = 0; RuntimeBudget = 1; SuspectBudget = 0
  - Spec. Spec == Init /\ [][Next]_vars

</details>

## WorkloadRecovery

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167810106)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| WorkloadRecovery.cfg | pass | 24 | 3 | 0 | 1.3 |  |
| WorkloadRecovery.ft011.cfg | pass | 24 | 3 | 0 | 1.2 |  |
| WorkloadRecovery.ft018.cfg | pass | 1176 | 12 | 0 | 1.3 |  |
| WorkloadRecovery.ft019.cfg | pass | 180 | 9 | 0 | 1.3 |  |
| WorkloadRecovery.ft020.cfg | pass | 112698 | 19 | 0 | 4.8 |  |
| WorkloadRecovery.ft021.cfg | pass | 156 | 9 | 0 | 1.3 |  |
| WorkloadRecovery.ft022.cfg | pass | 336 | 10 | 0 | 1.3 |  |
| WorkloadRecovery.ft023.cfg | pass | 30 | 3 | 0 | 1.2 |  |
| WorkloadRecovery.rec018.cfg | pass | 1758 | 12 | 0 | 2 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| force_keeps_allocation | FT021_ForcedRemovalFreesOrdinal | FT021_ForcedRemovalFreesOrdinal | WorkloadRecovery.ft021.cfg | True | 7 | liveness property FT021_ForcedRemovalFreesOrdinal violated, counterexample of 7 states (lasso) |
| inherit_timer | FT018_ReallocateOnlyWhenCommittedUnreachable | FT018_ReallocateOnlyWhenCommittedUnreachable | WorkloadRecovery.ft018.cfg | True | 6 | invariant FT018_ReallocateOnlyWhenCommittedUnreachable violated, counterexample of 6 states |
| keep_unlisted_containers | REC018_StaleCopyEventuallyRemoved | REC018_StaleCopyEventuallyRemoved | WorkloadRecovery.rec018.cfg | True | 10 | liveness property REC018_StaleCopyEventuallyRemoved violated, counterexample of 10 states (lasso) |
| no_start_retry | FT010_FailedStartEventuallyRetried | FT010_FailedStartEventuallyRetried | WorkloadRecovery.cfg | True | 3 | liveness property FT010_FailedStartEventuallyRetried violated, counterexample of 3 states (lasso) |
| realloc_keeps_old_row | FT022_SingleOwnerWhilePartitioned | FT022_SingleOwnerWhilePartitioned | WorkloadRecovery.ft022.cfg | True | 6 | invariant FT022_SingleOwnerWhilePartitioned violated, counterexample of 6 states |
| realloc_on_failed | FT011_FailureNeverMovesAllocation | FT011_FailureNeverMovesAllocation | WorkloadRecovery.ft011.cfg | True | 3 | invariant FT011_FailureNeverMovesAllocation violated, counterexample of 3 states |
| realloc_stateful | FT020_NoConcurrentStatefulWriter | FT020_NoConcurrentStatefulWriter | WorkloadRecovery.ft020.cfg | True | 7 | invariant FT020_NoConcurrentStatefulWriter violated, counterexample of 7 states |
| reallocate_only_running | FT019_LostStatelessReallocated | FT019_LostStatelessReallocated | WorkloadRecovery.ft019.cfg | True | 5 | liveness property FT019_LostStatelessReallocated violated, counterexample of 5 states (lasso) |
| wall_clock_unreachable_timer | FT023_ClockStepHarmless | FT023_ClockStepHarmless | WorkloadRecovery.ft023.cfg | True | 3 | invariant FT023_ClockStepHarmless violated, counterexample of 3 states |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- WorkloadRecovery.cfg. SPECIFICATION LiveSpec; BackwardBudget = 0; Clients = { 1 , 2 }; CrashBudget = 0; FailureBudget = 1; FlapBudget = 0; ForwardBudget = 0; LeaderBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "image"; Mutant = "none"; PartitionBudget = 0; QuorumBudget = 0; SuspicionBudget = 0
  - LiveSpec. LiveSpec == Spec /\ WF_vars(NoticeStillUnreachable) /\ WF_vars(TickUnreachableTimer)                  /\ WF_vars(ExpireUnreachableTimer) /\ WF_vars(ApplyUnreachable) /\ WF_vars(ReallocateOne)                  /\ (\A m \in Machines : WF_vars(ReconcileStart(m)) /\ WF_vars(RemoveStale(m)))
- WorkloadRecovery.ft011.cfg. SPECIFICATION Spec; BackwardBudget = 0; Clients = { 1 , 2 }; CrashBudget = 0; FailureBudget = 1; FlapBudget = 0; ForwardBudget = 0; LeaderBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "image"; Mutant = "none"; PartitionBudget = 0; QuorumBudget = 0; SuspicionBudget = 0
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadRecovery.ft018.cfg. SPECIFICATION Spec; BackwardBudget = 0; Clients = { 1 , 2 }; CrashBudget = 1; FailureBudget = 0; FlapBudget = 1; ForwardBudget = 0; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "timer"; Mutant = "none"; PartitionBudget = 0; QuorumBudget = 0; SuspicionBudget = 0
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadRecovery.ft019.cfg. SPECIFICATION LiveSpec; BackwardBudget = 0; Clients = { 1 , 2 }; CrashBudget = 1; FailureBudget = 0; FlapBudget = 0; ForwardBudget = 0; LeaderBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "lost"; Mutant = "none"; PartitionBudget = 0; QuorumBudget = 0; SuspicionBudget = 0
  - LiveSpec. LiveSpec == Spec /\ WF_vars(NoticeStillUnreachable) /\ WF_vars(TickUnreachableTimer)                  /\ WF_vars(ExpireUnreachableTimer) /\ WF_vars(ApplyUnreachable) /\ WF_vars(ReallocateOne)                  /\ (\A m \in Machines : WF_vars(ReconcileStart(m)) /\ WF_vars(RemoveStale(m)))
- WorkloadRecovery.ft020.cfg. SPECIFICATION Spec; BackwardBudget = 0; Clients = { 1 , 2 }; CrashBudget = 1; FailureBudget = 0; FlapBudget = 0; ForwardBudget = 0; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "writer"; Mutant = "none"; PartitionBudget = 1; QuorumBudget = 1; SuspicionBudget = 1
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadRecovery.ft021.cfg. SPECIFICATION LiveSpec; BackwardBudget = 0; Clients = { 1 , 2 }; CrashBudget = 1; FailureBudget = 0; FlapBudget = 0; ForwardBudget = 0; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "force"; Mutant = "none"; PartitionBudget = 0; QuorumBudget = 0; SuspicionBudget = 0
  - LiveSpec. LiveSpec == Spec /\ WF_vars(NoticeStillUnreachable) /\ WF_vars(TickUnreachableTimer)                  /\ WF_vars(ExpireUnreachableTimer) /\ WF_vars(ApplyUnreachable) /\ WF_vars(ReallocateOne)                  /\ (\A m \in Machines : WF_vars(ReconcileStart(m)) /\ WF_vars(RemoveStale(m)))
- WorkloadRecovery.ft022.cfg. SPECIFICATION Spec; BackwardBudget = 0; Clients = { 1 , 2 }; CrashBudget = 0; FailureBudget = 0; FlapBudget = 0; ForwardBudget = 0; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "owner"; Mutant = "none"; PartitionBudget = 1; QuorumBudget = 0; SuspicionBudget = 0
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadRecovery.ft023.cfg. SPECIFICATION Spec; BackwardBudget = 1; Clients = { 1 , 2 }; CrashBudget = 0; FailureBudget = 0; FlapBudget = 0; ForwardBudget = 1; LeaderBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "clock"; Mutant = "none"; PartitionBudget = 0; QuorumBudget = 0; SuspicionBudget = 0
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadRecovery.rec018.cfg. SPECIFICATION LiveSpec; BackwardBudget = 0; Clients = { 1 , 2 }; CrashBudget = 1; FailureBudget = 0; FlapBudget = 0; ForwardBudget = 0; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "stale"; Mutant = "none"; PartitionBudget = 1; QuorumBudget = 0; SuspicionBudget = 0
  - LiveSpec. LiveSpec == Spec /\ WF_vars(NoticeStillUnreachable) /\ WF_vars(TickUnreachableTimer)                  /\ WF_vars(ExpireUnreachableTimer) /\ WF_vars(ApplyUnreachable) /\ WF_vars(ReallocateOne)                  /\ (\A m \in Machines : WF_vars(ReconcileStart(m)) /\ WF_vars(RemoveStale(m)))

</details>

## WorkloadRollout

Runner budget 900 seconds per profile. Mode exhaustive.

[Exact job](https://github.com/nabedra/container-apps/actions/runs/47676608649/job/146167810030)

| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| WorkloadRollout.cfg | pass | 325726 | 25 | 0 | 15.9 |  |
| WorkloadRollout.con014.cfg | pass | 63772 | 19 | 0 | 3.3 |  |
| WorkloadRollout.con015.cfg | pass | 55888 | 20 | 0 | 2.7 |  |
| WorkloadRollout.rec012-stateful.cfg | pass | 293 | 9 | 0 | 1 |  |
| WorkloadRollout.rec012.cfg | pass | 837 | 12 | 0 | 1.6 |  |

| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |
| --- | --- | --- | --- | --- | ---: | --- |
| forget_rollout_on_new_term | REC012_RolloutEventuallyCompletes | REC012_RolloutEventuallyCompletes | WorkloadRollout.rec012.cfg | True | 6 | liveness property REC012_RolloutEventuallyCompletes violated, counterexample of 6 states (lasso) |
| forget_rollout_on_new_term_stateful | REC012_RolloutEventuallyCompletes | REC012_RolloutEventuallyCompletes | WorkloadRollout.rec012-stateful.cfg | True | 6 | liveness property REC012_RolloutEventuallyCompletes violated, counterexample of 6 states (lasso) |
| pull_by_tag | CON013_OnlyCurrentGenerationStarts | CON013_OnlyCurrentGenerationStarts | WorkloadRollout.cfg | True | 4 | invariant CON013_OnlyCurrentGenerationStarts violated, counterexample of 4 states |
| retry_without_reread | CON013_OnlyCurrentGenerationStarts | CON013_OnlyCurrentGenerationStarts | WorkloadRollout.cfg | True | 6 | invariant CON013_OnlyCurrentGenerationStarts violated, counterexample of 6 states |
| surge_all | CON014_AtMostOneSurge | CON014_AtMostOneSurge | WorkloadRollout.con014.cfg | True | 6 | invariant CON014_AtMostOneSurge violated, counterexample of 6 states |
| surge_stateful | CON015_OneCopyPerStatefulOrdinal | CON015_OneCopyPerStatefulOrdinal | WorkloadRollout.con015.cfg | True | 4 | invariant CON015_OneCopyPerStatefulOrdinal violated, counterexample of 4 states |

Properties with a declared mutation exemption: TypeOK.

<details>
<summary>Baseline and witness settings</summary>

- WorkloadRollout.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; DelayBudget = 1; LeaderBudget = 0; Machines = { 1 , 2 , 3 }; Mode = "generation"; Mutant = "none"; RemovalDelayBudget = 0; StartFailureBudget = 1; TagBudget = 1
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadRollout.con014.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; DelayBudget = 1; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "surge"; Mutant = "none"; RemovalDelayBudget = 0; StartFailureBudget = 1; TagBudget = 0
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadRollout.con015.cfg. SPECIFICATION Spec; Clients = { 1 , 2 }; DelayBudget = 1; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "stateful"; Mutant = "none"; RemovalDelayBudget = 1; StartFailureBudget = 1; TagBudget = 0
  - Spec. Spec == Init /\ [][Next]_vars
- WorkloadRollout.rec012-stateful.cfg. SPECIFICATION LiveSpec; Clients = { 1 , 2 }; DelayBudget = 0; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "complete-stateful"; Mutant = "none"; RemovalDelayBudget = 0; StartFailureBudget = 0; TagBudget = 0
  - LiveSpec. LiveSpec == Spec /\ WF_vars(ApplyView) /\ WF_vars(Allocate) /\ WF_vars(StartOne)             /\ WF_vars(StopOld) /\ WF_vars(Remove) /\ WF_vars(Confirm)
- WorkloadRollout.rec012.cfg. SPECIFICATION LiveSpec; Clients = { 1 , 2 }; DelayBudget = 0; LeaderBudget = 1; Machines = { 1 , 2 , 3 }; Mode = "complete"; Mutant = "none"; RemovalDelayBudget = 0; StartFailureBudget = 0; TagBudget = 0
  - LiveSpec. LiveSpec == Spec /\ WF_vars(ApplyView) /\ WF_vars(Allocate) /\ WF_vars(StartOne)             /\ WF_vars(StopOld) /\ WF_vars(Remove) /\ WF_vars(Confirm)

</details>
