# PERF-001: binary size and install footprint, on 1.2.5

Record: [daemon performance rubric](../../../../daemon/rubrics/performance.csv), row PERF-001. Script and what
was fixed before the run: [helpers/PERF-001](../../helpers/PERF-001/EXPECTED.md). Byte table:
[bytes.csv](assets/PERF-001/bytes.csv). Full output: [run.log](assets/PERF-001/run.log).

## What ran

- Commit `5b6b96b6`, release binary `nca-125-5b6b96b6`, SHA-256
  `8b2b553cb7e915d3b6d5df4a591dd8459569a604e4fec89964f09f9a46e31edd`, `nca 1.2.5 (admin API v3)`.
- k3s `v1.33.6+k3s1` and Nomad `v1.10.5`, linux amd64, checked against their releases' SHA-256 files.
- Host: a privileged container (4 CPUs, 4 GiB) from `ubuntu:24.04` with systemd 255, `docker.io` 29.1.3
  (overlay2) and the noble `iproute2`, `nftables`, `kmod`, `iptables`; WSL2 kernel `6.18.58.1`; laptop with an
  AMD Ryzen 9 8945HS (16 CPUs, 25 GB). Not a GitHub runner.
- 2026-12-22, 12:42:40 to 12:45:21 UTC (load 11.41 at the start, 12.21 at the end). The record has no bound in
  time.

This was the second run. In the first, a fault of the script left the machine without internet
(`failed to set gateway: file exists`): no ingress image and no k3s image could be pulled, so its disk figures
mean nothing. It was stopped, the route step fixed (commit `ed18f331`) and the whole script run again, because
the disk figures need a fresh machine. Its setup steps had the same exit codes (A 1, B 0).
[Its log](assets/PERF-001/run1-harness-fault.log).

## Byte table

| What | Bytes |
|---|---|
| `nca` release binary | 44,508,336 (42.45 MiB) |
| k3s binary | 74,305,720 |
| Nomad binary | 135,620,816 |
| NCA disk: binary | 44,511,232 |
| NCA disk: `/etc/nca` | 8,192 |
| NCA disk: `/var/lib/nca` | 1,818,624 |
| NCA disk: growth of the image store (Caddy 2.11.3, CoreDNS 1.13.1) | 147,644,416 |
| **NCA disk, total** | **193,982,464** |
| k3s disk when its node is Ready (no system pod yet) | 320,729,088 |
| k3s disk with the `kube-system` pods up | 1,115,803,648 |

## Tester's reading

The record's specification:

| Sentence | Observed | Numbers |
|---|---|---|
| The release binary for linux x86_64 is at most 32 MiB | **false** | 44,508,336 bytes, 10,953,904 over 33,554,432. A stripped copy (not what is released) is 36,819,688, also over |
| A host needs nothing installed besides it and Docker Engine; the host tools are those of a stock Ubuntu 24.04 server image | **false** | `sudo nca setup` exits 1: `error: unavailable: the program wg is missing: install the package wireguard-tools`. Neither stock manifest lists `wireguard-tools` |
| At most 0.5 times the k3s binary | **false** | 0.599 times |
| At most 0.5 times the Nomad binary | true | 0.328 times |
| Disk added is at most 0.5 times what a ready one-node k3s adds | **false** when k3s is measured at node Ready; true with its system pods up | 0.605 times; 0.174 times |

The pass criteria:

| Sentence | Observed |
|---|---|
| Install smoke on one GitHub-hosted ubuntu-24.04 runner with Docker Engine preinstalled, hardware class recorded | not observed: no workflow was run. The laptop's hardware is above |
| Record in bytes the `nca` binary and, side by side in the same run, the pinned k3s and Nomad binaries, versions recorded | true |
| With apt and snap replaced by stubs that fail, `sudo nca setup` succeeds and `nca cluster status` answers | **false** on the host as described (exit 1, nothing left behind). With `wireguard-tools` put on the host by hand: setup exit 0, status exit 0, stub log empty |
| Disk added is measured with du (binary, `/etc/nca`, `/var/lib/nca`, image store) once the cluster answers | measured, on the host with `wireguard-tools` |
| Then `nca uninstall`, delete `/etc/nca` and `/var/lib/nca`, prune images, and measure k3s the same way once its node is Ready | done; both k3s moments are in the table |
| Sizes are deterministic, so one run suffices | one counted disk run |
| Evidence: commit hash, versions, byte table, Actions run URL | the first three are here; no Actions run URL |

The record's two texts give different moments for k3s: "measure a k3s server the same way once its node is
Ready" against "what a ready one-node k3s server adds (binary, extracted data, images it pulls at start)". At
node Ready, `kubectl get pods -A` still printed `No resources found`, so no image had been pulled. The earlier
check ([1.0.0](../../../../daemon/evidence/performance/PERF-001.md)) measured after CoreDNS and Traefik.

The row names no negative control; none was run.

## Product findings

1. **`nca setup` does not run on a stock Ubuntu 24.04 server with Docker.** `daemon/src/net/mod.rs:39` lists
   `wg` among the required programs and `:215` refuses without it. `README.md` and `docs/api/v3.md`
   ("Command line") name `wireguard-tools` as required, against the record's first paragraph. The refusal
   itself is clean: before and after, no unit, no `/etc/nca`, `/var/lib/nca`, `/run/nca`, container or table.
2. **The binary is over 32 MiB and over half of k3s.** `.github/workflows/release.yml:77-84` publishes
   `cargo build --release --locked` without stripping, and `daemon/Cargo.toml` `[profile.release]` sets no
   `strip`. The 1.0.0 evidence had 28,465,936 bytes; a build of `main` at `e7db1b6f` here is 42,827,800.

## Not covered

- A GitHub-hosted runner, an Actions run, Ubuntu's own kernel, a virtual machine.
- Docker's containerd image store (the default of a new Docker 29 installation): the machine used overlay2, as
  the fixture does. That store also keeps the compressed layers, so NCA's figure would likely be higher.
- `docker-ce` packages from Docker's repository; `docker.io` from Ubuntu was used.
- NFS volumes call `mount -t nfs4` (`daemon/src/machine/volumes.rs:847`); `nfs-common` is not in the stock
  manifests either. Not exercised: a one-machine cluster without volumes does not call it.
- `nca uninstall` as the record writes it (no `--purge`) keeps the two ingress containers running, so
  `docker image prune -af` reclaims 0 B. No figure depends on it.

## Run it again

```bash
H=docs/testing/1.2.5/daemon/helpers/PERF-001
bash $H/fetch.sh ~/nca127/dl-nca-o6
FIX_PREFIX=nca-o6 FIX_SUBNET=172.31.167 bash $H/run.sh <release binary> ~/nca127/dl-nca-o6 <output directory>
```
