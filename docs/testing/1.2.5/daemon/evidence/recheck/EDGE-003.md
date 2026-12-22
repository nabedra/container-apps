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
