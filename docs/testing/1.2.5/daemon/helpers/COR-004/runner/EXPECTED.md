# COR-004 on a GitHub-hosted runner: expectations, fixed before the first dispatch

This finishes the first check on 1.2.5 ([../EXPECTED.md](../EXPECTED.md),
[evidence](../../../evidence/recheck/COR-004.md)), which ran on the laptop and left the sentences that name
GitHub-hosted runners unobserved. Its expectations hold unchanged except for what the table below says.
Record: `docs/testing/daemon/rubrics/correctness.csv`, row COR-004, as it reads today. Product under test:
`release/1.2.5` at `3b5e15ad`, the release build `record.yml` makes on the runner from a branch that differs
from that commit in `docs/` only (checked in every run).

## Jobs

Through `.github/workflows/record.yml`, one dispatch (one job, one fresh runner) per missing item:
`run.sh docker_stopped`, `docker_api`, `wireguard`, `br_netfilter`, `nf_tables`, and one more for
`run.sh control`. One run of each. No rerun except for a fault of this harness.

## Readings (as in the first check)

- "VXLAN overlay support" is the kernel's WireGuard support: 1.2 uses no VXLAN ("Readings settled later",
  `docs/testing/1.2.2-backlog/README.md`). The job unloads and blocks `wireguard`.
- "A Docker Engine API at least as new as the one the daemon needs" is 1.42 (`daemon/src/docker.rs`).
- "Ready" is the machine in state `active` in `nca --json machines`.

## What changed for the runner

| First check | Here |
|---|---|
| Machine under test of `nca setup`: a KVM virtual machine | The runner itself: real systemd, `sudo -H`, its own kernel and Docker, a fresh runner per item, the built binary as `/usr/local/bin/nca` |
| `join` part: fixture containers `m4` (stopped) and `m5` (proxied) against three controllers | The same fixture on the runner, after the runner's own cluster is purged (`nca uninstall --purge`). One `m4` per Docker job, because one job holds one item. The control job holds both, on `m4` and `m5` |
| `join` with `wireguard`, `br_netfilter`, `nf_tables` missing, on a second virtual machine (an addition, not the row's method) | Not run: machine containers share the runner's kernel. The first check's observation on virtual machines stands alone |
| The machine that had left its cluster (an addition) | Kept, in the `docker_stopped` job |
| `guest.sh` removes a module only in a KVM virtual machine | Only on the runner itself (`COR004_RUNNER=1`, `/home/runner`, no container) |
| Snapshot kept whole | Compared whole; the uploaded copy leaves out the `/usr/local` lines and gives their count and digest. The diff is uploaded |
| Load: at most 30 minutes of waiting | At most 10 minutes in one job |
| The fixture checks the free space of `/mnt/c` | A `df` shim on the fixture's `PATH` answers for `/mnt/c` alone |

## How each item is made missing

| Item | Break | Restore |
|---|---|---|
| `wireguard`, `br_netfilter` | `install <module> /bin/false` in `/etc/modprobe.d/cor004-block.conf`, `rmmod` | remove the file, `modprobe` |
| `nf_tables` | Docker restarted with `"iptables": false, "ip6tables": false`, the same block, ruleset flushed, modules removed | remove the file, `modprobe` (Docker stays without its rules) |
| Docker stopped | `systemctl stop docker.service docker.socket` | `systemctl start` both |
| Docker API 1.24 | the real socket is moved to `/run/docker-real.sock`; `apiproxy.pl` listens on `/run/docker.sock` | proxy stopped, socket moved back |

If the runner cannot take an item away, the premise "the item is missing" is false: it is reported with what
the runner answered, and nothing is put in its place.

Premise, checked before every refused command (the item is really missing) and before every success command
(it is back): `ip link add ... type wireguard`; the `bridge-nf-call-iptables` file after `modprobe`;
`nft --check` of an `inet` table; `docker info`; the `Api-Version` of `/run/docker.sock`.

## Commands

`sudo -H nca setup` with no options; in the fixture
`nca join --peer HOST:7400 --token-stdin --advertise HOST:7400` with the join token on stdin. The success
command is the same line with the same token.

## What counts

For every refused command:

1. Exit status exactly 1.
2. stderr names the item. Fixed patterns: `WireGuard`; `br_netfilter`; `inet family`;
   `Docker Engine is not reachable`; `API 1\.24` and `1\.42`.
3. After a refused setup: no file or unit matching `nca*` under `/etc/systemd/system`, no unit file of that
   name known to systemd, no `/var/lib/nca`, and `nca status --json` answers that the daemon is not running.
4. After a refused join: the machine list of the cluster (id, role, address, state) is not empty and equal
   before and after, and the joining machine is in no cluster.
5. "Check the host before they change anything": the snapshot of the machine before and after is equal (the
   `nca` paths and units, every file under `/etc`, `/usr/local`, `/root` with size and time, the network
   links without `veth*`, the nftables tables, Docker's containers and networks). On the machine that left a
   cluster, `/var/lib/nca` is compared by path names only, without `local.db*`.

With the item restored, nothing else done on the machine:

6. The same command exits 0.
7. The machine is `active` within 60 s of the start of that command.

Load: before each command with the 60 s bound, wait until the 1-minute load is below 8. `uptime` is recorded
beside each timing.

## The control

The row names no control; the first check ran one, and this shows that the runner's observations can fail.
The build of the same commit with `control.patch` (`check_host` in `daemon/src/lib.rs` returns success at
once), made on the runner: `setup` with each of the five items missing on the runner, and `join` with each of
the two Docker items missing, refused halves only. The control shows something when, for every item and
command, check 1 or 2 is false.

## Added after run 1 (harness faults; no criterion changed)

Run 1 (`docker_stopped`, https://github.com/nabedra/container-apps/actions/runs/51173871963, scripts at
`0cdee570`) showed two faults of this harness. `docker_stopped` is dispatched once more.

- The runner image has no `wg`. The restored `nca setup` was refused with `the program wg is missing:
  install the package wireguard-tools`. `run.sh` now installs `wireguard-tools` and `nftables` on the runner
  before anything, as `ci.yml`'s install smoke and the first check's virtual machine disk do.
- The left-machine addition ran `nca machine leave` less than a second after the join, and it was refused
  (`the worker has no current receiver authorization`). The leave is now asked again for at most 60 s, and
  its success is a premise. Every refusal it prints is kept in the log.
