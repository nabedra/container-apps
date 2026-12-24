# IDM-001, final round on the commit that ships: what is expected, fixed before the first dispatch

Record: `docs/testing/daemon/rubrics/idempotency.csv`, row IDM-001, as it reads today. Product: F, `release/1.2.5` at
`982a4fc9`; a run builds this branch, which differs from F in `docs/` only (each run prints the list). The check is the
committed one, in both halves: [`../EXPECTED.md`](../EXPECTED.md) (machine containers, with machines that came in by
`nca join`) and [`../runner/EXPECTED.md`](../runner/EXPECTED.md) (the runner itself is the machine). Their expectations
E1 to E13, their meaning of "equal", the order of steps, the window of 90 s and the settle times hold unchanged. Both
`check.py` are run as committed, from their own paths. Nothing below is changed after a result is seen.

## What changes, and why

| Committed | Here | Why |
|---|---|---|
| product `3b5e15ad` (runner), `5b6b96b6` (containers) | F, built by the workflow on the runner | the commit that ships |
| containers: on the laptop, release build `~/nca127/rel/nca-125-5b6b96b6`, started by `../run.sh` | on a GitHub runner, the binary the workflow built, started by `run.sh containers` here: makes `/mnt/c`, installs `bc`, no `quiet wait`; copies the machines' journals out and then removes the cluster | nothing of this check runs on the laptop |
| `../runner/run.sh` | `run.sh host` here, the same steps; the commit compared with is F, and the binary's SHA-256 is compared with the shipping build's | the commit that ships |
| containers' control: `../control.patch` | `../runner/control.patch` for both halves | `../control.patch` does not apply to F (`resume` has another signature); the added lines are the same |
| containers' control run started by hand | one dispatch builds the control once and runs it on a fresh machine container, removes that, then runs it on the runner itself | one build for the two |

The machine containers on the runner keep what the fixture gives them. The runner is a virtual machine of a cloud, so
their daemons may ask the metadata address, which the fixture's firewall drops. No sentence of this record is about
that, and the firmware is not hidden.

## Readings

- "Leaves exactly one systemd unit `nca.service`" and "`systemctl list-unit-files 'nca*'` lists one unit", against a
  product that since 1.2.4 writes a second unit, `nca-update-guard.service`, when a machine updates itself: as
  `READINGS.md` has it, right after `nca setup`, as the record's steps say. A machine that has updated itself is not run.
- F's `nca setup` leads the daemon to add a Docker runtime, `nca-runc`, to Docker's configuration. That is neither a
  systemd unit nor `config.json`, and no sentence of the record names it. E1 to E13 are unchanged.

## Negative control

"A build whose setup rewrites `config.json` with defaults fails step 2." On both halves: the second `nca setup` exits 0,
E5 is false (the hash of the config changes and `housekeeping_interval` is back at its default), E1 to E4 and E6 are
true. If E5 holds for the control, the control has failed.

## Dispatches

Three, each once: `run.sh host`, `run.sh containers`, `run.sh control`. No rerun, except for a fault of the harness.

## Times

Nothing in the record is bounded in time. `uptime` is recorded at the start and end of each part.
