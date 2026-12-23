# EDGE-003 on 1.2.5: `nca setup` with options and `nca join` on a machine that holds cluster state

First check of this record on 1.2.5 (2026-12-22). No attempt used by this file; no rerun was made.

## What ran

| | |
|---|---|
| Product | `release/1.2.5` at `5b6b96b6`, release build, `nca 1.2.5 (admin API v3)`, SHA-256 `8b2b553cb7e915d3b6d5df4a591dd8459569a604e4fec89964f09f9a46e31edd` |
| Control | the same commit with `helpers/EDGE-003/control.patch`, SHA-256 `06d1c76f6c9bd3b53569e0accbcdac0a0e9ce48b2e015804015ce9f3553cdb5c` |
| Scripts | `helpers/EDGE-003/` (`EXPECTED.md`, `run.sh`, `check.py`), committed at `a29b1cc7` before the first run; fixture `helpers/shared/` unchanged |
| Results | `assets/EDGE-003/product/` and `control/`: `run.log`, `commands.jsonl` (every command, exit status, output), `results.json`, the snapshots |

Six machine containers (systemd, own Docker): cluster A of 3 controllers (m1 `nca setup`, m2 and m3
`nca join`) and 1 worker (m4), cluster B of 1 machine (m5 `nca setup`), and m6 restored from a backup of
B with `nca setup --restore`. 6 app containers of the check ran (A 4, B 1, restored 1), plus proxy and
resolver containers. Phases: daemon running (all machines); daemon stopped (m1, m4, m6); daemon
`kill -9`ed and stopped, `local.db-wal` present (m4); uninstalled without `--purge` (m2, m5).

Load (`uptime`): product run 12:39:11 load 12.28, 7.96, 6.38 to 12:41:51 load 12.16, 10.45, 7.64; control
13:02:43 load 6.85, 8.12, 8.21 to 13:09:34 load 7.99, 9.92, 9.36. The record has no bound in time.

## Tester's reading, sentence by sentence

**"`nca setup` with any option that describes a new cluster ... on a machine that already holds cluster
state (created by `nca setup`, enrolled by `nca join`, or restored), and `nca join` on a machine already
enrolled in this or another cluster, are refused: the command exits non-zero with a message naming the
cluster the machine belongs to, and nothing changes."**

- Refused: observed true. 60 of 60 commands (38 `nca setup`, 22 `nca join`) exited non-zero: 58 with 1, 2
  with 2. The slowest took 0.32 s.
- Names the cluster: observed true for 58 of 58 command lines that the argument parser accepts: each
  message holds `cluster "NAME" (id ID)` of the machine's own cluster, also on the worker, on the restored
  machine, with the daemon stopped or killed and after `nca uninstall`.
- Observed false for two command lines that the parser rejects before the product looks at the machine:
  `nca setup --restore-authority FILE` and `nca setup --restore-authority-sha256 HEX` without `--restore`
  (`daemon/src/cli/args.rs:190` and `:193`, `requires = "restore"`). Both exit 2, change nothing and print
  `error: the following required arguments were not provided: --restore <RESTORE>`, with no cluster name.
  `EXPECTED.md` set them apart before the run.
- Nothing changes: observed true on all six machines in the compared state (next sentence).

The messages, from `daemon/src/api/v2/local.rs:137-146` (the CLI's refusals are
`daemon/src/cli/setup.rs:266` and `:605`):

```
error: conflict: this machine already belongs to cluster "edge003-a" (id ...); nca setup does not start another cluster here
error: conflict: this machine is already enrolled in cluster "edge003-a" (id ...)
```

With the daemon not running each ends with ``(the daemon of this machine is not running; `nca setup`
without options starts it)``.

**"The cluster id, CA, data key, gossip key, admin tokens, machine id, address block and replicated log
stay as they were, no second consensus group starts, no join token use is charged, and running containers
keep running."**

- Cluster id, machine id, address block: observed true, equal on 6 of 6 machines.
- CA, data key: observed true. 21 rows of the `identity` table equal by SHA-256 on five machines, 18 on the
  worker (which holds no CA key or data key); `tls/ca.pem`, `config.json`, `overlay.key` equal.
- Gossip key: not observed. `local.db` of this build has no `gossip_key` row (only the comment at
  `daemon/src/state/schema.rs` names one).
- Admin tokens: observed true. `nca token list` of A (6 entries on m1), B (3 on m5) and the restored
  cluster (1 on m6) equal before and after phase 1; files under `/root` (saved contexts) equal in every
  phase.
- Replicated log: observed true for the prefix: m1 to m3 entries 0..75, m5 0..36, m6 7..18, same count and
  SHA-256 after. The worker's `raft.db` holds no entry, before and after. **Not observed: what was
  appended.** By the second snapshot the logs of m1 to m3 had 5 to 6 more entries, m5's 3 and m6's 3; their content was not read, so this run does not itself show that none came from a command.
  On the stopped, killed and uninstalled machines every file, `raft.db` included, was byte for byte equal.
  In the source the refusal returns before anything is proposed (`cli/setup.rs:266` and `:605` before any
  `POST`, `api/v2/local.rs:150` and `:171` before the enrolment handle).
- No second consensus group: observed true. Daemon process id and restart count, its one process and its
  listening sockets equal on 6 of 6; voters and machine lists equal; same file names in the data directory.
- No join token use: observed true for phase 1. The four fresh tokens (controller and worker of A and of
  B), each offered more than once, had `uses_left` 1 before and after. **Not observed for phases 2 to 4:**
  the token lists were not read again after them (on those machines every file was equal and no daemon
  ran).
- Running containers: observed true. Same ids, names and start times on every machine in every phase.

**"This holds whichever token is offered (a fresh valid token of the same cluster or a token of another
cluster) and whichever of those options are passed."**
Observed true. Join tokens of the own and of the other cluster, controller and worker tokens, on machines
set up, joined and restored (m3 was offered only its own cluster's token). Each option alone on m1:
`--name` (a new name and the cluster's own), `--advertise`, `--admin-san`, `--pod-cidr`,
`--machine-prefix`, `--restore` (alone and with authority, a real backup), `--save-context`,
`--reserve-cpu`, `--reserve-memory`, `--reserve-disk`; all together; a link token with `--name` (m1, m2;
its website received 0 calls). m2 to m6 got `--name`, and `--advertise` or `--reserve-memory` in some
phases. The exception is the two parser errors above.

**"`nca setup` without any of them is IDM-001's."** Not part of this check.

**Load: "Live cluster of 3 VMs plus a second 1-VM cluster ... SHA-256 of the files under
`/var/lib/nca/tls/` and of `/etc/nca/config.json`, the cluster id, machine ids, both tokens' `uses_left`
and the running container ids are equal before and after."** The three commands of the record are the
first three of `commands.jsonl`; all the named values were equal. Not observed on VMs: the machines are
containers on one WSL kernel. The cluster is larger than the record's (a worker and a restored machine
added).

**"Negative control: a build without the already-initialised check fails on the cluster id comparison."**
Observed true. With `control.patch` the same script ends with 83 of 258 assertions holding; the cluster id
comparison fails in 12 of 12 places (m1: `20a88186-...` to `c4ad5326-...`, the restored cluster's).
The record's first command, `nca setup --name other --advertise ...` on m1, exits 0 with a new cluster
id (`83e3d240-...`). One command ran into the 150 s limit of the script. Join tokens are gone from the token lists, and the
link token's website got 4 calls. The patch had to remove every layer: the CLI's two refusals, the
daemon's two, the tests in `cluster::init` and `cluster::join`, and it gives an enrolled daemon the
enrolment handle.

**"Evidence: commit hash, the exact commands, and the local run log."** Above and in `assets/EDGE-003/`.

## Not covered

- A second architecture or real VMs.
- `nca setup` or `nca join` on an enrolled machine while an update is running.
- A worker that has no view yet (its message would give the id only), and a machine that left its cluster
  (it holds no cluster state any more).
- `nca join` without `--token-stdin`, or with empty or malformed input, on an enrolled machine.
- The script compares the Docker network names, not nftables rules.

## Run it again

```
~/nca127/bin/build 5b6b96b6 ~/nca127/rel/nca-125-5b6b96b6
bash docs/testing/1.2.5/daemon/helpers/EDGE-003/run.sh ~/nca127/rel/nca-125-5b6b96b6 <outdir>
~/nca127/bin/build 5b6b96b6 <control binary> docs/testing/1.2.5/daemon/helpers/EDGE-003/control.patch
bash docs/testing/1.2.5/daemon/helpers/EDGE-003/run.sh <control binary> <outdir>
```

`FIX_PREFIX` and `FIX_SUBNET` default to `nca-o4` and `172.31.165`; `run.sh` removes what it made.

## On the commit that ships

Run once on 2026-12-23 in the final round, on the laptop. No attempt used, no rerun, no harness fault.

| | |
|---|---|
| Product | `release/1.2.5` at `982a4fc9`, the shipping build `~/nca127/rel/nca-125-6b8e39dc`, `nca 1.2.5 (admin API v3)`, SHA-256 `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd` |
| Control | `982a4fc9` with `helpers/EDGE-003/final/control.patch`, `FAST=1` build (thin LTO), SHA-256 `2618b251e79176e7eb4554f5f83da103dfd06101c58003f7995265e9f91dd1cb` |
| Scripts | `helpers/EDGE-003/run.sh`, `check.py`, `deploy_app.py` and `helpers/shared/` as committed; `final/EXPECTED.md` and `final/control.patch` committed at `dc49eb9c` before the run |
| Results | `assets/EDGE-003/final/product/` and `control/` |

`git diff --stat 982a4fc9 origin/release/1.2.5 -- daemon sdk scripts aws-handler` was empty.

The one change to the check: the control patch was remade, with the same change, because the earlier one no
longer applies to `daemon/src/cli/setup.rs`. The shared fixture's `website.py` and `clients.py` had changed
since the first check (PR #634); they were used as they are.

Load (`uptime`): product run 11:52:37 load 2.94, 1.53, 1.76 to 12:00:33 load 20.68, 13.39, 7.53 (the control
build ran beside it); control 12:27:03 load 14.23, 10.55, 9.21 to 12:35:24 load 13.10, 12.89, 10.82. The
record has no bound in time.

### Tester's reading

Sentence by sentence, in the order of the first check above.

- **Refused** (exit nonzero): observed true, 60 of 60 (38 `nca setup`, 22 `nca join`): 58 with 1, 2 with 2.
  Slowest 0.16 s (first check 0.32 s).
- **Names the cluster**: observed true for 58 of 58 command lines the argument parser accepts. Observed false
  for the same two as before, `nca setup --restore-authority FILE` and `--restore-authority-sha256 HEX`
  without `--restore`: exit 2, `error: the following required arguments were not provided: --restore
  <RESTORE>`, no cluster named (`daemon/src/cli/args.rs:190` and `:193`). Recorded, not counted
  (`READINGS.md`).
- New on this commit: a refused `nca setup TOKEN --name other` ends with ``; to link it, run `nca setup` with
  the token and no other option`` (m1 running and stopped, m2), after the cluster's name and ID.
- **Cluster ID, machine ID, address block**: observed equal, 6 of 6 machines.
- **CA, data key**: observed equal by SHA-256, 21 `identity` rows on five machines, 18 on the worker;
  `tls/ca.pem`, `config.json`, `overlay.key` equal. One row, `worker_authorization_lease`, changes by itself
  and was left out, on all six.
- **Gossip key**: not observed (`local.db` has no such row; 22 rows on m1).
- **Admin tokens**: token lists equal in phase 1 (6 entries on m1, 3 on m5, 1 on m6); files under `/root`
  equal.
- **Replicated log**: the prefix is equal (m1 to m3 entries 0..78, m5 0..36, m6 7..20; the worker has none).
  **Not observed: what was appended** meanwhile (3 to 4 entries on A, 2 on m5, 3 on m6). On stopped, killed
  and uninstalled machines every compared file was equal.
- **No second consensus group**: observed true (same daemon process ID, restart count, process and listeners;
  voters and machine lists equal).
- **No join token use**: `uses_left` 1 before and after phase 1 for the four fresh tokens. **Not observed for
  phases 2 to 4**: the token lists were not read again.
- **Running containers keep running**: observed true (same IDs, names and start times in every phase).
- **Whichever token and options**: observed true, with the two parser errors above. `SetupArgs` and
  `JoinArgs` are unchanged since the first check.
- **Three commands of the record, SHA-256, IDs, `uses_left`, container IDs equal**: observed true. On
  machine containers, not VMs.

All 258 counted assertions held. The link token's website got 0 calls.

**Negative control**: observed true. 87 of 258 assertions held (first check 83); the cluster ID comparison
failed in 12 of 12 places (m1 in phase 1: `29d7ead5-...` to `9e58b31e-...`). The record's first command,
`nca setup --name other --advertise ...` on m1, exited 0 with a new cluster ID. The join tokens were gone
from the lists, and the link token's website got 6 calls. One command (`nca join` on m2 with B's token,
phase 4) ran into the script's 150 s limit, as in the first check.

**Evidence** (commit, commands, run log): here and in `assets/EDGE-003/final/`.

### Not covered

As in the first check. The apps' pods have the fixture's 0.05 of a core; no request was sent to them and
their throttling was not recorded.

### Run it again

```
FAST=1 ~/nca127/bin/build 982a4fc9 <control binary> docs/testing/1.2.5/daemon/helpers/EDGE-003/final/control.patch
bash docs/testing/1.2.5/daemon/helpers/EDGE-003/run.sh ~/nca127/rel/nca-125-6b8e39dc <outdir>
bash docs/testing/1.2.5/daemon/helpers/EDGE-003/run.sh <control binary> <outdir>
```
