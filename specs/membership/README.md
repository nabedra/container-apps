# Membership

`Membership.tla` models the plan's membership protocol (register rows M01 to M10): join with `install_id`
retries and token accounting, address block assignment, voter promotion and replacement, drain and leave, forced
removal, and SWIM output as an unreliable hint. The plan (`plans/1.0.0.md`) wins over this file.

## Status

Branch `dr/membership`. Full check: `python3 scripts/testing/tla_check.py specs/membership Membership`
Last verdict: `nabedra-tla-summary` **pass** (all four baselines, coverage, 11 mutants with controls, 2 witnesses).
Wall times below are from that run (two workers, shared machine).

| Baseline | Constants | Distinct states | Depth | Wall time (tla_check) | Symmetry / limits | Verdict |
|---|---|---|---|---|---|---|
| `Membership.cfg` | m1 inits, m2 and m3 join on one token, `MaxUses = 2`, 3 blocks, no leave and no Allocate, `ForceSet = {m2, m3}`, every fault budget 1 | 954,927 | 30 | 101 s | `Permutations({m2, m3})`, no constraint | pass |
| `Membership.voters.cfg` | 4 enrolled, voters m1 m2 m3, lagging standby m4, `LeaveSet = {m1, m2}`, `ForceSet = {m3}`, one Allocate, every fault budget 1 | 611,652 | 24 | 59 s | none | pass |
| `Membership.token.cfg` | as `Membership.cfg` with `MaxUses = 1` | 167,517 | 24 | 17 s | `Permutations({m2, m3})`, no constraint | pass |
| `Membership.live.cfg` | as `Membership.cfg`, `LiveSpec`, `JoinEventuallyCompletes`; lost reply, duplicate and joiner crash at 1, **voter crash and false suspicion at 0** (frozen check set rule 6, lead decision: M10 names neither; liveness run only) | 139,450 | 25 | 38 s | none | pass |

With every budget at 1 the liveness baseline had 1,909,134 distinct states (8 min 39 s); the lead then applied rule 6.

Coverage: all 27 actions taken (minimum count 14,976).

| Mutant | Expects | Baseline constants | Counterexample |
|---|---|---|---|
| `register_without_dedup` | `G21_OneIdentityPerInstall` | main | 4 states |
| `fresh_install_id` | `G21_OneIdentityPerInstall` | main | 8 states |
| `block_from_proposal` | `BlocksDisjoint` | main | 5 states |
| `no_expiry_check` | `NoJoinWithoutValidToken` | main | 5 states |
| `uses_checked_at_proposal` | `TokenUsesBounded` | token (lists every invariant but `NoJoinWithoutValidToken`, which catches the same step) | 5 states |
| `replace_suspected` | `NoVoterChangeFromHintAlone` | voters | 4 states |
| `promote_lagging` | `G09_QuorumPreserved` | main | 12 states |
| `voter_change_unchecked` | `G09_QuorumPreserved` | voters | 5 states |
| `allocate_ignores_state` | `LeaveOnlyWhenEmpty` | voters | 7 states |
| `reregister_removed` | `RemovedStaysRemoved` | main | 5 states |
| `retry_spends_token` | `JoinEventuallyCompletes` | live | 13-state lasso |

| Witness | Goal | Trace |
|---|---|---|
| `three_voters` | `ThreeVoters` | 17 states |
| `init_machine_leaves` | `ClusterServesWithoutInitMachine` | 11 states |

No design bug was found: no baseline produced a counterexample.

## Register

| Row | Property or goal | Kind | Baseline | Mutant or witness |
|---|---|---|---|---|
| M01 | `ThreeVoters` | W | `Membership.cfg` constants | `witnesses/three_voters.cfg` |
| M02 | `G21_OneIdentityPerInstall`; `BlocksDisjoint` | S | `Membership.cfg` | `register_without_dedup`; `block_from_proposal` |
| M03 | `G21_OneIdentityPerInstall` | S | `Membership.cfg` | `fresh_install_id` |
| M04 | `NoJoinWithoutValidToken`; `TokenUsesBounded` | S | `Membership.cfg`; `Membership.token.cfg` | `no_expiry_check`; `uses_checked_at_proposal` |
| M05 | `NoVoterChangeFromHintAlone` | S (action) | `Membership.voters.cfg` | `replace_suspected` |
| M06 | `G09_QuorumPreserved` | S (action) | all safety baselines | `promote_lagging` (main), `voter_change_unchecked` (voters: two leaves at once) |
| M07 | `LeaveOnlyWhenEmpty` | S | `Membership.voters.cfg` | `allocate_ignores_state` |
| M08 | `RemovedStaysRemoved` (and `BlocksDisjoint`) | S (action) | `Membership.cfg` | `reregister_removed` |
| M09 | `ClusterServesWithoutInitMachine` | W | `Membership.cfg` constants with `LeaveSet = {m1}` | `witnesses/init_machine_leaves.cfg` |
| M10 | `JoinEventuallyCompletes` | L | `Membership.live.cfg` | `retry_spends_token` |

## G09, as formalised

`Quorum(S) == S # {} /\ 2 * Cardinality({v \in S : up[v] /\ caught[v]}) > Cardinality(S)`, over the committed
voter configuration `voters` and the voters that are up and caught up.

`G09_QuorumPreserved == [][(voters' # voters /\ Quorum(voters)) => (Quorum(voters))']_vars`

Every step that changes the committed configuration (promotion, replacement, removal of a leaving voter, forced
removal) and starts from a configuration with a quorum must end in one with a quorum. Crashes never change
`voters`, so they may take the quorum away. Voter changes are proposed by the leader's membership loop into a
channel (`vprop`) and committed by `CommitVoterChange`, which re-checks the proposal against the committed
configuration at commit (what it removes is still a voter, what it adds is still an Active, caught-up learner, a
promotion is still wanted, a removal without replacement still leaves a quorum). Two leaves proposed against the
same configuration therefore cannot both commit past the check; `voter_change_unchecked` (the check only at
proposal) is the mutant for that.

Accepted by the lead: this formalisation, and reading the commit-time check as OpenRaft's `change_membership`.

## Fairness (M10, from the frozen table)

- `RetryJoin(m)`, `FirstPeerCall(m)`: the joiner's retry timer (the join request, then its first peer call).
- `JoinerRestart(m)`: systemd `Restart=always` for a crashed joiner.
- `ApplyRegFor(m)`: the leader handling a delivered request (API handler and commit).
- `ReceiveReplyFor(m)`: delivery of the reply to a retried request.

No fairness on faults, voter restart, operator commands or the membership loop.

## Abstractions and interpretations

- No leader change: the Specs table lists none for this spec. Staleness comes from proposal channels
  (RegisterMachine, Allocate, voter changes); every apply re-checks.
- The joiner's send and the leader's API handler are one step (abstraction pass 1); a duplicated request is
  `ApplyReg(p, TRUE)` (applied, kept for a second apply). Duplicated requests and replies share `MaxDups`.
- One join token. Expiry is the leader's clock `now` passing `expires_at` (0 then 1), stamped into the entry.
- Leave is `SetMachineState(Leaving)` with drain folded in (Cordoned and Draining not modelled separately);
  `reachable` is not modelled: SWIM hints are the only liveness input and nothing in the correct design reads them.
- The voter-change commit reads `up`/`caught` (the leader's replication state) atomically with the commit:
  OpenRaft's `change_membership` runs on the leader; this is an interpretation of "Voters" in the plan.
- `ForceRemove` encodes the operator assumption: the machine is down or its record never became joined.
- A removed record keeps its row with state `Removed` (ids are never reused); its block is free again.
