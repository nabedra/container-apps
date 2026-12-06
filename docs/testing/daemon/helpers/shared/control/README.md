# Control-plane design review

These TLC inputs cover the positive design criteria for the admin API, backup and restore, bootstrap and enrolment, consensus and replicated state, machine management, and membership and failure detection. The table maps each record to its check and negative control or reachability witness. A baseline, negative control, or witness here is a runnable input. The verdict and trace come from the pinned Actions run on the review commit.

| Record | Model | Property or witness goal | Mutant or witness configuration |
| --- | --- | --- | --- |
| CON-001 | Join | `CON001_TokenUsesBounded` | `uses_checked_at_proposal` |
| CON-002 | Membership | `CON002_LeaveOnlyWhenEmpty` | `allocate_ignores_state` |
| CON-003 | Drain | `CON003_ConcurrentDrainsFinish` | `allocate_on_draining_machine` |
| CON-004 | Admin | `CON004_OneWinnerPerVersion` | `cas_checked_in_handler` |
| CON-005 | Admin | `CON005_OneCreatePerName` | `create_upsert_at_apply` |
| COO-002 | Gossip | `COO002_HintsNeverCommit` | `commit_on_dead_hint` |
| COO-003 | Election | `COO003_OneLeaderPerTerm` | `single_vote_quorum` |
| COO-004 | Admin | `COO004_WritesLinearizable` | `success_before_commit` |
| COO-005 | Admin | `COO005_ReadYourWrites` | `relay_answers_before_local_apply` |
| COO-008 | Journal | `COO008_BatchEqualsSequence` | `one_savepoint_for_batch` |
| COO-009 | Journal | `COO009_EntryAtomic` | `storage_error_as_command_rejection` |
| COO-013 | Membership | `COO013_PromoteOnlyCaughtUp` | `promote_lagging` |
| COO-014 | Membership | `COO014_LeavingVoterReplaced` | `never_replace_leaving_voter` |
| COO-015 | Membership | `COO015_NoVoterChangeFromHintAlone` | `replace_suspected` |
| COO-016 | Membership | `COO016_QuorumPreserved` | `voter_change_unchecked` |
| COO-017 | Election | `COO017_GoneOnlyAboutCaller` | `relay_leader_gone` |
| COO-018 | Election | `COO018_RemovedVoterSilent` | `accept_removed_votes` |
| COO-019 | Membership | `ClusterServesWithoutInitMachine` | `init_machine_leaves` |
| COR-011 | Membership | `ThreeVoters` | `three_voters` |
| FT-004 | Journal | `FT004_DeadCoreServesNothing` | `serve_after_core_stop` |
| FT-005 | Journal | `FT005_NoAckWithoutPersist` | `ack_before_write` |
| FT-008 | Admin | `FT008_UnavailableMeansNotCommitted` | `unavailable_on_propose_timeout` |
| IDM-002 | Join | `IDM002_JoinRetrySpendsOnce` | `retry_spends_token` |
| IDM-004 | Admin | `IDM004_ExactReplayUsesStoredResponse` | `prefix_key_only_on_create` |
| IDM-005 | Admin | `IDM005_KeyBindsRequestFingerprint` | `ignore_request_hash` |
| IDM-006 | Admin | `IDM006_RetryCommitsOnceAcrossLeaders` | `key_checked_in_handler`, `keys_in_leader_memory` |
| REC-003 | Join | `REC003_JoinCompletesAfterCrash` | `no_resume_after_crash` |
| REC-004 | Gossip | `REC004_ReachableAgainOnContact` | `reachable_only_on_timer` |
| REC-005 | Journal | `REC005_NoAckedWriteLost` | `ack_before_commit` |
| REC-006 | Journal | `REC006_ApplyAtEntryBoundary` | `commit_per_command` |
| REC-007 | Journal | `REC007_StandbyCatchesUp` | `no_snapshot_to_lagging` |
| REC-008 | Drain | `REC008_RemovedStaysRemoved` | `gone_as_unavailable` |
| REC-009 | Drain | `REC009_DrainEventuallyCompletes` | `drain_state_in_memory` |
| REC-010 | Membership | `REC010_NeverJoinedRemovable` | `force_requires_joined` |
| REC-027 | Restore | `REC027_RestoredClusterRunsWorkloads` | `restore_keeps_old_reachable` |
| REC-028 | Restore | `REC028_RestoreFencesOldCluster` | `restore_admits_old_voters` |
| SEC-002 | Join | `SEC002_NoJoinWithoutValidToken` | `no_expiry_check` |
| SEC-003 | Join | `SEC003_RevokedJoinRejectsRetries` | `retry_skips_revocation` |
| SEC-005 | Join | `SEC005_KeysOnlyToRegistered` | `keys_before_register_commit` |
| SEC-006 | Gossip | `SEC006_GossipForgeryInert` | `accept_untagged` |

## Bounds and design findings

- **Admin** explores two request identities and three independently applied endpoint positions. The profiles distinguish version changes, same-name creation, shared-key same/different fingerprints, and normal committed writes. Proposing, committing, applying at the endpoint and replying are separate transitions. For an accepted update, version comparison belongs to apply at the entry's own position. Idempotency state and the resource mutation share that same commit. A relay timeout after submission has an unknown outcome and can race a later commit. The healthy read invariant models the applied-position barrier. The documented deadline exception, request encodings and full route inventory require separate checks. An indexed command or key lookup is a constant number of state-store operations, plus one quorum replication round and local catch-up on the relay path. Physical database lookup time depends on its index.
- **Join** explores three endpoints and two installation identities. A fault budget of one each covers delayed loss, duplicated commands, joiner crash, election and failed commit, with independently interleaving expiry and revocation. The quorum log is the commit boundary for machine identity and use count. The joiner keeps its installation identity across restart. A committed, still-unjoined installation can retry after expiry or exhaustion, while revocation still blocks that retry. The proof checks a key reply against the committed identity set and abstracts crypto, certificate transport and block allocation. Membership separately models addresses and record status. Join takes one registration commit, one first-peer-call commit and a credential reply. Retry lookup is indexed and does not scan the cluster.
- **Membership** adapts the existing M01–M10 protocol with three-node enrolment or four enrolled machines including a potentially lagging standby. The voter profile admits two concurrent leaves and one delayed allocation proposal. A separate one-leave liveness profile assumes a caught-up standby, an empty leaving voter and quorum. The leader can change while a proposed placement is pending. Commit rechecks eligibility and candidate readiness against durable state and the current replication progress. The late-allocation witness races a delayed placement against drain, removal and leadership change. Election protocol details are abstracted to the committed log in this model. A create or leave changes one record; allocation release costs scale with the affected allocations; each membership change updates the voter group and checks a quorum, with its cost bounded by the voters and learners.
- **Drain** has two independent drain requests and two displaced allocations across three machines. Crash/restart, leader change, force-remove and removed-member reboot each have a separate budget. Stop, container removal report, release, reschedule and `machine.drained` observation are separate stages. Recovery reads the committed drain state. Forced removal alone retains a tombstone: a reboot supplies the old identity and the peer returns `gone`, after which the daemon fences. The working model abstracts timeout values, volumes, hooks, and cleanup of a pre-contact cached container. The stop/release ordering applies once per allocation, followed by placement search and a drain completion commit.
- **Election** has three initial voters, one standby, two clients, three terms, and one pause, delayed message, committed replacement and restart. A vote is spent durably at most once per voter per term. The replacement transition abstracts the election library's cross-configuration safety as a new-term barrier; the model does not verify the library's joint-configuration implementation. On removal, peer traffic must be rejected before the vote or term machinery sees it. A boot poll that reaches a removed peer can retry another node. Election sends one request per voter per round and consumes a majority of durable votes. Peer fencing is an indexed identity check.
- **Gossip** has one leader and two contacted subjects. It explores false suspicion and refutation, partition and healing, leader change, unauthenticated input, older-incarnation input and packet loss. Reachability changes on committed contact or expiry of the current leader's no-contact window. A suspicion can be refuted without touching committed state. Authentication in the model is a Boolean after tag verification. Exact tag construction, UDP encoding, replay at the same incarnation, and timeout magnitudes require transport or timing checks. Authentication and ordinary contact handling cost a bounded number of per-packet checks; reachability changes alone consume a quorum commit.
- **Journal** models two offered entries, three voters and a fourth node in the standby profile. The apply profile includes one interrupted transaction, one write error and one core stop. The replication profile allows disk full, leader failure and election, minority partition and voter wipe. The standby profile explores learner crash and log purge. Log persistence precedes quorum commit. SQLite publishes the entry's effects and `last_applied` together. An individual semantic rejection leaves sibling commands intact, while storage failure aborts the transaction and stops the core. The first entry has accepted and stale commands and a separate following entry. Recovery timing, exact SQL durability, 64-command enforcement, and snapshot byte validation require independent checks. Replication takes one quorum round with durable appends. Apply takes one savepoint per command and one transaction commit per entry. Standby catch-up costs the retained log suffix or a snapshot and the remaining suffix.
- **Restore** distinguishes three old voters, an old member and a fresh restored node. Two client roles offer writes and take backups or initiate restore. The model explores two incremental commits after the initial index, publication of a committed database index during backup, damage, quorum loss, restore and forced removal. A valid backup is a single applied snapshot. A damaged backup has no restore transition. The operator requires a staging and validation rule before publishing restored state so that an invalid input can leave the destination untouched. The plan names the restore workflow and the rubric defines fencing. The concrete fence proposed by this model is a durable new epoch that survives resetting the log index, checked on every consensus message and cached-view exchange. Old identities require explicit enrolment into the new epoch. Resetting the index alone leaves an old voter eligible to send election or append traffic and can cause an old member to load a new view as if it still belonged. Reallocation is available after timeout for stateless workloads. A stateful ordinal starts away from its old home only after re-enrolment or explicit removal and the old home has been fenced. The abstraction treats force removal as an operator confirmation that the old copy is stopped. Backup and restore cost one consistent state snapshot in bytes. Admission checks take one epoch comparison and identity lookup, and recapture of an eligible stateless allocation takes a placement search plus a commit.

The independent failure scenarios are represented by transitions in Journal and Restore for commit/apply/backup interleavings, Join for retries through a different endpoint after loss or restart, and Membership, Drain and Election for replacement, delayed placement and the return of a removed machine. Separate models preserve tractability. Their results describe the composed protocol only at the log-commit, lifecycle and restore-epoch interfaces documented above. A combined end-to-end execution remains part of the corresponding simulation and running-cluster criteria.
