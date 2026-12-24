# PERF-001 on the commit that ships: what is fixed before the run

Record: `docs/testing/daemon/rubrics/performance.csv`, row PERF-001, unchanged since the first check's
`5b6b96b6`. Written and committed before the dispatch and not changed after it. The first check's
[EXPECTED.md](../EXPECTED.md) holds except where this file says otherwise: the same comparators and pins,
the same sentences S1 to S8, the same bounds, the same definition of disk, step A and step B, and no
negative control because the row names none (the script shows that the stubs fail before it relies on them).

## Product under test

`release/1.2.5` at `982a4fc9` (F), built on the runner by `record.yml` with `cargo build --release --locked`
(the profile of F: `lto = "fat"`, `codegen-units = 1`; no `strip`). `.github/workflows/release.yml` builds
the same way and installs the file unstripped. Expected, from the orchestrator's note: 38,835,608 bytes,
SHA-256 `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`. Another value is reported.

## Host

The runner itself: `ubuntu-latest` of `record.yml`, started once. No machine container of NCA.

## Readings (both texts, and what is checked)

1. Pass criteria: "one GitHub-hosted **ubuntu-24.04** runner". `record.yml`: `runs-on: ubuntu-latest`, which
   gives **Ubuntu 26.04**. Testers edit nothing under `.github/`. Read: the sentences are measured on 26.04
   and reported as such; the words "ubuntu-24.04" are not observed. The hardware class is recorded.
2. Specification: "A host needs nothing installed besides it and Docker Engine; the host tools the daemon
   calls (systemd, iproute2, nftables, kmod) are those of a stock Ubuntu 24.04 server image."
   `docs/api/v3.md` and `README.md`: `wg` (`wireguard-tools`) is required, and VSET-001 (3) asks for the
   refusal when it is missing. The sentence is checked as the record words it: step A, on the runner as it is,
   judges it. Step B (`wireguard-tools` added) only lets the later steps be measured; it makes neither S2 nor
   S7 true.
3. Specification: "what a ready one-node k3s server adds (binary, extracted data, images it pulls at start)".
   Pass criteria: "measure a k3s server the same way ... once its node is Ready". Both moments are measured;
   S5 counts true only if it holds against both.

"The runner as it is" means: after the workflow's own steps and before anything of this script but reading.
Those steps are not part of a stock runner and cannot be left out: `scripts/run/host.sh` loads the modules
`wireguard`, `vxlan` and `br_netfilter`, raises the inotify limits, gives Docker a registry mirror and
restarts it; `images.sh` builds and pulls images.

## What changes against the first check's script (`run.sh` here)

| First check (machine container on the laptop) | Here |
|---|---|
| Fixture's `cluster.sh machines 1`, commands by `docker exec` | The runner; `sudo` |
| Preloaded images removed with `docker system prune -af --volumes` | The same on the runner, plus `docker builder prune -af` (the workflow's image build leaves cache). The image store is measured twice, 30 s apart, before `nca setup`; both printed |
| Default bridge, route and DNS changes | None |
| `wireguard-tools` `.deb` baked into the image | `apt-get update` and `apt-get download wireguard-tools` into a directory before the stubs; nothing installed until step B, then `dpkg -i` of that file |
| Stubs at `/usr/bin/{apt,apt-get,snap}` | Stubs at every path of the three on root's `PATH`; put back at the end so the workflow's later steps work |
| Volume on `/var/lib/rancher`; k3s with `--kube-proxy-arg=conntrack-max-per-core=0` | The runner's own disk; no such argument (it was for a server inside a container) |
| `ubuntu:24.04` image built and removed | Not used |
| `quiet wait`, `df /mnt/c` | Not on a runner |

Added, printed only, part of no new bound: the product's list of required programs from the source, and the
lines of the two stock Ubuntu 24.04 manifests for their packages (for the second half of S2); whether `wg`,
`nft`, `ip`, `modprobe` are on the runner; the installed size of `wireguard-tools`.

## S6 and S8

S6 is judged: a GitHub-hosted runner with Docker Engine preinstalled, its class printed; reading 1 applies to
the version. S8 is observed when the commit, versions, byte table and the run's URL are in the evidence.
