# PERF-001 on 1.2.5: what is fixed before the run

Record: `docs/testing/daemon/rubrics/performance.csv`, row PERF-001, as it reads on `release/1.2.5` at
`5b6b96b6`. Written before the first run and not changed after it.

## Product under test

`release/1.2.5` at `5b6b96b6`, the file `~/nca127/rel/nca-125-5b6b96b6` (`cargo build --release --locked`,
no features, not stripped). The release workflow (`.github/workflows/release.yml`) builds the same way and
installs the file without stripping it, so the size of the file as built is the size of the release binary.
A stripped copy is measured too, for information only; it takes part in no sentence.

## Comparators

k3s `v1.33.6+k3s1` and Nomad `1.10.5`, linux amd64, the pins of the earlier PERF-001 evidence. Each download
is checked against its release's SHA-256 file.

## Host

The record names a GitHub-hosted `ubuntu-24.04` runner. This check runs no workflow, so it runs on the
laptop instead: a machine container of the shared fixture (`cluster.sh machines 1`) built from
`ubuntu:24.04` (`Dockerfile.ubuntu`), with systemd, `docker.io` from Ubuntu, and `iproute2`, `nftables`,
`kmod`, `iptables` at the versions of Ubuntu noble. No `wireguard-tools`: the package manifests of the stock
Ubuntu 24.04 server cloud image and live server ISO do not list it (kept in `assets/PERF-001/`). The kernel
is the WSL2 kernel, not Ubuntu's. The sentence about the GitHub runner and the Actions run URL are therefore
not observed, whatever the numbers say.

Changes to the fixture's machine, all made before the first measured step:

- The images the fixture preloads are removed from the inner Docker (`docker system prune -af --volumes`),
  so that the ingress images count as disk that NCA adds.
- The machine is also connected to Docker's default bridge and takes its default route and a public DNS
  server from there, so that `nca setup` and k3s pull their images themselves, as on a runner.
- A volume holds `/var/lib/rancher`, so that k3s uses its usual overlay snapshotter. k3s is started with
  `--kube-proxy-arg=conntrack-max-per-core=0`, which a server inside a container needs (no size depends on it).
- `apt`, `apt-get` and `snap` are replaced by stubs that log their arguments and exit 97.
- The inner Docker names `mirror.gcr.io` as a registry mirror (where the bytes come from, not their size).

## Sentences and how each is judged

Numbers are bytes. 32 MiB is 33,554,432 bytes. "Disk" is `du -sxB1`: allocated blocks of one file system, so
that the mounted root file systems of running containers are not counted a second time.

| Id | Sentence | True when |
|---|---|---|
| S1 | The release binary is at most 32 MiB | size of the binary <= 33,554,432 |
| S2 | A host needs nothing installed besides it and Docker Engine; the host tools the daemon calls are those of a stock Ubuntu 24.04 server image | on the host described above, with nothing added, `sudo nca setup` exits 0; and every program the daemon calls for a one-machine cluster is in the stock image's package manifest |
| S3 | At most 0.5 times the k3s binary | 2 x nca <= k3s |
| S4 | At most 0.5 times the Nomad binary | 2 x nca <= nomad |
| S5 | Disk added is at most 0.5 times k3s's | 2 x nca disk <= k3s disk |
| S6 | GitHub-hosted runner, hardware class recorded | not observed (no workflow run); the laptop's hardware is recorded |
| S7 | With apt and snap stubs, `sudo nca setup` succeeds and `nca cluster status` answers | both exit 0 on the host of S2 with the stubs, and the stub log is empty |
| S8 | Evidence: commit, versions, byte table, Actions run URL | the first three present; the URL is not observed |

**nca disk** = the binary + `/etc/nca` + `/var/lib/nca` + the growth of the image store since before
`nca setup`. The image store is the whole of `/var/lib/docker` plus the whole of `/var/lib/containerd`
(an upper bound: it also holds the ingress containers' layers, logs and volumes). Measured once
`nca cluster status` answers and the ingress containers run.

**k3s disk** = the k3s binary + `/var/lib/rancher`, measured twice: when `kubectl wait node --for=condition=Ready`
succeeds (the pass criteria's moment), and again when the deployments of `kube-system` are available and no
pod is pending (the specification's "images it pulls at start"; the earlier check's moment). S5 is counted
true only if it holds against both; if they disagree, both are reported.

## If `nca setup` refuses the host (step A, then step B)

Known before the run: the daemon calls `wg` (`wireguard-tools`), `README.md` requires it, and the stock image
does not have it. So the run has two steps, fixed now:

- **Step A** (judges S2 and S7): the host with nothing added. `sudo nca setup`, then what it left behind.
- **Step B**, only when A fails for a missing package (to observe S3 to S5 at all): the one missing package
  `wireguard-tools` is put on the host with `dpkg -i` from a file in the image, nothing else, and the same
  command runs again. What step B shows does not make S2 or S7 true.

## After the measurement

`nca uninstall` (without `--purge`, as the record says), delete `/etc/nca` and `/var/lib/nca`,
`docker image prune -af`; record what remains. Then, so that nothing of NCA sits in k3s's way, remove the
left containers, the `nca` Docker network, the `nca*` nftables tables and `nca-wg` (no size depends on this).

## Negative control

The row names none, so none is run. The script shows that the stubs fail before it relies on them.
