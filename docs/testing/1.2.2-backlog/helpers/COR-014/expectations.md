# COR-014 expectations (written before any counted run, not edited after one)

Record text, binding (`python3 ~/nca123/bin/show.py COR-014`):

> SPEC: Machine labels are never an input to scheduling: no placement decision (fit, architecture, data, spread, pack)
> reads them. Setting, overwriting or deleting a label on any machine neither stops, moves nor restarts a running pod,
> and a pod placed after the change lands where the same cluster state would have put it with no labels at all. This
> holds for any label key, including keys that 1.0.0 used to steer placement (`zone`, `disk`, `tier`), and with no fault.
>
> PASS: Simulated cluster on the I/O-free scheduler core: 3 to 7 machines, 2,000 seeds of random pod sequences placed
> once with random machine labels and once with every label removed; the two runs give identical placements in every
> seed. Simulated cluster of 3 nodes, 20 seeds, and the live cluster: an app with 4 pods is ready; over 120 s the test
> sets, overwrites and deletes labels (`zone`, `disk`, `tier`) on every machine every 5 s; the pods keep their container
> ids and machines throughout; then scaling the app up by 1 and deploying a second app places each new pod on the
> machine the placement rules choose with labels ignored (the machine with the fewest pods of that app, then the
> fullest), never on the one labelled `preferred=true`. Negative control: a build whose scheduler prefers machines
> carrying a matching label places differently in at least 1 seed. Evidence: commit hash, seeds, commands, local run log.

An earlier reading of the task ("3 machines live; 2,000 seeds in the I/O-free core; a build preferring labelled machines
as the mutant; 120 s churn every 5 s") was checked against this text. The record names no number of machines for the
live part, 20 seeds for the 3-node simulated part, and a churn of 120 s that sets, overwrites and deletes `zone`, `disk`
and `tier` on every machine every 5 s.

## Reading (what the README table covers and what it does not)

1. The README table needs no row for this record's names except two. `App(pod_spec=...)` is the flat `App`; `cpu` and
   `memory` are `reserved_cpu` and `reserved_memory`. The table does not mention machine labels: `cluster.machines.label`
   (`POST /v3/machines/{id}:label`, `nca machine label ID K=V|K-`) is the 1.2 call and is unchanged in meaning. No
   table covers: the sentence "keys that 1.0.0 used to steer placement" (in 1.0.0 an app's placement selector read
   `zone`, `disk`, `tier`; in 1.2 the zone is a measured machine fact, `Machine.zone`, not a label), and the label
   write that deletes a key (`None`).
2. "I/O-free scheduler core" is `scheduler::schedule` (`daemon/src/scheduler/mod.rs`): a `ClusterSnapshot` and a clock
   in, `Vec<Command>` of `Allocate` out. It exists and is public, so the simulation calls it and no live variety
   replaces it. "Placed once with random machine labels and once with every label removed" is two worlds built from the
   same script, one whose `MachineInfo.labels` is random and changes between operations, one whose map is empty.
   "Identical placements" is equal `Vec<Command>` at every pass of every operation (instance, machine, generation,
   digest, in order) and equal allocation tables at the end of the seed.
3. "Simulated cluster of 3 nodes, 20 seeds" is run on the live cluster, as decided for this run (INPROCESS.md): the 3
   controllers m1, m2 and m4 and the worker m3. It has 4 machines where the record says 3 nodes for the simulated part;
   the record names no machine count for the live part.
4. "Seeds" of the live part: 14001 to 14020. A seed fixes (`random.Random(seed)`): the reservation of the pods of its
   app A (CPU 0.02, 0.05 or 0.08; memory 16, 32 or 64 Mi) and of its app B, the number of pods of B (1 or 2), the
   controller through which each of its writes goes, the final value of `zone`, `disk` and `tier` on every machine, and
   which eligible machine gets `preferred=true`. Seeds run in 4 waves of 5, in parallel on separate app ids
   (`c014-sNN-a`, `c014-sNN-b`). Labels belong to machines, not to an app, so the 5 seeds of a wave share one churn of
   120 s (seeded by the wave's first seed); the churn is run 4 times, not 20 times, which cuts repetitions only (the
   record's 120 s, every 5 s, every machine, three keys, all kept in each wave). The placements after the churn (the
   scale-up of A and the deploy of B) are made one seed after the other, so each is judged against the cluster state
   just before it.
5. "Over 120 s the test sets, overwrites and deletes labels on every machine every 5 s": 24 ticks at 0, 5, ..., 115 s
   and a last look at 120 s. At a tick, each machine gets one write (`machines.label`) through a random controller; per
   key (`zone`, `disk`, `tier`) a random choice: absent key, set (70 percent) or nothing; present key, overwrite with
   another value (50 percent), delete (30 percent) or nothing; a write that would have no key changes one key (set if
   absent, else overwrite). So all three kinds occur on every machine over the window (judged).
6. "The pods keep their container ids and machines": the 4 pods of A keep `Pod.id`, `slot`, `machine_id`, `generation`
   and `ready` (API) and the 4 containers keep full container id, name and state `running` (Docker, `docker ps -a` on
   the 4 machines), at the sample before the churn, at every tick (24) and at the end, and after the scale and the
   deploy of B at the end of the wave; Docker's event stream on every machine shows no `create`, `start`, `stop`,
   `kill`, `die`, `destroy`, `restart`, `pause` or `update` of any of the 4 original containers from the start of the
   churn to the end of the wave.
7. "The placement rules choose with labels ignored (the machine with the fewest pods of that app, then the fullest)":
   computed by the check from the API just before the step, from the same state the scheduler reads: the machine's
   `resources.allocatable` and `resources.allocated` (CPU, memory) and `Machine.state`, and the pods of the apps
   (`apps.pods`). Candidates are the active machines where the pod fits (`allocated + request <= allocatable` for CPU
   and memory). The key is (pods of this app on the machine, pods of this app in its failure domain (the zone fact, else
   the machine), then the highest utilisation `(allocated cpu + request) / allocatable cpu + (allocated memory + request)
   / allocatable memory`, then the lowest machine id), as `daemon/src/scheduler/mod.rs`, `Index::best`, orders them. The
   scheduler adds `0.01 * (rows + 1) / addresses` to the utilisation, which the API does not show (one row weighs about
   4e-5 on a /24 block); a machine whose utilisation is within 0.001 of the first's and has the same counts is a tie, and
   a placement on a tied machine is accepted and counted apart. The record names no tie rule.
8. "never on the one labelled `preferred=true`": before the scale-up of A of a seed, the check computes the machine
   for the new pod of A, then (with that pod added) the machine for each pod of B, and puts `preferred=true` on one
   machine that is none of them and has room for a pod (the others carry `preferred=false` or nothing; `zone`, `disk` and
   `tier` hold the seed's random values on all four machines). It is read back through another controller. Then A is
   scaled from 4 to 5 and B is deployed (1 or 2 pods). So `preferred=true` is where a label-preferring scheduler would
   go and the rules would not.

## Judged lines (live)

- L0 four machines active; per seed A has 4 pods ready on machines with 4 running containers.
- L1 per wave: 24 ticks over at least 120 s; every machine written at every tick, all 96 writes accepted; every machine
  had a set, an overwrite and a delete; after each tick the labels read through a random controller equal the labels
  written (6 s to converge).
- L2 per seed: no change of the 4 pods or containers of A at any of the 26 samples (before, 24 ticks, end); no container
  event; the same after the placements.
- L3 per seed: the fifth pod of A is placed on the machine of the rules (or one of its ties) and not on the
  `preferred=true` machine; the 4 old pods keep ids, machines and generation, the 4 old containers are the same
  containers.
- L4 per seed: each pod of B is placed on the machine of the rules (or a tie), and not on the `preferred=true` machine.
- L5 per seed: the labels read back before the placements are the intended ones.

Not judged, printed: the number of placements exactly equal to the rule's first choice against placements on a tie;
`requires` (below); load average beside every line.

## Simulated part (scheduler core, `labels_sim.rs`)

S1 to S4 and X1 are in the docstring of `labels_sim.rs`. In short: 2,000 seeds, seed n has 3 + ((n - 1) mod 5)
machines (400 seeds each of 3 to 7), 14 to 28 random operations (new app of 1 to 3 pods, scale up, scale down, rollout,
drain or cordon of a machine and back, a machine not alive and back, label changes); two worlds with and without labels;
every pass's `Vec<Command>` equal; every seed's final allocation table equal. Judged: seeds identical 2,000 of 2,000.

## Negative control

`prefer-labelled-machine.patch`: in `Index::best` a machine labelled `preferred=true` beats any machine that also fits,
whatever its counts or utilisation. Simulated part: the test must fail with at least 1 seed whose two worlds place
differently (the record). Live part, one seed on a cluster of the mutant build (`--seeds 1 --wave 1`, 120 s churn
kept): L3 or L4 must fail on the line that names `preferred=true`. The control stays on the laptop.

## Extra, not judged: `requires`

The 1.2 declaration field `requires` (an app's or job's required machine labels, `docs/api/v3.md`) is read by the
scheduler (`scheduler/mod.rs`, `Slot::admits`, `label_matches`), so for an app that declares it a machine label is an
input to a placement decision. The SDK's `machines.label` says labels "never affect scheduling". The record's text says
no placement decision reads them and names no `requires`. Both texts are quoted in the note; the judged runs use no
`requires`. The simulated part prints, for 100 seeds with `requires` pods, how many seeds differ between the two worlds;
the live part deploys one app with `requires={"disk": "ssd"}` after the waves (no machine has the label: expected
pending; then `disk=ssd` on m3).

## Where each run goes

The simulated part and the control stay on the laptop (a Rust build in the shared warm tree). The live part judges no
bound in time (the 120 s is the duration of the churn; the waits have limits only to end a hung run), needs the four
machines of `live prepare && live enroll`, the busybox image that `live prepare` loads, and the clone; it is expected to
need about 25 minutes (4 waves of about 6 minutes, cluster start 3 minutes), so its counted run goes to a GitHub runner
through `record.yml` unless one of the points of `RUNNER.md` fails. Total cluster time (live part, control, shake-out)
stays under 60 minutes.

## Change after the first shake-out, before the counted runs

The first shake-out (one seed, 20 s of churn, uncounted) showed that the rule of item 7 above accepted any machine of an
exact tie: the four machines each held one pod of A, so all four tied for the fifth pod and every one of them would have
been accepted, which is weaker than the scheduler's rule (exact ties go to the lowest machine id). The check
(`Sched.place` in `check.py`) was tightened before the counted runs: the utilisation now includes the scheduler's address
term `0.01 * (rows + 1) / addresses` with `addresses` 253 (a /24 block, assumed; the API does not show it); machines with
exactly equal counts and utilisation are decided by the lowest id and add nothing to the accepted set; the accepted set is
the rule's first choice plus the machines with the same counts whose utilisation differs from it by more than 1e-12 and
less than 5e-4. The text of item 7 (0.001, ties counted apart) is replaced by this. The committed `check.py` of the
counted run is the tightened one.
