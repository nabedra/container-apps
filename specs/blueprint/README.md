# Blueprint spec

`Blueprint.tla` models blueprint plan, apply with `expected_revision` (`If-Match`), prune, rollback, an
imperative scale racing an apply, idempotency keys, and secret rotation (plans/1.0.0.md: Contracts
`ApplyBlueprint`, `PutResource`, `Rollback`, `PutSecret`, `If-Match`, `Idempotency-Key`; Protocol rules
"Rollback", "Idempotency keys", "Secrets"). Register rows B01–B08. Faults: duplicate requests, retry after an
unknown outcome, leader change.

Branch `dr/blueprint`. Last `tla_check.py` verdict: `pass` (baseline, coverage, 8 mutants with their
counterexamples, 1 witness), on commit `e9346a5` (spec, cfgs, mutants and witness unchanged since).

## Register rows

| Row | Property or goal | Kind | Baseline | Verdict | Mutant (counterexample length) or witness (trace length) |
|---|---|---|---|---|---|
| B01 | `RevisionAdvanced` (plan changes nothing: `Plan` leaves every committed variable unchanged) | W | `Blueprint.cfg` settings | reached | `witnesses/plan_then_apply` (4 states) |
| B02 | `G20_NoLostUpdate` | S | `Blueprint.cfg` | pass | `prefix_rollback_without_if_match` (7 states) |
| B03 | `AppliedAtomically` | S | `Blueprint.cfg` | pass | `prefix_scale_full_spec` (5 states) |
| B04 | `RetryAppliesOnce` | S | `Blueprint.cfg` | pass | `prefix_key_only_on_create` (5 states) |
| B05 | `IdenticalApplyAddsNoRevision` | S | `Blueprint.cfg` | pass | `always_new_revision` (3 states) |
| B06 | `NoPruneWithoutFlag` | S | `Blueprint.cfg` | pass | `prune_ignores_flag` (3 states) |
| B06 | `NoVolumeDeleteWithoutFlag` | S | `Blueprint.cfg` | pass | `prune_deletes_volumes` (3 states) |
| B07 | `HistoryAppendOnly` (action property) | S | `Blueprint.cfg` | pass | `rollback_truncates` (3 states) |
| B08 | `OneSecretVersionPerGeneration` | S | `Blueprint.cfg` | pass | `rotate_keeps_generation` (3 states) |
| — | `TypeOK` | S | `Blueprint.cfg` | pass | no-mutant |

## Baseline

`Blueprint.cfg`: resources `r1`, `r2` (pods; `r1` references the secret) and `r3` (a volume, `retain` true);
clients `c1` (plan, apply or rollback) and `c2` (plan, apply, scale or secret rotation), one request each,
concurrent; history starts with two revisions; blueprints `{BP1 (the current content), BPA (changes r1's image,
omits r2 and the volume), BPB (sets the volume's retain to false)}`, each with or without prune and with or
without `If-Match` on the planned revision. Budgets: `MaxLeaderChanges = 1`, `MaxTimeouts = 1` (unknown
outcome), `MaxDuplicates = 1`. No symmetry (the clients have different workloads), no constraint.
3,157,110 distinct states, depth 13, 273 s locally with two workers. Coverage: 16 actions, minimum 12,802.

## Fairness

None. The spec has no liveness row, so there is no `.live.cfg`.

## Design bugs

All three change a public contract and need the user's approval.

### 1. Rollback has no expected revision (`G20_NoLostUpdate`)

`Rollback { revision }`, `nca blueprint rollback REV` and `.rollback(revision)` carry no expected revision, so a
rollback cannot be conditional and silently overwrites a concurrent conditional apply. Trace (mutant
`prefix_rollback_without_if_match`, 7 states):

1. `c1` plans: sees revision 2.
2. `c1` sends `Rollback { revision: 1 }` with `If-Match: 2` (ignored); the proposal is in flight.
3. `c2` plans: sees revision 2.
4. `c2` sends `ApplyBlueprint { BPA, expected_revision: 2 }`.
5. `c2`'s apply commits: revision 3; `c2` is answered success.
6. `c1`'s rollback commits: revision 4 with revision 1's content; `c1` is answered success.

Both writes were based on revision 2 and both succeeded: `c2`'s update is lost, and the register row B02 asks
that exactly one succeed. Proposed plan text, Contracts: "`Rollback { revision: u64, expected_revision:
Option<u64> }`; `POST /v1/blueprint/rollback` honours `If-Match` like `PUT /v1/blueprint`; the CLI gains
`nca blueprint rollback REV [--expected-revision N]` and the SDK `.rollback(revision, expected_revision=None)`."
And Protocol rules, Rollback: "Rollback checks `expected_revision` like an apply."

### 2. A scale commits a whole spec read before the commit (`AppliedAtomically`)

`POST …/pods/{pod}:scale` can only be committed as `PutResource { spec }`, a whole spec the handler reads from
the leader's state before the entry commits. A blueprint apply that commits in between is partly undone.
Trace (mutant `prefix_scale_full_spec`, 5 states):

1. `c1` sends `ApplyBlueprint { BPA }` (r1's image 2 → 1).
2. `c2` sends `scale r1 to 2`; the handler reads r1 = image 2, replicas 1 and proposes `PutResource { image 2,
   replicas 2 }`.
3. `c1`'s apply commits: r1 = image 1, replicas 1.
4. The scale commits: r1 = image 2, replicas 2. The image of the apply is reverted: a mix of two writes.

Proposed plan text, Contracts `Command`: "`ScalePod { app: String, pod: String, replicas: u32 }`, applied by
merging the replica count into the committed spec inside `apply`; `PutResource` from an imperative change that
edits part of a spec carries the generation it read and is rejected with `conflict` if it changed." The spec
models the merge.

### 3. `Idempotency-Key` is honoured only on POSTs that create (`RetryAppliesOnce`)

Contracts say "`Idempotency-Key` is honoured on every `POST` that creates". `PUT /v1/blueprint` and
`POST …:scale` are not creating POSTs, so a duplicated or retried apply takes effect twice. Trace (mutant
`prefix_key_only_on_create`, 5 states):

1. `c1` sends `ApplyBlueprint { BPA }` with a key.
2. The request is delivered twice (duplicate request fault): two proposals.
3. The first commits; `c1` is answered success.
4. The second commits again (`commits[c1,1] = 2`). With a retry after an unknown outcome and a write from `c2`
   between the two, the second copy overwrites `c2`'s write.

Proposed plan text, Contracts: "`Idempotency-Key` is honoured on every write: `PUT`, `POST` and `DELETE`; the
idempotency table is checked inside `apply`, so a duplicated proposal of a recorded key returns the stored
response." Touches the HTTP API contract.

## Abstractions and interpretations

- Raft is one linearizable log: `props` is the set of uncommitted proposals; each `Commit*`/`Apply*Cmd` action
  is `apply` of one entry, re-checking the key table, `expected_revision` and that the pod exists. A leader
  change keeps any subset of the uncommitted proposals; clients connected to the old leader get an unknown
  outcome. The deposed leader keeps serving plans from its stale revision and accepts writes into a log that
  never commits until `NoticeDeposed`, which fails them as unknown. Retries go to the current leader.
- Unknown outcome is `ClientTimeout` (budgeted): the client gets no answer while its proposal may still commit.
- A spec is `(image, replicas)` for a pod and `retain` for a volume. Generations bump on every spec change and
  on every secret rotation for referencing pods; a generation pins the secret version current in `apply`.
- Interpretation: the volume's "own explicit flag" is its `retain` field (`Volume(retain=True)`): prune deletes
  an omitted volume only when its committed spec has `retain = false`.
- Interpretation: rollback re-applies the old revision's content without prune.
- Interpretation: an apply whose content equals the latest revision's adds no revision but still reconciles the
  resources (it resets a scale).
- `AppliedAtomically` is a refinement check: `intent` replays whole commands serially (apply and rollback set
  whole pod specs, scale sets only the replicas) and the committed pod specs must equal it.
- Not modelled: `DeleteResource` (prune covers deletion), dropping keys after 24 hours (retries are inside
  that window), observed state and rollout progress (a generation is the unit B08 is about).
