# EDGE-003 on 1.2.5: expectations, fixed before the first run

Record: `docs/testing/daemon/rubrics/edge_cases.csv`, row EDGE-003 as it reads at `5b6b96b6`.
Product under test: release build of `release/1.2.5` at `5b6b96b6` (`~/nca127/rel/nca-125-5b6b96b6`).

## Fixture

The shared fixture of 1.2.5 (`helpers/shared/cluster.sh`), prefix `nca-o4`, subnet `172.31.165`.
Machine containers with systemd and their own Docker stand for the record's VMs.

| Machine | How it got its cluster state | Cluster |
|---|---|---|
| m1 | `nca setup --name edge003-a` | A |
| m2, m3 | `nca join`, controllers | A |
| m4 | `nca join`, worker, ingress | A |
| m5 | `nca setup --name edge003-b` (the second 1-machine cluster) | B |
| m6 | `nca setup --restore` of a backup of B, on a clean machine | B (restored: keeps B's name and id) |

An app of 4 pods runs on A and an app of 1 pod on B (and so on the restored m6).

## Phases

1. **Daemon running**, on all six machines: the refused commands below, then 15 s, then the second snapshot.
2. **Daemon stopped** (`systemctl stop nca`) on m1, m4 and m6: the machine still holds cluster state, and
   in 1.2.5 the refusal then comes from the command's own reading of `local.db`.
3. **Daemon killed** (`kill -9`, then stopped before systemd starts it again) on m4, so that `local.db`
   may have a `-wal` file. Whether it had one is recorded.
4. **Uninstalled without `--purge`** on m2 (joined) and m5 (set up): data kept, no unit.

## The options

Every field of `SetupArgs` at `5b6b96b6` (`daemon/src/cli/args.rs`), each alone on m1: `--name` (another
name, and the cluster's own name), `--advertise`, `--admin-san`, `--pod-cidr`, `--machine-prefix`,
`--restore`, `--save-context`, `--reserve-cpu`, `--reserve-memory`, `--reserve-disk`; all of them
together; `--restore` with `--restore-authority` and its SHA-256 (a real backup); a link token
(`ncal_...` of the fixture's website) together with `--name`.
`--restore-authority` and `--restore-authority-sha256` are only accepted together with `--restore`, so
they are passed with it. Each is also passed without `--restore`; that is a usage error of the argument
parser. For those two command lines the expectation is: exit non-zero, nothing changes. Whether the
message names the cluster is recorded separately and is not counted with the others.

`nca join`: with a fresh join token of its own cluster and of the other cluster, controller and worker
tokens, without and with `--ingress`, `--advertise`, `--admin-san`, `--reserve-cpu`, `--reserve-memory`.
Join tokens: `--max-uses 1 --expires-in 2h`, made just before the commands.

## Definitions

- **Refused**: the command ends by itself with an exit status other than 0 (a timeout is not a refusal).
- **Names the cluster**: stdout plus stderr contain `cluster "NAME" (id ID)` with the name (`edge003-a` or
  `edge003-b`) and the id of the cluster the machine belongs to. Name and id are also recorded apart.
- **Equal** (before and after), per machine:
  - SHA-256 of every file under `/var/lib/nca/tls/`, of `/etc/nca/config.json` and of
    `/var/lib/nca/overlay.key`; the file names of `/var/lib/nca`;
  - the unit files `nca*` (bytes and modification time) and every file under `/root` (saved contexts);
  - the rows of the `identity` table of `local.db`, by SHA-256. A row that differs between two snapshots
    taken 10 s apart before the commands is left out and listed; `cluster_id`, `machine_id`, `block`,
    `data_key`, `ca.pem`, `ca.key` may never be left out;
  - the raft log: all entries with an index up to the last one before the commands, same count and bytes;
  - `nca status`: cluster id, name, machine id, role, voters, machine count; `nca machines`: id, address,
    role, state;
  - `nca token list`: id, scope, `uses_left`, expiry of every entry. An entry that has expired by the time
    of the second snapshot may be gone and is listed if so;
  - running containers: ids, names and start times; Docker network names;
  - the daemon: process id and restart count, its listening sockets (`ss`, processes named `nca`), the
    `nca` processes.
- In phases 2 to 4 the daemon is not there, so instead: every file under `/var/lib/nca`, `/etc/nca`,
  `/root` and `/run/nca` has the same name and SHA-256 (a file that differs between two snapshots before
  the commands is left out and listed, never a `.db`, a `-wal`, a `-shm`, a key, a certificate or
  `config.json`), the unit files are the same, the unit stays in the same state, no `nca` process
  appears, containers and Docker networks are the same.

## What the gossip key is

The record names a gossip key. `local.db` at `5b6b96b6` has no `gossip_key` identity row (only the schema
comment names it). No separate value is compared; this is reported as not observed.

## Negative control

`control.patch` removes the already-initialised checks at every layer: the two `found.refuse` calls of
`cli/setup.rs`, the two `ctx.cluster` tests of `api/v2/local.rs`, the `MACHINE_ID` tests of
`cluster::init` and `cluster::join`, and it gives an enrolled daemon the enrolment handle (without it
an enrolled daemon has nothing to enrol with). The same `run.sh` and `check.py` on that build. Expected:
the comparison of the cluster id fails.
