# COR-007 on 1.2.5: what is observed, fixed before the first run

Row: `docs/testing/daemon/rubrics/correctness.csv`, COR-007, as it reads at `5b6b96b6`.
Product: release build of `5b6b96b6` (`~/nca127/rel/nca-125-5b6b96b6`). Script: `check.py`, run by `run.sh`.

## Setting

- Machine 1 is one bare machine of the shared fixture (`cluster.sh machines 1`): Debian with systemd, its own
  Docker, the images and the `nca` binary at `/usr/local/bin/nca`. Before setup: no unit, no `/etc/nca`, no
  `/var/lib/nca`, no `nca` process, `nca cluster status` fails.
- The command: `sudo nca setup --name prod --advertise 172.31.164.11:7400`. If the machine image has no
  `sudo`, the same command as root without it, and the evidence says so.
- During setup and the capture the only other containers running are none but the fixture's firewall, which is
  the machine's default router. The website, the registry and the client container are stopped. The client is
  started again for the SDK call; the registry before the deploy.
- "Another machine of the cluster or a client container": the client container on the same network
  (`python:3.11-slim-bookworm` with this clone's SDK, only the URL and the key in its environment).

## Sentences and what makes each observed true

T0 is the moment `nca setup` is started. The 1-minute load is below 8 before T0 (checked every 30 s up to 30
minutes; then run anyway and say so).

| Id | Text | Observed true when |
|---|---|---|
| S0 | "On a machine with Docker and the `nca` binary that is in no cluster" | The setting above, and Docker answers on m1. |
| S1 | "`sudo nca setup ...` creates a new cluster" | Exit 0; output has a cluster id (UUID) equal to the id in `cluster status`. |
| S2 | "whose only voter and leader is this machine" | `voter_ids` has exactly one entry, equal to `leader_id` and to the machine id the command printed. |
| S3 | "the cluster CA and keys" | `local.db` of m1 names `ca.pem`, `ca.key`, `worker_ca.pem`, `worker_ca.key`, `data_key`, `cert.pem`, `key.pem` (names only are read); SHA-256 of the DER of `ca.pem` equals the printed fingerprint and that of the CA inside the key. |
| S4 | "the machine's record (`active`, reachable)" / "`nca machine get` shows the machine `active` and reachable" | `machine get` of the printed id: `state` = `active`, `last_seen` set (there is no `reachable` field in the answer), address 172.31.164.11:7400. |
| S5 | "one admin API key (a self-contained `nca_v1....` credential)" | The key has three parts, prefix `nca_v1`, metadata with cluster id and CA; `token list` has exactly one API key, scope `admin`, with the key's token id; `GET /v3/info` with it answers scope `admin`. |
| S6 | "printed once" | The key is once in stdout of setup and not in its stderr; it is in the output of no later command (`status`, `cluster status`, `machines`, `machine get`, `context list`, `token list`, `apps`, `nca setup` again); not in any file under `/etc/nca`, `/var/lib/nca`, `/run/nca`; not in the journal. Other files of m1 that hold it are listed; the CLI context file of root is documented (`docs/api/v3.md`, "saved as the current context") and is not counted as printing. |
| S7 | "shows name prod, exactly one voter equal to the leader, 1 machine, 0 apps and 0 pods" within 30 s | `cluster status --json` as S2 with `name` = `prod`, `machine_count` 1, `app_count` 0, `pod_count` 0; the plain output shows `prod`. Read finished at most 30 s after T0. |
| S8 | `machine get` within 30 s | S4 read finished at most 30 s after T0. |
| S9 | "``Cluster(url, api_key=key).status()`` with the printed key succeeds over TLS from another machine ... or a client container" within 30 s | From the client container, `Cluster("https://172.31.164.11:7400", api_key=key).status()` returns name `prod` and the printed cluster id, finished at most 30 s after T0. |
| S10 | "deploying a one-pod app returns a deployment with a revision" | From the client container: the deploy of one app with `scale=1` returns a deployment with an id and an integer revision >= 1. |
| S11 | "its pod is ready on this machine within 60 s" | The app has exactly one pod, `ready` and state `ready`, on the printed machine id, at most 60 s after the deploy call started; `docker ps` of m1 shows its container. |
| S12 | "the cluster accepts ``cluster.apps.deploy(app)``" (specification) | Observed as written: whether `cluster.apps` has `deploy`. If it has not, false as written, and S10/S11 are observed with `cluster.deploy(app)`, the SDK's deploy. |
| S13 | "Setup contacts no other machine" | A capture on every interface of m1 from before T0 until at least 12 s after it: no packet leaves `eth0` to a unicast address that is not m1's and no ARP request asks for one. Not counted, and listed: multicast, broadcast, the link-local cloud metadata address `169.254.169.254` and the ARP request for the default router that carries it. |
| S14 | "needs no other machine to be up" | Setup succeeds while no other container of the fixture but the router runs, and no other machine of this cluster exists. |

Not obtainable here, so not observed and not replaced: "Install smoke on a fresh GitHub-hosted Ubuntu
runner" and the "Actions run URL". `.github/` is left alone in 1.2.5 by the owner's decision.

## Control

`control.patch` on `5b6b96b6`, three mutations, one per detector:

1. `GET /v3/cluster/status` reports no leader: S2, S7 must be observed false.
2. `nca setup` prints the key twice: S6 must be observed false.
3. Creating the cluster sends one datagram to `<subnet>.99`: S13 must be observed false.

Everything else must be observed as with the product. The same `check.py` and `run.sh` run both.
