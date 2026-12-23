# VFAST-003: what is expected, fixed before the first run

Record: [speed.csv](../../rubrics/speed.csv), "A thousand apps do not slow the cluster down". Written and
committed before any run of this check. Nothing below was chosen from a result.

## Builds

| Part | Product | Built |
|---|---|---|
| Under test | `release/1.2.5` at `982a4fc91a42772c5fa132d4d274b8cabb553455` (F). This branch adds only `docs/` to it (the run prints the difference) | by `record.yml`, `cargo build --release --locked` |
| Control | `release/1.2.4` at `573ac3c523a27337ced78e3afb02e4b2fccc8b1b` | on the runner, `cargo build --release --locked` in a worktree of that commit |

Each build is measured with the Python SDK of its own commit. The measuring code is the same.

## Fixture

- A GitHub-hosted `ubuntu-latest` runner, one job for the build under test and one for the control, both
  through `.github/workflows/record.yml`.
- One machine container `nca-f3-m1` (`nca-live-machine:1` of `scripts/live/Dockerfile.machine`: Debian,
  systemd as PID 1, its own Docker Engine), `--cpus 4 --memory 4g`, on a network of its own
  (`172.31.233.0/24`), with a registry beside it on that network.
- Cluster of that one machine: 1.2.5 `nca setup --name nca-f3 --advertise <address>:7400`; 1.2.4
  `nca install`, then `nca init` with the same two options. Default configuration otherwise.
- Image: the nginx manifest VSTART-001 uses
  (`sha256:0616b208d25086f7a903e993626c56193787307fec4423bf7d3ce77194d2b1c5`), in that registry and pulled
  on the machine before the cluster is set up, as are the two ingress images.
- Client: one Python process on the runner (`measure.py`), SDK `Cluster` against the machine's port 7400.
- The runner's firmware names Azure, so the daemon asks the metadata address once at its start. It is left
  as it is: the daemon reads it at a start only, so it takes no part in what is timed or counted.

## Order

1. The cluster is healthy: the machine is `active` and its two ingress containers run. Wait 30 s.
2. Measure on the empty cluster: (1), (2), (3).
3. Deploy 1,000 apps, one call each, `App("z-NNNN", image=<reference>, port=80, scale=0)`, the SDK's
   defaults otherwise (no route, no health check). Check that 1,000 apps are listed and no app container
   exists. Wait 30 s.
4. Measure again: (1), (2), (3). Then check again: 1,000 apps listed, no app container.

## The three parts

- **(1) Pod start.** 5 warm-ups, then 30 counted repetitions (VSTART-001's rule for warm-ups). Each: a new
  app `App("vf-<e|l>-NNN", image=<reference>, port=80, scale=1)`; the clock (`time.monotonic`) is read
  immediately before `cluster.deploy`; the sample ends when the event watch, opened before the first deploy,
  hands the app's `pod.ready` to the reading thread; at most 30.000 s (also when there is none). Then the app
  is removed and the run waits until the machine lists no container with the label `nca.alloc`. p50 is the
  nearest rank, the 15th of the 30 in ascending order.
- **(2) CPU time.** The client and its watch are closed. 10 s after the last container of (1) is gone, the
  daemon's counters are read, then nothing is asked of the daemon for 60 s, then they are read again. The
  judged value is the difference of `usage_usec` of the cgroup of `nca.service`, which is the daemon and
  every program it runs. The daemon process's own `utime+stime` (and that of its waited-for children) is
  reported beside it.
- **(3) Resident memory.** `VmRSS` of the unit's main process, read at the end of those 60 seconds. `RssAnon`
  and `RssFile` are reported beside it, and a reading of `VmRSS` once a second over the whole run.

Before each part, in both states, the 1-minute load average is below 8 (checked every 30 s, up to
30 minutes; then the part runs and the note says so).

## Expectations

| Sentence of the record | Observed true when |
|---|---|
| One Docker machine, 4 CPUs and 4 GiB, release build | the machine container has 4 CPUs and 4 GiB (`docker inspect` and its cgroup), it is the cluster's only machine, and the binary is a `--release` build of the commit named above |
| Load below 8 at the start of each part | the reading taken before each of the six parts is below 8 |
| 1,000 deployed apps at zero pods | 1,000 apps listed and no app container, before and after the second measurement |
| (1) the p50 is at most 1.25 times the empty cluster's | p50 loaded ≤ 1.25 × p50 empty |
| (2) CPU time over 60 idle seconds: at most 1.5 times | cgroup CPU time loaded ≤ 1.5 × cgroup CPU time empty |
| (3) resident memory at most 40 MB more | (VmRSS loaded − VmRSS empty) × 1024 ≤ 40,000,000 bytes |
| Report all six values | printed and in `metrics.json` |
| Control: 1.2.4 fails (2) | on the control, cgroup CPU time loaded > 1.5 × cgroup CPU time empty |

One run of the check and one of the control. A dispatch is repeated only for a fault of this harness, and
the note says so.

## Readings

| Texts | Reading checked |
|---|---|
| Record: "One Docker machine". This check runs on a GitHub runner | One machine container with systemd and its own Docker, limited to 4 CPUs and 4 GiB; the client runs outside it on the same runner, as it did on the laptop in the other live checks |
| Record: "the idle daemon", "CPU time of the daemon" | The `nca.service` cgroup; the main process's own ticks are reported too, and the note says if the two would decide (2) differently |
| Record: "40 MB" | 40,000,000 bytes, the stricter of MB and MiB |
| Record: (1), (2), (3) and "wait 30 s, measure again". The implementers' note: read memory only after the 60 idle seconds | The record's order: (3) is read at the end of the idle window of (2). The once-a-second readings show what memory was before |
| Record: no health check declared, no route named | The apps declare neither |

## After the first control run (written before the second; nothing above is changed)

The first control, [run 51276127234](https://github.com/nabedra/container-apps/actions/runs/51276127234), failed
(2) as expected (4.5246 s against 0.8331 s), but its daemon was not healthy: 193 lines `overlay update failed:
unavailable: wg could not configure the local WireGuard identity and port`. 1.2.4 at `573ac3c5` hands `wg`
the path of its key file (`daemon/src/net/overlay.rs:172`), the runner's AppArmor profile `wg` refuses that,
and the daemon then applied its whole view again and again. That is a fault of this check: `host.sh` removes
the profile for such a product, but looks only at the source of the checkout, which is F. A control whose CPU
time comes from a failing loop does not show what the record says, so the control is run once more, with the
profile removed before the machine starts. Nothing else changes: same build commit, same steps, same counts,
same bounds. The first run is kept and reported. The run of the build under test is not repeated: F hands
`wg` the key on its standard input and logged no such line.

The control is as expected when, with no line about the network between machines in its journal, its cgroup
CPU time loaded is more than 1.5 times its cgroup CPU time empty.
