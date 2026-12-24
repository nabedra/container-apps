# REC-002 on the commit that ships: what differs from ../EXPECTED.md, fixed before the run

Everything in [../EXPECTED.md](../EXPECTED.md) holds (steps, topology, apps, every "equal", the control),
except what this file says. It was committed before the run. One full run and one control.

## Product

`release/1.2.5` at `982a4fc9` (F). Binary under test: the shipping build `nca 1.2.5`, SHA-256
`93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`. Patch build: F plus
`../patch-build.patch`, built with the shipping profile (step 2 has a bound in time). Control: F plus
`../patch-build-with-layout-rename.patch`, built with `FAST=1` (thin link step; no bound of the control
is measured). Both patches apply to F unchanged.

## Changes to the check

1. **Voter group and `sm_applied`.** F writes `sm_applied` and `sm_membership` into `raft.db` only when the
   applied state is made durable: at a snapshot, and at an open that finds `state.db` ahead of the record
   (`daemon/src/raft/sm.rs:68-116`, `:135-156` and `:283` at F). A new cluster has neither record until its
   first restart, so the earlier comparison ("present and equal", "present and not lower") cannot observe
   the sentence. Read instead:
   - the voter group is the last membership entry of the Raft log, required present and equal before and
     after; `sm_membership`, where recorded, must name the same group, and may not disappear;
   - `committed` not lower, as before;
   - `sm_applied`, where recorded before, must be recorded after and not be lower; where recorded after, it
     must not be beyond the end of the log;
   - the applied position itself is `applied.log_idx` of `state.db`, required not lower as before (item 8).
2. **Reported only, not required:** when the cached view differs, the paths that differ and both values.
3. Paths one directory deeper; `run.sh` waits while eight clusters or more are up, not nine.

## Not changed, and known to report failures

Both were seen on 2026-12-22 and the check is kept as committed:

- After step 2 the cached view's part `record` differs on each machine in `record.changed_at`, the log index
  of the record's last change. The record's own version field (`daemon_version`) is left out of the
  comparison, `changed_at` is not. Reading of the orchestrator (`READINGS.md`): "committed state is
  unchanged" means "Apart from the binary's version in the machine's own record". The reported line of
  change 2 shows whether anything else differs.
- "read while stopped, against after" asks `nca machines` of stopped daemons, which gives no ids. The ids
  from before the stop against after the start are compared by the comparison "step 2".

## Readings that hold

- "cached view" and "committed state is unchanged" against the new version in the machine's record: above.
- "VMs", "real systemd": machine containers with systemd as their first process (`READINGS.md`).
- "`cargo install` reinstall": the same bytes written as a new file; `cargo install` itself is not run.
