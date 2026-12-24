# COR-007 on a GitHub-hosted runner: what is observed, fixed before the first dispatch

This finishes the first check of 1.2.5 ([../EXPECTED.md](../EXPECTED.md), committed at `121d0e64`), which could
not observe the sentences that name a GitHub-hosted runner. Row: `docs/testing/daemon/rubrics/correctness.csv`,
COR-007, as it reads at `3b5e15ad`. Product: the release build the `record` workflow makes of the check's
branch, whose `daemon/` and `sdk/` are those of `release/1.2.5` at `3b5e15ad` (the run prints the difference).

## Two halves, one job

- **Runner half** (`check.py` here): the machine under test is the runner itself, with real systemd and
  `sudo`. The client is a container on the runner's default Docker network.
- **Live half** (`../check.py`, **unchanged**): machine 1 of the live cluster is a bare machine container of
  the shared fixture on the same runner, after the runner half has purged the daemon from the runner. Its
  S0 to S14 and their bounds are those of `../EXPECTED.md`, word for word.

## What the runner half changes, and why

The sentences S0 to S14 of `../EXPECTED.md` stand, with these differences only.

1. **The machine.** The runner. The binary is copied to `/usr/local/bin/nca`. Commands run as
   `sudo nca ...`; the key file search covers the same directories on the runner (without build trees named
   `target`, `.cargo`, `.rustup`), the journal is the whole system journal.
2. **The command:** `sudo nca setup --name prod --advertise <IP>:7400`, `<IP>` the source address of the
   runner's default route.
3. **A fresh runner has none of the product's images.** The workflow's preparation pulls Caddy, CoreDNS,
   busybox and nginx images beforehand; the check removes them before setup, so whatever the product needs
   it fetches itself, inside the bounds. `busybox:stable` for the app is therefore pulled inside the 60 s.
4. **What else the workflow prepares** and the check leaves as it is: `modprobe wireguard vxlan
   br_netfilter`, inotify limits, a Docker Hub mirror (`mirror.gcr.io`) and a restart of Docker. If the runner
   lacks `wg`, `nft` or `ip`, the package is installed before the check and the run says so.
5. **S0.** No unit `nca*`, no `/etc/nca`, no `/var/lib/nca`, no `nca` process, no nftables table of nca, no
   container of nca, `sudo nca cluster status` fails, Docker answers.
6. **S13, "Setup contacts no other machine".** A runner always talks to GitHub and to Azure, so "nothing
   leaves `eth0`" can't be observed. A tracer (`send.bt`, bpftrace in a privileged container without a
   network) records every TCP connect and every UDP, raw and packet send of every process, with whether the
   process is `nca` or a descendant of one. Window: from a marker sent just before T0 to a marker at least
   12 s after T0. Observed true when in that window
   (a) no process of nca, and
   (b) no process of the Docker engine (`dockerd`, `containerd`, its shims, `docker-proxy`), which setup drives,
   sends or connects to an address that is not this machine's (its own addresses, loopback, containers on its
   bridges), and
   (c) the all-interface capture shows no ARP request out of `eth0` for an address other than the runner's own
   and its default router.
   Not counted, and listed, as before: multicast, broadcast, the metadata address `169.254.169.254`.
   (b) is what the first check's "no packet leaves `eth0`" counted on a machine of its own; here it is named.
   **S13n**, reported beside it and not a sentence of the record: (a) alone, with at least one event of an nca
   process recorded (the tracer sees them).
   The tracer is shown alive by a TCP connect to `127.0.0.1:12` and the two markers appearing in its output,
   with no lost events. Otherwise S13 is not observed.
7. **S14.** No other machine of this cluster exists, and the only container running during setup is the
   tracer.
8. **Time bounds** are unchanged: the reads and the SDK call end within 30 s of T0, the pod is ready within
   60 s of the deploy call. The 1-minute load is below 8 before T0 and before the deploy (up to 30 minutes of
   waiting, then run anyway and say so).

## The runner sentences

| Id | Text | Observed true when |
|---|---|---|
| R1 | "Install smoke on a fresh GitHub-hosted Ubuntu runner" | The runner half ran on such a runner; what it showed is S0 to S14, each by itself. |
| R2 | "and machine 1 of the live cluster" | The live half ran; what it showed is its S0 to S14, each by itself. |
| R3 | "Evidence: commit hash, commands, Actions run URL and local run log." | All four are in the evidence. |

"``cluster.apps.deploy(app)``" (S12): the SDK is checked as it is, its call is `cluster.deploy`, and the
difference is reported.

## Control

The row names none. The runner half is run once more, in its own job, with `control.patch` (the first
check's three mutations, rewritten against `3b5e15ad`) to show that the changed detectors can fail: S2, S7,
S6, S13 and S13n must be observed false. The other sentences as with the product.
