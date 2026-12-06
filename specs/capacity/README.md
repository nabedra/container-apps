# Capacity

`Capacity.tla` models machine autoscaling requests (plan "Specs" row `capacity/Capacity.tla`, register rows
K01-K05, guarantee G18): the leader evaluating shortages, committing capacity requests, the `on_expand`
webhook to an external provisioner, acknowledge, fail and expiry, in-flight coverage in committed state, and
scale-down ordering (cordon and drain, then terminate). Faults: duplicate webhook delivery, provisioner
failure (answers fail, or never answers and the request expires), leader change with a deposed leader that
keeps evaluating.

## Status

`python3 scripts/testing/tla_check.py specs/capacity Capacity`: verdict **pass** (20 runs, 0 failed, 20 actions
covered, minimum action coverage 1,904, no witnesses: the K rows have no W row). No design bug was found.

| Run | Distinct states | Depth | Wall time | Verdict |
| --- | --- | --- | --- | --- |
| `Capacity.cfg` (safety, symmetry) | 119,988 | 21 | 12 s | pass |
| `Capacity.live.cfg` (liveness, no symmetry) | 616,000 | 19 | 90 s | pass |

The liveness baseline is above the brief's rough 200,000 target but finishes in 90 s with two workers.

| Mutant | Expects | Counterexample |
| --- | --- | --- |
| `apply_skips_coverage` | `G18_NoDuplicateRequest` | 4 states |
| `no_count_check` | `RequestOnlyForUncoveredDemand` | 5 states |
| `ack_resurrects` | `AckIdempotent` | 5 states |
| `join_reuses_token` | `AckIdempotent` | 6 states |
| `failed_request_still_covers` | `ShortageEventuallyReissued` | 9 states (lasso) |
| `shrink_below_min` | `NoTerminateBeforeDrain` | 6 states |
| `shrink_voter` | `NoTerminateBeforeDrain` | 8 states |
| `terminate_before_drain` | `NoTerminateBeforeDrain` | 10 states |

## Register rows

| Row | Property | Kind | Baseline | Mutants |
| --- | --- | --- | --- | --- |
| K01 | `G18_NoDuplicateRequest` | S, invariant | `Capacity.cfg` | `apply_skips_coverage` |
| K02 | `RequestOnlyForUncoveredDemand` | S, action property | `Capacity.cfg` | `no_count_check` |
| K03 | `AckIdempotent` | S, action property | `Capacity.cfg` | `ack_resurrects`, `join_reuses_token` |
| K04 | `ShortageEventuallyReissued` | L | `Capacity.live.cfg` | `failed_request_still_covers` (frozen table) |
| K05 | `NoTerminateBeforeDrain` | S, action property | `Capacity.cfg` | `terminate_before_drain`, `shrink_voter`, `shrink_below_min` |
| - | `TypeOK` | invariant | both | exempt |

## Baselines

| Baseline | Constants | Symmetry, limits |
| --- | --- | --- |
| `Capacity.cfg` | Machines m1 (voter, Active), m2, m3 (absent, provisioned on demand); Instances d1, d2, d3 (all desired at start, so two concurrent shortages); MinMachines 2; MaxRequests 2; MaxLeaderChanges 1; MaxDupDeliveries 1; MaxProvisionerFailures 1 | `Permutations(Instances) \cup Permutations({m2, m3})`; no constraint |
| `Capacity.live.cfg` | The same, but MinMachines 3, so no scale-down happens (workload constant; K05 is checked in `Capacity.cfg`) | none |

## Fairness (`LiveSpec`)

Exactly the frozen table's mechanisms for K04: `CapacityPass` (the leader's capacity pass, scaling loop),
`ExpireRequest(r)` (the request expiry timer), `Elect` (the election timer). Nothing else is fair.

## Design choices where the plan is silent (proposed plan sentences)

1. **Shortage.** "A shortage is a desired, unallocated instance that no eligible machine has room for. A capacity
   request asks for one machine and names the shortage it covers."
2. **Coverage.** "A request covers capacity while it is `requested` or `acknowledged`; `fulfilled`, `failed` and
   `expired` do not. `apply(RequestCapacity)` re-checks against committed state that the instance is still a
   shortage, that no request in flight names it, and that the shortages outnumber the requests in flight;
   otherwise it is a no-op. A repeated evaluation or a deposed leader's evaluation is therefore rejected by
   `apply`."
3. **Request states.** "A request moves `requested` -> `acknowledged` -> one of `fulfilled`, `failed`, `expired`,
   and a terminal state never changes. `acknowledge` changes only a `requested` request and `fail` only one in
   flight; any other call returns the current state unchanged."
4. **Expiry.** "The leader stamps the request's deadline into it; the expiry timer commits `expired` for a
   request still in flight after it, and `apply` re-checks that it is still in flight."
5. **Fulfilment** (touches a public contract: the `on_expand` payload and the join path). "Each capacity request
   carries a single-use join token minted with it, sent in the `on_expand` payload. The join that charges that
   token marks the request `fulfilled` (`capacity.available`); a second machine with the same token is rejected,
   so a duplicate delivery yields at most one machine. A machine for a lapsed request still joins as capacity;
   the request stays lapsed."
6. **Scale-down.** "The leader picks an idle, Active machine that is not a voter while nothing is pending, and
   commits `SetMachineState(Draining)`; `apply` re-checks Active, not a voter, and that the Active count stays at
   or above `min_machines`. The terminate request (`on_shrink`) is committed only for a Draining machine with no
   allocation row left, which `apply` re-checks. The provisioner terminates the VM and the machine is removed.
   A voter is never a scale-down candidate."
7. **min_machines / max_machines.** "`min_machines` is a floor for scale-down; expansion is driven by shortages
   only." `max_machines` is not modelled.

## Abstractions and what they leave out

- Time is not modelled: the expiry timer may fire whenever a request is in flight (an over-approximation of
  every deadline). `idle_timeout` and cooldowns are not modelled.
- The current leader's passes (scheduler, capacity, expiry, shrink, drain, terminate) read committed state and
  commit atomically. The deposed leader's stale view is over-approximated: it may propose any request, shrink or
  terminate, applied at any later time while `deposed` holds (a delayed proposal with arbitrary content is the
  same as one applied later). In the correct design `DeposedRequest` never yields a new distinct state, because
  `apply`'s re-check makes it identical to the current leader's pass; under `apply_skips_coverage` it does.
- `Release` (stop intent, then confirmation) is one step; the scheduler is one re-checked `Allocate`
  (Allocation.tla models both in full). One instance per machine.
- Webhook delivery (cursor, retries) is Webhook.tla's: a request is in the provisioner's inbox from its commit;
  the delay is the provisioner's. A duplicate delivery puts it back after the provisioner answered.
- The voter set is fixed: m1 is the pool's voter; voter promotion is Membership.tla's.
- `MaxRequests = 2` bounds request ids (two concurrent requests, or one failure and its reissue). K04's
  trigger names the next id `n` and its goal is "id `n` was issued, or the shortage is gone", so once the ids are
  spent there is no obligation; the mutant shows the property is not vacuous.
- `Healthy` is `TRUE`: the leader change heals through the fair election timer, and provisioner failures and
  duplicate deliveries never disable the capacity pass.
- Operator cordon and drain, `nca machine leave` and machine failure are not modelled here.

## Abstraction passes

1. The deposed leader's proposal channel (a set of up to nine proposals) was replaced by atomic stale applies:
   over 1.47 million distinct states at depth 18 and growing before, see "Baselines" after.
2. Webhook delivery folded into the request commit, and `MaxRequests` 3 -> 2: the safety baseline then has
   119,988 distinct states (symmetry), depth 21, 12 s.
