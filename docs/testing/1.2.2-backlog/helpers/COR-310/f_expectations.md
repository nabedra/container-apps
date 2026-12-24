# COR-310 fixture (f): expectations, fixed before any run

The record: "(f) a worker whose only pod is arm64-only while the others are amd64: not reported." 20 seeds. The
other sentences of the record are not run again; [`expectations.md`](expectations.md) holds for them, and for how
"reported" is read (`Machine.idle_since` and the `machine.idle` event with the same machine and `idle_since`).

## What is real and what the fixture sets

The record asks for a simulated cluster, where an architecture is a value the fixture sets. Here the cluster is a
live one of Docker machines, and one value is set by the fixture:

- **Set by the fixture:** the architecture a worker reports about itself. That worker runs the product built with
  [`arm64-report.patch`](arm64-report.patch), which changes the two places where the daemon reads its own
  architecture (`machine/facts.rs` `host_architecture`, `cluster/mod.rs` `machine_info_with`), so that it reports
  arm64 and its own platform guard accepts an arm64 image. Nothing else differs.
- **Set by the fixture:** the image `live/c47r2:arm` (`../COR-047/images.py`): a manifest and config that say
  `linux/arm64` only, over the amd64 files of busybox, which the host runs as they are.
- **Real:** every controller, so also the leader that decides, runs the unmodified product of the branch; so do the
  amd64 workers. The registry answer, the learned architecture, the placement, the idle decision, `idle_since` and
  the events are the product's. No emulation, no binfmt, no kernel module.

## Cluster

Docker machines on a GitHub runner: controllers m1, m2, m3 (all voters); amd64 workers m5, m6; m4 and m7 are
arm64 workers (fixture build). `idle_after` 5 s, machine state on a tmpfs, a fake metadata service that puts every
machine in zone a, as for the other fixtures. Every worker carries the label `pool=work`; no controller does.

## One seed

W is the arm64 worker that holds the pod (m4 for odd seeds, m7 for even ones), X the other one.
`random.Random("COR-310/f/<seed>")` picks which of m5, m6 is P and which is E.

- **f1.** X is not in the cluster, so every machine but W is amd64. P holds one small pod pinned to it (so P is
  not removable itself and has room), E is empty, W holds only the arm64-only pod (1 core, `pool=work`).
  After the pod is ready on W and 2 s more, a window of at least 30 s (6 x `idle_after`).
- **f2 (counter-case).** X joins and gets its own small arm64 pod pinned to it (so X is not removable and has
  room). Window until W is reported, at least 10 s, at most 30 s.

The counter-case is the record read with "a second arm64 worker that has room". The other counter-case that was
possible (the same pod built for amd64) is not run: W refuses an amd64 image.

## What must hold, in each of the 20 seeds

1. `premise`: in every sample of f1, W is arm64 and all other machines are amd64; the container on W has an arm64
   image; P has at least the pod's CPU and memory free.
2. `ready`: in every sample of f1 the arm64-only pod is `ready` on W.
3. `quiet`: in f1, W has no `idle_since` in any sample and no `machine.idle` names it.
4. `empty`: in the same window E has an `idle_since` in every sample and its `machine.idle`.
5. `long`: the samples of f1 reach at least 30 s.
6. `counter`: in f2 W is reported (both observables) while its pod is still ready on it, and X is not.

Once per run, before any arm64 worker joins: the arm64-only app stays `pending` on the amd64 machines, with a
reason that names arm64 (the controllers know the image is arm64-only).

## Negative control

[`ignore-arch-fit.patch`](ignore-arch-fit.patch): `removable_set` asks whether a pod fits elsewhere without the
image architectures. Placement and everything else are unchanged. The controllers run that build, the workers
what they run above. The same check, the same 20 seeds. Check 3 (`quiet`) must not hold: W is reported in f1.

## Runs

An uncounted shake-out (seed 0, product then control) first. Then the product run in two parts (seeds 1 to 10 and
11 to 20) and the control in two parts (the same), each part on its own runner and cluster. A call answered `503`
that names no leader is sent again for up to 30 s, and counted.

## Diagnosis, fixed after the counted runs and before it ran

Seen in the counted runs: the precheck offered the arm64-only app to amd64 workers, and the journal of m5 shows the
refusal `image platform linux/arm64 is not this machine's linux/amd64`. The image is a single OCI manifest, for which
the machines' Docker names no platform (COR-047), so the cluster learns the platform only from such a refusal. Every
counted seed therefore ran on a cluster that had learned it from the precheck.

[`f_diagnose.py`](f_diagnose.py) runs the same seeds and checks on the unmodified product with no precheck, so that
the arm64-only pod is offered to arm64 workers only (the labels of the other workers are taken off for the deploy, as
in the counted runs):

- the image as the counted runs pushed it (OCI manifest), seeds 1 to 3. The record says W is not reported. From the
  code (`state/read.rs` `platforms_from`: no entry, "it may go anywhere") the expectation is that check 3 does not
  hold.
- the same config and layers as a Docker schema 2 manifest, for which the registry answer names the platform, seeds
  1 to 20. Every check holds.

It is not a counted run and replaces none.

## Second attempt, fixed before it ran: the product reads the platform at the deploy

The product now reads a single OCI image manifest's platform from its registry at the deploy. Changes to
`f_check.py`, each because the run must not teach the cluster the platform and must show where it came from:

- The precheck (the arm64-only app offered while only amd64 workers exist) is **removed**. The first time the
  cluster sees the image is the first seed's own deploy, which only the arm64 worker W may take.
- New check `known`, per seed: the leader's state (a read copy of `state.db`) holds no pin of the app before the
  deploy; right after the deploy the pin names `arm64` and nothing else; and no platform was learned from a machine
  (`image_platform` empty) before the deploy, after it or at the end of the seed.
- New check `unrefused`, per run: the whole daemon journals of m1 to m7 hold no line `image platform`.
- New check `form`, per run: the image is a single OCI manifest for which Docker names no platform, the form that
  failed.

Checks 1 to 6, the seeds, the counter-case, the fixture build and the control patch are unchanged. The control runs
the same changed check. Runs: an uncounted shake-out (seeds 0 and 1, so that the step which takes X out
of the cluster again runs too; `f_run.sh`), then seeds 1 to 20 product in one run and seeds 1 to
20 control in another.
