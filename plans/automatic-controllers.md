# Let NCA choose the controllers

**Proposal for the [self-hosted operator](../docs/product/USE_CASES.md#self-hosted-operator).**
I add machines without picking roles and NCA chooses which ones keep the cluster running.

```sh
# On an existing controller, issue a one-use invitation.
sudo nca machine invite

# On the new machine, give the address of an existing controller.
sudo nca join --peer 10.0.1.10:7400
```

```text
Paste the invitation from nca machine invite and press Enter. Your input is hidden.
```

Scripts can pass the invitation through a pipe or name a file that contains it.

```sh
sudo nca join --peer 10.0.1.10:7400 --invite-file ./invitation
```

```python
invitation = cluster.machines.invite()
```

Keep `nca setup` for the first machine. Every other machine uses the same join command.
An owner can still set `--role worker` or `--role controller` on the invitation, or pass
`role="worker"` or `role="controller"` in Python. A helper never needs to count controllers.

## How join reads the invitation

- At a terminal, ask once and hide the answer. Enter submits it. Restore the terminal
  even on cancellation, as the [certificate prompt](../daemon/src/cli/cert.rs) does.
- With a pipe or redirected input, read the invitation directly without a prompt.
  With `--invite-file PATH`, read only that file. Never accept the secret as an argument
  or include it in output, errors or logs.
- If input is empty, the file is unreadable or the invitation is malformed, stop before
  installation. Explain what to fix. Never fall back to a prompt in a script.
- Remove the [required flag check](../daemon/src/cli/setup.rs). Keep `--token-stdin`
  working for existing scripts. Hide it from help and reject combining it with
  `--invite-file`. Update the quickstart and generated scripts, preserving compatibility
  with older binaries that still require the flag.

## What the owner sees

A **controller** holds sensitive cluster state. A **voter** is a controller whose
agreement counts toward a change. A **standby** copies state without a vote. A
**quorum** is the majority needed to accept a change.

| What happens | What NCA does |
| --- | --- |
| I set up A, then join B | A keeps the only vote. B can run apps. Giving both a vote would require both to agree. |
| I join C | NCA selects B and C, copies the cluster state to them and moves to three votes once both are ready. I do nothing on B. |
| I add hundreds more machines | A, B and C keep their votes. Other eligible machines can fill a vacancy. App demand can add or remove capacity without moving votes. |
| C fails and stays down | A and B can still accept changes. NCA copies the latest state to an eligible D, then gives it C's vote. A brief outage changes nothing. |
| I deliberately shrink to two machines | NCA keeps one vote after a safe handover. Losing contact with a machine never counts as a request to shrink. |
| I have one controller and 500 worker-only machines | NCA requests two suitable hosts if an authorized installer has room in its budget. Otherwise it reports the shortage and keeps the existing vote. |

```text
# Four examples of the proposed nca status line
Voters   3/3 ready   target 3   accepting changes   3 zones
Voters   2/3 ready   target 3   accepting changes   replacement catching up
Voters   1/1 ready   target 3   accepting changes   need 2 trusted machines
Voters   1/3 ready   target 3   changes paused      lost majority
```

Expose ready, current and target counts in the API. Report the next action, what blocks
it and zone coverage. For each machine show the owner's constraint, actual role and
voting status separately. Record decisions, reasons and machine IDs without credentials.

## How many votes

Start with the smallest group that meets a clear goal. Keep one vote for one or two
machines. From three machines onward aim to tolerate one voter failure with three votes.
Count completed joins, including worker-only machines, less deliberate departures.
Outstanding invitations, failed boots and temporary loss of contact do not change the
target. A shortage of eligible hosts affects readiness. It never lowers the target.

| Voters | Votes required | Voter failures tolerated |
| ---: | ---: | ---: |
| 1 | 1 | 0 |
| 2 | 2 | 0 |
| 3 | 2 | 1 |
| 5 | 3 | 2 |

With five voters the cluster can lose two, but each write needs a third acknowledgement.
[Raft's majority rule](https://etcd.io/docs/v3.6/faq/#why-an-odd-number-of-cluster-members)
sets no worker-to-voter ratio. One leader still orders writes. Keep the vote count
stable as load changes. At scale measure time to commit a deploy, backlog of machine
reports, follower lag, leader CPU, disk latency and network traffic. If reads are the
limit, measure serving eligible reads on caught-up replicas. Consider five voters for a
two-failure goal with suitable placement and measured write costs. The number of
workers stays independent of this choice.

## What exists and what changes

On the 1.2.9 branch, [the CLI](../daemon/src/cli/args.rs) and
[Python](../sdk/python/src/nabedra_container_apps/_machines.py) default invitations to
`worker`. [Registration](../daemon/src/state/machines.rs) fixes the machine's authority.
[VoterTask](../daemon/src/cluster/mod.rs) already targets one or three voters and keeps
up to two standbys, but [trusted_machines](../daemon/src/state/read.rs) only returns
machines already enrolled as controllers. Adding 500 ordinary workers cannot fill a vacancy.

Keep [SWIM](../daemon/src/swim/mod.rs) for reachability hints. Its
[failure detector](https://www.cs.cornell.edu/projects/Quicksilver/public_pdfs/SWIM.pdf)
can give machines different views during a network fault. Put selection in the existing
leader task and commit changes through [NCA's OpenRaft integration](../daemon/src/raft/mod.rs).
Use its [membership changes](https://docs.rs/openraft/latest/openraft/docs/cluster_control/dynamic_membership/index.html)
to copy state before voting and protect both majorities during a transition. No second
election protocol is needed.

### 1. Issue one invitation with a limit on what it can authorize

| Invitation | Rule |
| --- | --- |
| Default from an owner on a new cluster | Single-use `auto`. The host may become a controller later. Say this when issuing it, outside the token stream. |
| Worker only | Always a worker. No signing keys, cluster decryption key, replicated state or vote. |
| Controller required | Requires controller authority and resources. Join as a controller or fail clearly. May be a standby when votes are full. No promise of leadership. |
| Infrastructure key, capacity job, linked site or ordinary webhook | Resolve a default request to worker-only. Refuse an explicit request for more authority. |

The invitation sets the upper bound. An optional `nca join --role worker` can narrow an
automatic invitation. `--role controller` on the joining host requires a controller grant.
Reject conflicting constraints before consuming a use. A label, a cloud claim or a local
flag can never confer authority. Keep labelled and multi-use invitations worker-only by
default. Preserve existing explicit grants and their validation.

When the caller omits the role, updated clients use the default advertised for that
caller. Send `role="auto"` for eligible owners and `worker` otherwise, including with
older servers. A missing role on the existing v3 API keeps its worker-only meaning.
Check the issuer again on the server. Refuse an unauthorized explicit grant.

Preserve confirmation, expiry, revocation and recipient binding across the CLI,
SDK and generated bootstrap script. Return the same decision on a retry. Keep
observed roles in API responses as `worker` or `controller`.

### 2. Choose machines and grant authority safely

Reconsider the target on join, planned departure, drain, sustained failure, recovery
and a change in placement or available capacity. Keep a summary of eligible machines
up to date as these events arrive so each heartbeat need only check the small current
group. Rebuild that summary from committed state on leadership change.

Meet required placement first. Within it keep healthy voters, then prefer a caught-up
standby, then a stable automatic candidate. Prefer independent zones, then spare
resources, with machine ID as a stable tie breaker. Avoid reshuffling for small changes.
Never select a draining, updating, unreachable or incompatible host. Report reduced
zone protection where three independent zones are unavailable.

Check space for state and controller jobs, private connectivity, certificates, required
provider permissions and the effect on existing pods, ingress and disks. Keep the combined
app and controller role where allowed. With dedicated controllers, preserve worker
capacity and move workloads safely first. Skip a blocked candidate and explain why.

An automatic host initially has worker privileges. Store eligibility separately from
[the deployed identity](../daemon/src/state/schema.rs). The leader reserves the chosen
machine and commits a promotion bound to its installation, recipient key and a new
generation number. Block stale scale-down requests from this point. Recheck the
binding and current authorization before delivering any keys. Use a single-use,
authenticated exchange with that host for a controller certificate, the two certificate
signing keys and the vault key now sent only by [controller join](../daemon/src/cluster/mod.rs).
Never put that material in an event, replicated operation, launch plan or log.

[Daemon startup](../daemon/src/lib.rs) already starts an idle Raft node on every machine.
Activate the new identity, TLS listeners, authorization roster, controller jobs and
leader tasks together. Preserve machine identity, network addresses, running pods and
volumes. Resume safely after a crash. Once secrets may have been delivered, keep the
host classified as trusted even if activation fails. Removing its vote leaves it a
trusted non-voter. Returning it to a worker-only pool requires secure retirement and
fresh enrollment. Isolate a lost host and rotate exposed keys before trusting that it
has lost access. Deleting a database flag cannot recall shared signing keys.

### 3. Change one voting group at a time

1. Coordinate departures, drains, replacements and rolling updates. Record the
   old and proposed voter IDs, membership revision, any predecessor and the current step.
   Re-read committed membership after a timeout, restart or leadership change.
2. Admit selected controllers as non-voting learners. Require recent Raft replies and
   replication through a recorded commit point. On growth, prepare **both** new voters
   before proposing the full three-member set. If either lags, keep the original vote.
   Only create standbys for a planned change or use already trusted spare controllers.
3. Use OpenRaft's membership operation for the intended set. Check the current majority
   and the proposed majority, hand leadership to a continuing voter where needed and
   wait for the final committed configuration. During the transition Raft may require
   majorities of both groups. Keep them separate in health and removal checks.
4. For unplanned replacement require sustained absence of Raft replies **and** committed
   loss of reachability while a majority is healthy. Start with five uninterrupted minutes
   as a tuning proposal. Reset on recovery or loss of observation. A planned departure
   skips this delay. Replace a vote without authorizing deletion of the old host.
   On deliberate shrink from three to two machines, choose the remaining voter while
   the old majority is still present. Never remove the last voter.
5. Confirm the new majority can commit before releasing reservations or retiring a host.
   Suppress automatic re-entry of a replaced voter when it returns. If the majority is
   lost, leave apps running from their last view, pause changes and use existing recovery.
   Never start a second cluster or shrink to the machines visible on one side of a split.

### 4. Let helpers provision without choosing roles

- **Ordinary capacity.** Keep `capacity.needed`, `machine.idle` and `machine.lost` scoped
  to the workload pool. The [AWS handler](../aws-handler/nca_aws/machines.py) already
  requests invitations without a role. Keep its credentials limited. Recheck authority
  before a delayed removal so it cannot terminate a candidate or controller.
- **Trusted provisioning.** If existing hosts cannot fill the gap, the leader records
  only the missing placements. An owner-authorized installer or external provisioner
  receives a reservation ID, zone, required launch profile and optional predecessor.
  It applies the profile and uses the same join flow. Bind delivery to the intended
  instance. Reuse the reservation across retries and expire unused ones. Respect the
  installation's approved capacity and cost limits. With no authorized capacity, show
  the shortfall and launch nothing.
- **AWS.** After setup the installer declares the intended layout once, so Resilient
  can request the other two voting zones even before the next machine joins.
  Obtain the decision before choosing permissions, network rules and load
  balancer targets in [the installer](../aws-handler/stacks/lifecycle.py). Remove the
  role choice from the slot name and [node commands](../aws-handler/stacks/node.py).
  Preserve Small's single host and Resilient's three distinct voting zones, separate
  ingress workers, private token delivery, readiness checks and replacement ownership.
  Coordinate replacements with the stack so only one party launches a host.
- **Counting.** Keep [MachineScale](../daemon/src/state/shortage.rs) as worker bounds.
  Count a pending worker reservation once, exchange it for the machine on registration
  and exclude controller reservations. An automatic join taking worker capacity counts
  as a worker until promotion. If moving it would breach the minimum, secure replacement
  capacity first. At a full worker limit use a dedicated authorized host or wait.
  Check floor, ceiling, zone coverage and pending drains together so changing a role
  cannot cause an endless add/remove cycle or silently exceed a limit.

## Delivery order and proof

Keep this proposal separate from the current AWS release work. Before implementation,
settle the records for the existing growth, failure, update and scaling journeys.

1. **Compatibility and visibility.** Add readable defaults for old rows, snapshots and
   API responses. Keep old tokens, workers and controllers at their existing authority.
   Ship readers before writers. Gate new commands and grants until peers can read them.
   Keep old workflows usable throughout a rolling update. Restores discard unfinished
   grants and reservations. Existing automation must never acquire controller rights
   merely because the CLI updated. On upgraded clusters default to worker-only for
   unrecognized hosts until a trusted provisioning policy covers them or the owner
   issues an explicit `--role auto` invitation. No action is needed to keep them running.
2. **Selection and handover.** Build the leader decision and safe membership changes
   first with trusted controllers, then enable automatic host activation and recovery.
   Keep the default off until authority checks, capacity accounting and safe retries work.
3. **Clients and provisioning.** Ship the role-free defaults together across CLI, SDK,
   bootstrap, installer and helpers. Update API docs, quickstart and the
   [growth journey](../docs/product/JOURNEYS.md). Regenerate AWS templates from source.
4. **Verify before enabling.** Use the fixed integration suites and record checks under
   `docs/testing/`. Observe the following outcomes under live traffic and deploys.

| Exercise | Required observation |
| --- | --- |
| Join interactively, from a file, through a pipe and with the old flag | Each method joins once. Only the interactive prompt waits for Enter. No secret is displayed. Malformed input leaves the machine unchanged. |
| Grow 1 → 2 → 3 → many, then deliberately shrink | B changes in place, three voters commit, extra joins and load bursts leave votes stable, one vote remains after shrink. |
| Lose a leader, partition a zone, interrupt replacement, then heal | A surviving majority commits. A minority cannot. Only one replacement finishes. A returning host cannot reclaim its old vote. |
| Stall one of two candidates, briefly drop SWIM probes or retry an explicit role | Growth waits for both candidates. Probe loss leaves votes unchanged. Required controllers stay controllers and worker-only hosts stay workers. |
| Try a worker token, restricted job, altered role, replay or revoked invitation | None can obtain controller material or a vote. A legitimate retry completes once. |
| Hit worker limits, run concurrent launches and drain with an attached disk | Bounds and zone coverage hold. One launch per reservation, no lost ingress, no duplicate disk writer. |
| Upgrade from existing versions and restore a backup | Old clients still work, old workers stay restricted, no stale grant revives, apps and deploys continue during upgrade. |
| Grow worker count under a fixed deploy load | Report commit latency, replication lag, controller resource use and role changes. Explain the bottleneck before changing the voting policy. |
