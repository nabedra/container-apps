# COR-004 on 1.2.5: expectations, fixed before the first run

Record: `docs/testing/daemon/rubrics/correctness.csv`, row COR-004, as it reads today. Product under test:
`release/1.2.5` at `5b6b96b6`, release build `~/nca127/rel/nca-125-5b6b96b6`. Run: `run.sh product`, then
`run.sh control` with the control build (`control.patch`: `check_host` in `daemon/src/lib.rs` returns success
at once). One run of each. No rerun except for a fault of this harness.

## Readings

- "VXLAN overlay support" is the kernel's WireGuard support: 1.2 uses no VXLAN ("Readings settled later",
  `docs/testing/1.2.2-backlog/README.md`). The job unloads and blocks `wireguard`.
- "A Docker Engine API at least as new as the one the daemon needs" is 1.42 (`daemon/src/docker.rs`).
- "Ready" is the machine in state `active` in `nca --json machines`.

## Where the laptop differs from the row

| Row | Here |
|---|---|
| GitHub-hosted Ubuntu runners, one job per item | Disposable KVM virtual machines on the laptop with their own kernel (the repository's `scripts/live/vm/vm.sh`, copied here with a second network card added), Ubuntu 24.04 cloud image. One fresh disk per item and command, from one provisioned disk (Docker, `wireguard-tools`, `nftables`, the Caddy and CoreDNS images; no `nca`) |
| Actions run URL | None: workflows are not dispatched in this run |
| Fourth live-cluster VM | Fourth and fifth machine containers of the shared fixture (`m4` Docker stopped, `m5` proxied), against three controllers |

Added, because the row's first sentence covers `nca join` for every item: `nca join` with `wireguard`,
`br_netfilter` and `nf_tables` missing, on a second virtual machine joining a first one over a private link.
Added, because a machine that left a cluster keeps its daemon and takes another code path (the daemon's own
check, `lib.rs`): `nca machine leave` on `m4`, then `nca join` and `nca setup` with Docker stopped.

## How each item is made missing

| Item | Break | Restore |
|---|---|---|
| `wireguard`, `br_netfilter` | `install <module> /bin/false` in `/etc/modprobe.d/cor004-block.conf`, `rmmod` | remove the file, `modprobe` |
| `nf_tables` | Docker restarted with `"iptables": false, "ip6tables": false`, the same block, ruleset flushed, modules removed | remove the file, `modprobe` (Docker stays without its rules) |
| Docker stopped | `systemctl stop docker.service docker.socket` | `systemctl start` both |
| Docker API 1.24 | the real socket is moved to `/run/docker-real.sock`; `apiproxy.pl` (from the 1.2.2 check) listens on `/run/docker.sock` | proxy stopped, socket moved back |

Premise, checked on the machine before every refused command (the item is really missing) and before every
success command (it is back): `ip link add ... type wireguard`; the `bridge-nf-call-iptables` file after
`modprobe`; `nft --check` of an `inet` table; `docker info`; the `Api-Version` of `/run/docker.sock`.

## Commands

`nca setup` (no options; the peer of the join jobs alone gets `--advertise`), and
`nca join --peer HOST:7400 --token-stdin --advertise HOST:7400` with the join token on stdin. The success
command is the same line with the same token.

## What counts

For every refused command:

1. Exit status exactly 1.
2. stderr names the item. Fixed patterns: `WireGuard`; `br_netfilter`; `inet family`;
   `Docker Engine is not reachable`; `API 1\.24` and `1\.42`.
3. After a refused setup: no file or unit matching `nca*` under `/etc/systemd/system`, no unit file of that
   name known to systemd, no `/var/lib/nca`, and `nca status --json` answers that the daemon is not running
   (so there is no cluster).
4. After a refused join: the machine list of the cluster (id, role, address, state) is equal before and after,
   and the joining machine is in no cluster.
5. "Check the host before they change anything": a snapshot of the machine before and after is equal (the
   `nca` paths and units, every file under `/etc`, `/usr/local`, `/root` with size and time, the network
   links without `veth*`, the nftables tables, Docker's containers and networks). On the machine that left a
   cluster, `/var/lib/nca` is compared by path names only, without `local.db*` (the daemon runs).

With the item restored, nothing else done on the machine:

6. The same command exits 0.
7. The machine is `active` within 60 s of the start of that command.

Load: before each command with the 60 s bound, wait until the 1-minute load is below 8 (every 30 s; at most
30 minutes in one run, all waits together; then go on and say so). `uptime` is recorded beside each timing.

## The control

The same script with the control build, refused halves only (and the join that the left-machine part needs).
The control shows something when, for every item and command, check 1 or 2 is false.
