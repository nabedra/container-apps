# VUPD-001 on the commit that ships: fixed before the run

Written and committed before any cluster or build of this run existed. The expectations, definitions,
bounds, timed rules, control and run rule of [`../EXPECTED.md`](../EXPECTED.md) hold as they stand,
with the changes below. Nothing there is loosened.

## Product and binaries

The product is `release/1.2.5` at `982a4fc9` (F). The releases are the update fixture's, built from F
on GitHub runners with the test key and the shipping profile, under `~/nca127/rel/updF/`.

| Binary | Version | SHA-256 |
|---|---|---|
| A, the main run's cluster and the daemon that tries to join | 1.2.5 | `3d4b1a357f370c47d35508926375092d27c846eb4c8f73162c91579a0bb894bc` |
| B, served by the source | 1.2.6 | `97f18e9952107ced48dfd6d47d3c28d7fc2424f215a043a23916d6b558e7a589` |
| A with `control.patch`, the control run's cluster | 1.2.5 | built on the laptop with `FAST=1` (thin LTO), written into the evidence |

`FAST=1` is used for the control because its speed is not measured: it is judged on whether two
controllers restart together.

## Versions

Every version in `../EXPECTED.md` and `analyze.py` is one higher: read 1.2.4 as 1.2.5 (A) and 1.2.5 as
1.2.6 (B). So `old_refused` holds only if the output of `nca join` contains `daemon version 1.2.5`.

## Changes to the scripts

| Script | Change | Why |
|---|---|---|
| all | one directory deeper; the fixture is `helpers/shared/final/` | the copy's place; 1.2.5 has no `nca install` or `nca init` |
| `run.sh` | releases in `rel/updF`; the `REF` test is `982a4fc9`; `sha256sum -c SHA256SUMS` in place of the old build log test; `py wait --version 1.2.6`; the control binary is `rel/f-u1/A-control` | F's releases |
| `run.sh` | waits while 8 or more clusters are up before bring-up | `FINAL.md` |
| `run.sh` | records the laptop's state (containers, compile jobs, CPU of other containers) at bring-up, start and end, and the load every 2 s of the counted part | `FINAL.md` and the task: the load beside every count of failed requests. Judges nothing |
| `analyze.py` | versions and `rel/updF`; also prints the load beside failed requests, the ingress containers and the web pods' CPU cap and throttling before and after | as above. Judges nothing |
| `join_old.sh` | `mx m6 nca install` and the wait for its socket are gone | `nca join` installs the daemon itself |

`control.patch` is unchanged and applies to F (`git apply --check`).

The app of the fixture keeps `reserved_cpu=0.05` and no `max_cpu`, so each pod is capped at 0.05 of a
core. It is not changed; the cap and the throttling are recorded.

## Readings

The reading fixed for this record on 1.2.4 (`docs/testing/1.2.4/README.md`) holds: deploys rotate over 5
apps of one pod, a pod is Ready within 60 s of its deploy, and the deploy client's endpoint is a
follower that restarts under it. `docs/testing/1.2.5/READINGS.md` fixes nothing else for this record.

| The record says | On F | Reading |
|---|---|---|
| "a daemon of version A is refused as a peer" | `nca join` installs the daemon itself, and removes it again when the join is refused | The refusal is what `nca join` of the binary A prints and its exit status, and the cluster's list of machines |
| "every request is answered 200 (zero failures, zero timeouts of 2 s)" | The speed work says `nca update` loses about half a second of requests while the ingress proxy is replaced (`FINAL-NOTES.md` 11) | No reading: checked as worded. A lost request makes the sentence false |
