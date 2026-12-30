# VNET-001 from 1.2.3 on 1.3.0

**PASS** on 2026-12-29. One run of all seven steps, then one negative control.
All six 50 MiB transfers on the candidate and the control download returned
HTTP 200 and transferred 52,428,800 bytes each.

[Original network metering record](../../../../1.2.3/daemon/rubrics/network_metering.csv) ·
[GitHub run](https://github.com/nabedra/container-apps/actions/runs/52618753485) ·
[Runner script](../../helpers/VNET-001-123/run.sh) ·
[Log](assets/VNET-001/check.log) · [Timings](assets/VNET-001/timings.txt)

The [three Docker machines](assets/VNET-001/pods-at-start.json) ran `nca 1.3.0`
from `b27530db2a0130605189015a0d8b33f5cb67a6ba`. Its [SHA-256](assets/VNET-001/environment.txt)
was `bf9b9f17b2ec0df02f074552884437f683a5622d3229eace0debc94ae8348aea`.
Only m1 served ingress. One `sink` pod on m2 served `sink.vnet.test`.
One `src` pod on m3 had `connects_to=["sink"]`. The client at 172.31.236.30
was outside the cluster on the same Docker network. It ran the HTTP server
on port 8081 and kept [every usage batch](assets/VNET-001/batches.ndjson)
on port 8443. With `every="10s"`, the candidate delivered 31 distinct batches,
all signed correctly, with [none outstanding](assets/VNET-001/usage-status-end.txt).
The file includes those first 31 batches and all subsequent deliveries through the control.

The runner used `nca setup`, a local registry serving `python:3.11-slim-bookworm`,
and Docker's `io.containerd.runc.v2` default runtime so Docker owned each pod's
interface and reported its transmitted bytes. The [original driver](../../../../1.2.3/daemon/helpers/VNET-001/vnet001.py)
read counter growth after two more reports following each transfer.

| Step | Measured growth or comparison | Required |
| --- | --- | --- |
| 1. Private upload from `src` to `sink` | `src` private 50.057 MiB, `sink` private 0.227 MiB | 50–55 MiB and under 3 MiB |
| 2. Client download through route | `sink` egress 50.108 MiB, private 0 bytes | 50–55 MiB and under 1 MiB |
| 3. Client upload through route | `sink` ingress 50.649 MiB | 50–55 MiB |
| 4. `src` downloaded then uploaded to the outside server | Ingress 50.076 MiB, then egress 50.076 MiB | Each 50–55 MiB |
| 5. Egress plus private vs [Docker tx_bytes](assets/VNET-001/docker-tx-bytes-step5.json) | `sink` 53,537,669 vs 53,821,425 bytes (−0.53%), `src` 157,591,606 vs 157,669,604 (−0.05%) | Each within 5% |
| 6. Private upload during a policy change | `src` private 50.084 MiB, `sink` private 0.383 MiB | 50–55 MiB and under 3 MiB |
| 7. Restart `src`, then leave it idle for 60 s | 11 records starting after the restart response added 15,948 ingress, 14,280 egress and 0 private bytes | Each under 1 MiB |

Step 6 ran before step 5 so the Docker comparison included every transfer
on the original pods. The deploy changed `third.connects_to` from `["sink"]`
to `["src"]` during the 6.25 s upload. It returned `updated` at 21:46:46.835 UTC,
3.853 s before the client finished. The policy table changed on both workers.
The restart in step 7 replaced 100.64.2.2 with 100.64.2.4, so this run did
not exercise address reuse.

## Negative control

The [original substitution](../../../../1.2.3/daemon/helpers/VNET-001/every-peer-is-a-pod.patch)
in a separate build made [every peer count as a pod](assets/VNET-001/nft-meter-mutant-rules-m2.txt).
All three machines ran SHA-256 `e21871c86708b5fc0297611995a92955ddc99dae7a0b1b8ef629410b124666d1`.
The [step 2 control](../../../../1.2.3/daemon/helpers/VNET-001/negative_control.py)
used the same `sink` container. It failed both bounds as expected, reporting
0 egress bytes and 52,474,783 private bytes (50.044 MiB).

## First dispatch

The workflow came from `7ab6aec8a601c20e392878900278a414b8cfb5d9` on
`check/130-perf001-ubuntu24`, which selects Ubuntu 24.04. It builds the
candidate with `cargo build --release --locked` in `daemon/`.

```powershell
$script = (Get-Content -Raw docs/testing/1.3.0/daemon/helpers/VNET-001-123/run.sh).Replace("`r","")
gh workflow run record.yml --ref check/130-perf001-ubuntu24 -f record=VNET-001 -f ref=b27530db2a0130605189015a0d8b33f5cb67a6ba -f "command=$script"
```
