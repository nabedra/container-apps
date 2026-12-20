# VNET-001 Network bytes are counted per pod by where they go: observations on three Docker machines

This note records what was observed on three Docker machines, each running the real daemon, with the usage webhook delivering to a receiver outside the cluster. No verdict is set here. Every number below is taken from the records the receiver received (`assets/VNET-001/batches.ndjson`), except where another source is named.

## What was run

- Base commit: `1f412d0f3deecd761971c73c23bd0de6b3c9acbb` (`release/1.2.3`, after PR #418), branch `t/vnet-001`. The scripts, the mutant patch, this note and its assets are the commit this note sits in; `daemon/src` is unchanged in that commit (the negative control changed one line of it for one run, and it was reverted with `git checkout -- daemon/src`; `git apply --check` of the patch on the clean tree passes).
- Date: 2026-12-20 (UTC), clean run 17:34 to 17:39, negative control 17:46. Another run was using Docker on the same laptop.
- Binary: `nca 1.2.3`, `cargo build --release --locked` through `nice -n 19 ~/nca123/bin/cg` (4 min 25 s), sha256 `8a27a79109f1b489...` (full values in [environment.txt](assets/VNET-001/environment.txt)). The same binary on all three machines.
- Environment ([environment.txt](assets/VNET-001/environment.txt)): host kernel `6.18.58.1-microsoft-standard-WSL2` (the three machines share it), host nftables 1.1.6, host Docker 29.1.3. Inside each machine (Debian trixie, systemd as PID 1, privileged): nftables 1.1.3 (the table is installed by this one), inner Docker 26.1.5, wireguard-tools 1.0.20210914. Python 3.14.4 on the host for the SDK; the workload image is `python:3.11-alpine`.
- The machines (all on the Docker network `nca-rel-vnet-net`, 172.31.236.0/24, built from `scripts/live/lib.sh` and `Dockerfile.machine`):
  - m1 `.11`: `nca init`, controller, ingress (the route `sink.vnet.test` is served by its Caddy). No pod runs on it.
  - m2 `.12`: worker, machine label `vnet=a`; pod block 100.64.1.0/24. `sink` runs here.
  - m3 `.13`: worker, machine label `vnet=b`; pod block 100.64.2.0/24. `src` and `third` run here.
  - client host `.30` (`nca-rel-vnet-client`, `python:3.11-slim-bookworm`, not a cluster member): the usage receiver (HTTPS :8443 with a test CA that the machines trust, checks the `X-NCA-Signature` with the dummy secret `dummy-vnet-secret`, answers 200, appends every body to a file), the outside HTTP server (:8081), and the outside client of steps 2 and 3.
- How machines talk. Between machines: the daemon's WireGuard interface `nca-wg` on UDP 51820, over the Docker network. `m3`'s route to the sink pod: `100.64.1.2 dev nca-wg src 100.64.2.1` (step 1 output). During step 1 the `nca-wg` peer counters read from `wg show nca-wg transfer` ([wg-transfer-step1.json](assets/VNET-001/wg-transfer-step1.json)): on m2 the peer m3 went from 156 rx / 212 tx bytes to 55 649 112 rx / 1 004 052 tx; on m3 the peer m2 from 212 / 304 to 1 004 052 / 55 649 260. So the 50 MiB of step 1 did cross the WireGuard overlay (55.6 MB on the wire against 52.5 MB of IP packets: the encapsulation). Route traffic (steps 2 and 3) goes from m1's Caddy to the pod on m2 through the same overlay (`100.64.1.0/24 dev nca-wg` on m1); the end-of-run counters on m1 and m2 show 107 MiB received and 55 MiB sent by their peers (includes the negative control's download). The `inet nca_meter` table on m2 counted only the sink's address (100.64.1.2) in all three sets ([nft-meter-end-m2.txt](assets/VNET-001/nft-meter-end-m2.txt)).
- Declarations: `UsageWebhook(url="https://172.31.236.30:8443/", secret=Secret("usage-signing-key"), every="10s")`, `sink` (route `sink.vnet.test`, plain HTTP, requires `vnet=a`), `src` (`connects_to=["sink"]`, requires `vnet=b`), `third` (requires `vnet=b`, `connects_to=["sink"]`, changed to `["src"]` in step 6); each one pod, `reserved_cpu` 0.1, `max_cpu` 1, 128 MiB, labels `{"check": "vnet-001"}`. The pods run [server.py](../../helpers/VNET-001/server.py) (`GET /down?mib=N`, `POST /up`, `GET /healthz`). Transfers are driven by [xfer.py](../../helpers/VNET-001/xfer.py): from inside the pod's own container (`docker exec` into it, so the packets have the pod's address) or from the client host. 50 MiB is 52 428 800 bytes.
- Scripts: [run.sh](../../helpers/VNET-001/run.sh) (`up`, `check`, `down`, or all three), [vnet001.py](../../helpers/VNET-001/vnet001.py) (the seven steps), [receiver.py](../../helpers/VNET-001/receiver.py), [server.py](../../helpers/VNET-001/server.py), [xfer.py](../../helpers/VNET-001/xfer.py), [negative_control.py](../../helpers/VNET-001/negative_control.py), [every-peer-is-a-pod.patch](../../helpers/VNET-001/every-peer-is-a-pod.patch).
- Commands (from the clone, inside WSL):
  - `cd daemon && nice -n 19 ~/nca123/bin/cg build --release --locked`: `Finished`, 4 m 25 s.
  - `bash docs/testing/1.2.3/daemon/helpers/VNET-001/run.sh up`: about 95 s; machines up and enrolled (3 active).
  - `bash docs/testing/1.2.3/daemon/helpers/VNET-001/run.sh check`: 17:34:32 to 17:39:31 UTC, run once ([transcript.txt](assets/VNET-001/transcript.txt), [results.json](assets/VNET-001/results.json)). The full `run.sh` (up, check, down in one call) was not run as one command: `up`, `check` and `down` were run one after the other.
  - Negative control: see below.
  - `bash docs/testing/1.2.3/daemon/helpers/VNET-001/run.sh down`.
- Script faults found and fixed before the run: `run.sh`/`vnet001.py` had the repository root one directory off (both stopped at once, before any container existed); nothing else was rerun.
- One change after the run: the line "transfer: N bytes" of a POST in the transcript printed the length of the server's answer (8, the digits of `52428800`) instead of the number the server answered. `xfer.py` now reads the number. It changes only that printed line, not any measured growth, and the check was not rerun, so the committed `xfer.py` differs from the one that ran by those lines (the negative control ran with the fixed one and printed the server's count of a download, which is a GET and was not affected).
- Dummy values only: the signing secret is `dummy-vnet-secret`; no API key, join token or private key is in the assets (the daemon journals in the assets were searched for them).

## Measured values, step by step

Growth of a quantity = the sum of that quantity over the records of the app received after a snapshot taken just before the transfer, read once at least two further reports (batches that carry a record of `sink` and of `src`) had arrived after the transfer ended. `every` was 10 s. Bounds are the record's.

| Step | What was done | Quantity | Measured | Record's bound |
|---|---|---|---|---|
| 1 | `src` POSTs 50 MiB to `http://sink.internal:8080/up` (m3 to m2, through `nca-wg`; the server counted 52 428 800 bytes, 0.95 s) | `src` `private_bytes` | +52 492 296 = 50.061 MiB | 50 to 55 MiB |
| | | `sink` `private_bytes` | +543 814 = 0.519 MiB | below 3 MiB |
| 2 | client host GETs `/down?mib=50` from `172.31.236.11` (m1, ingress) with `Host: sink.vnet.test` (52 428 800 bytes read, 0.91 s) | `sink` `egress_bytes` | +52 491 683 = 50.060 MiB | 50 to 55 MiB |
| | | `sink` `private_bytes` | +0 | below 1 MiB |
| 3 | client host POSTs 50 MiB to the route (the server counted 52 428 800 bytes, 1.06 s) | `sink` `ingress_bytes` | +53 389 733 = 50.916 MiB | 50 to 55 MiB |
| 4a | `src` GETs 50 MiB from the outside server `172.31.236.30:8081` (0.05 s) | `src` `ingress_bytes` | +52 477 981 = 50.047 MiB | 50 to 55 MiB |
| 4b | then POSTs 50 MiB to it (0.04 s) | `src` `egress_bytes` | +52 511 332 = 50.079 MiB | 50 to 55 MiB |
| 5 | whole run until after step 6: Docker `tx_bytes` of the container (`GET /containers/{id}/stats` on the machine's Docker socket, `eth0`) against `egress_bytes + private_bytes` summed over every record of the app | `sink` | `tx_bytes` 54 541 301; `egress` 53 050 009 + `private` 1 044 480 = 54 094 489: 0.9918, -0.82 % | within 5 % |
| | | `src` | `tx_bytes` 157 610 096; `egress` 52 535 762 + `private` 105 006 372 = 157 542 134: 0.9996, -0.04 % | within 5 % |
| 6 | repeat of step 1 at 8 MiB/s at most (6.25 s); a `cluster.deploy` changing `third`'s `connects_to` from `["sink"]` to `["src"]` was sent 2.5 s after the transfer began and answered 33 ms later (3.9 s before it ended), action `updated`; the policy table `inet nca` changed on m2 (`b1daf073c0` to `eb168b9b27`) and m3 (`d3e0fa70f0` to `6a6fa6d7f9`) | `src` `private_bytes` | +52 514 076 = 50.081 MiB | 50 to 55 MiB |
| | | `sink` `private_bytes` | +500 666 = 0.477 MiB | (below 3 MiB, as in step 1) |
| 7 | `apps.restart("src")` answered at 17:37:29.912; the new pod `src:0:124` (address 100.64.2.4; the old was `src:0:43`, 100.64.2.2) was ready 44.3 s later; then no transfer for 60 s and two reports | the 11 records of `src` with `start` at or after the answer: `ingress_bytes` | 16 404 = 0.016 MiB | below 1 MiB |
| | | `egress_bytes` | 14 688 = 0.014 MiB | below 1 MiB |
| | | `private_bytes` | 0 | below 1 MiB |

Every other quantity of `sink` and `src` in each step stayed at the idle level, about 1.4 KB received and 1.2 KB sent per 10 s window (health probes and the like), plus the acknowledgements of the transfer: `sink` `private_bytes` +0.52 MiB in step 1 (the ACKs to `src`), `sink` `ingress_bytes` +0.51 MiB in step 2 and `egress_bytes` +0.52 MiB in step 3 (the client's and Caddy's ACKs), `src` `ingress_bytes` +0.06 MiB in the upload of step 4. All quantities of every step are in [transcript.txt](assets/VNET-001/transcript.txt) and [results.json](assets/VNET-001/results.json).

Counters per machine after each step: `nft list table inet nca_meter` on m1, m2 and m3 is saved as `nft-meter-stepN-mX.txt` (and at the end), the policy tables as `nft-policy-end-mX.txt`. The table holds the three sets `rx_outside`, `tx_outside`, `tx_pods` with one element for the pod address of the machine's pod. At the end of the run on m2 (sink): `rx_outside` 53 955 351 bytes, `tx_outside` 53 065 617, `tx_pods` 1 044 480. The meter has no element for m1 (no pod there).

Delivery: 31 batches received in the clean run, 31 distinct ids, 31 of 31 with a valid signature, `usage.get()` at the end `undelivered=0`, `last_error=None`. The last 400 lines of the `nca` journal of each machine (taken at the end of the clean run) contain no line with "warn" or "error".

### How the windows fell

Records have leader-stamped windows ([batches.ndjson](assets/VNET-001/batches.ndjson)). The transfers of steps 1 to 4 each landed whole in one record (a window of about 10 s). In step 6 the 50 MiB, sent between 17:36:49.576 and 17:36:56.026 UTC, were split between two records of `src`: `1.15.1` (window 17:36:47.481 to 17:36:57.482, `private_bytes` 36 563 348) and `1.16.1` (window 17:36:57.482 to 17:37:08.006, 15 950 728), the second window starting 1.46 s after the transfer ended. So the last 2 s of the transfer were counted in a window that starts after the transfer ended; the total of the two records, 52 514 076, is the number in the table. (All clock times in this paragraph are the receiver's epoch milliseconds shown as UTC time of day.) Idle windows after it carried only the idle level.

## Negative control

Mutant: [every-peer-is-a-pod.patch](../../helpers/VNET-001/every-peer-is-a-pod.patch), one line of `daemon/src/net/meter.rs` (`render`): `let pod = |field: &str| format!("ip {field} {cidr} ip {field} & {hostmask} != 0.0.0.1");` becomes `format!("ip {field} 0.0.0.0/0")`, so the rules of the `sent` and `received` chains treat every peer, a gateway and an outside address included, as a pod (rendered rules in [nft-meter-mutant-rules-m2.txt](assets/VNET-001/negative-control/nft-meter-mutant-rules-m2.txt)). Built with `cg build --release --locked` (3 m 51 s; sha256 `9e70d9be142b8187...`), put on m2, m3 and m1 (in that order) over the running machines with `docker cp`, the service restarted (`systemctl restart nca.service`, pods kept running), and [negative_control.py](../../helpers/VNET-001/negative_control.py) run once: step 2 only, after 2 further reports and 22 s of quiet (17:46:15 to 17:46:53 UTC, [transcript](assets/VNET-001/negative-control/transcript.txt)).

| Quantity | Measured on the mutant | Record's bound |
|---|---|---|
| `sink` `egress_bytes` | +0 | 50 to 55 MiB |
| `sink` `private_bytes` | +52 494 591 = 50.063 MiB | below 1 MiB |
| `sink` `ingress_bytes` | +0 | (none) |

The download of 52 428 800 bytes through the route was reported as `private_bytes`, with nothing as `egress_bytes`, as the record says it would. Then the source was reverted with `git checkout -- daemon/src` (`git status` showed only the new evidence and helper directories) and the patch was checked to apply to the clean tree. The mutant binary was never committed. The same step on the unmutated binary is the step 2 row above (50.060 MiB egress, 0 private). The machines were not put back on the clean binary and the step was not rerun on it after the mutant.

## Not observed, and other limits

- The repeat of the whole check by `run.sh` as a single command was not run; its three modes were run one after the other. The single clean run of `check` is the one in the table; no step was repeated.
- Step 6 sent the 50 MiB at 8 MiB/s at most, so that the deploy would fall in the middle (an unthrottled 50 MiB took about 1 s here, shorter than a deploy). The record does not name a rate; this is my choice. The deploy changed `connects_to` of `third` only; whether the policy re-render happened exactly inside the transfer was not observed with a timestamp (only that the deploy was answered inside it and that the policy tables of m2 and m3 differ before and after).
- Step 5 covers the pods from their start to after step 6 (the pods had not been restarted); `src` was restarted in step 7 after it. Docker's `tx_bytes` was read once, a few seconds before the records were read, so a few KB of idle traffic differ in the time axis between the two.
- Step 7: the new pod got another address (100.64.2.4) than the old one (100.64.2.2), so "a later pod with the same address starts at zero" was not exercised by this run. The 11 records counted for step 7 are those whose `start` is at or after the moment `apps.restart` answered; the record that spans the restart (window 17:37:28.482 to 17:37:38.493 UTC, 2 339 received, 2 080 sent) is not in that sum, and bytes of the restart that fell in it are therefore not either. The sum of all records of `src` that arrived after the restart is 18 743 ingress, 16 768 egress, 0 private bytes.
- The transfers are very fast on this laptop (50 MiB in 0.05 to 1.1 s, all of it on Docker bridges inside one VM), so the throughput bounds of a real network and packet loss and retransmission were not observed. Retransmitted segments would count again at the pod; none was provoked.
- One controller (one voter): m1. A leader change during a transfer was not tried. The daemons of m1, m2 and m3 were restarted once, for the negative control, after the clean run.
- Only plain HTTP through the route was tried (`https: False`); TLS between a client and Caddy is by design not part of the measure and was not tried.
- `third` and `m1` (no pod) were not looked at for their counters beyond the listings.
