# EDGE-002 on the commit that ships: what is expected, fixed before the first run

Record: `docs/testing/daemon/rubrics/edge_cases.csv`, EDGE-002. The committed check is that of
`docs/testing/1.2.2-backlog/helpers/EDGE-002/` (evidence `docs/testing/1.2.2-backlog/evidence/EDGE-002.md`).
Product under test: `release/1.2.5` at `982a4fc9` (F), the release build made on a GitHub-hosted runner by
the `record` workflow. Nothing here is changed after a run.

## What runs

Once each: `check.py` and `outage.py` on a cluster whose second machine is a controller (`run.sh product`),
`check.py` on a fresh cluster whose second machine is a worker (`run.sh worker`, scheduling only, the deploy
sent as soon as both machines are `active`; the wait for `last_seen` of the earlier diagnostic rerun,
`EDGE002_WAIT_SEEN`, is not set), and `check.py` on a fresh cluster with the control build
(`run.sh control`). `check.py`, `lib.py` and `outage.py` run unchanged, from their directory.

## Changes to the committed check

1. `up.sh`: the cluster comes from the 1.2.5 fixture (`docs/testing/1.2.5/daemon/helpers/shared/`) in place of
   the 1.2.0 one: two machine containers with 2 CPUs and 3 GB each, as before, `nca setup --name --advertise`
   on m1 in place of `nca install` and `nca init`, and `nca machine invite --role` plus `nca join` on m2 in
   place of `nca install` and `nca join`. The fixture also starts a firewall and a test website, which this
   check does not use; the two machines are on one subnet and reach each other directly. After both are
   `active`, `up.sh` also prints `nca machines`.
2. `run.sh`: paths of the runner, the SDK of this checkout, the runner's `python3`, the binary given by the
   caller; it keeps each machine's daemon journal before the cluster is removed. `check.py` hashes
   `~/nca123/live-<prefix>/nca`, so `run.sh` puts a link to the binary there.
3. `runner.sh` (new): what a runner lacks (`/mnt/c`, `bc`), the facts of the runner, and the control build.
4. `voters-only.patch` no longer applies (`scheduler/liveness.rs` changed). Remade with the same change: a
   machine that is not a Raft voter is also `not_alive`. It is built as a debug build, as before.

Nothing changes for the pod network or for a ready pod's traffic: the check reads no pod address and sends no
request to a pod.

## Readings

1. **"the second machine is a full workload and admin machine".** In 1.2.5 a machine joins as a controller or
   a worker, and a worker serves no admin API. With two machines one controller is the voter and the other a
   Raft learner. The record is checked with m2 a controller; a worker is checked for scheduling only. As in
   the earlier check.
2. **"trigger a cron run".** A run of the job `manual` (`POST /v3/jobs/manual/runs`), as before.
3. **"2 VMs".** Two machine containers with systemd as their first process, both on one runner, as in every
   earlier check of this record (containers on the laptop). "The local run log" is the run's log and artifact.
4. **Negative control.** The record: "a build that schedules only on voters leaves the second pod of the first
   app pending and fails". The product has no rule that keeps two pods of an app on different machines, so a
   build that does not place on m2 puts both pods on m1 while they fit; neither is pending. The control is
   caught when the check "a2 (scale 2): 1 pod(s) on each of the two machines" is false. Whether a pod was
   pending is reported.
5. **The two checks "O1 ... (env V=n, version up by one)".** They were false in the earlier product run because
   the check expects the app's `version` to rise by one, while it is the cluster revision of the deploy that
   last changed the app. They are run unchanged and are expected to be false for that reason. The sentence "a
   read through VM 2 right after shows it" is read from the status and the value of `V` that the same line
   prints.

## Expected

- Product run: every check of `check.py` holds except the two of reading 5. `info` checks are not sentences of
  the record.
- Worker run: P0 and the four P1 checks hold, with `a2` one pod on each machine and `a4` two on each.
- Control run: the placement check of `a2` is false, with both pods on m1.
- `outage.py` is outside the criteria and is not judged.
