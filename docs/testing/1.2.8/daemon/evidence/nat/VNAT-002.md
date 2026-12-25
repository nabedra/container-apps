# VNAT-002 — PASS

Attempt 1 of 2. Candidate `0e176ff7f345118443e7e93bcb4a0c30eb03e124`, 2026-12-25 UTC.

One run of the [check](../../helpers/VNAT-002/check.py) completed and exited zero. The [raw log](assets/VNAT-002/check.log) includes the commit, SHA-256 hashes of the four executed or assembled Python and shell sources, interpreter and kernel versions, and all observed checkpoints. No compiled daemon binary is used by this record.

## Machines and scope

WSL Ubuntu, x86-64, kernel `6.18.58.1-microsoft-standard-WSL2`, Python 3.14.4, botocore 1.45.8 and iptables 1.8.11 (nf_tables). One local EC2 simulator models a controller, public subnet, two private subnets, main and public route tables, dedicated security group, instances, ENIs and volumes. It persists tags across calls, implements EC2 default source/destination checking, idempotency tokens, association and route state, and validates all 647 intercepted API requests against the installed botocore EC2 input shapes. It advances the reconciliation clock by 30 seconds per call and supplies deterministic private health samples. No cloud API is called. Termination and deletion complete immediately in the simulator.

The Linux part runs the shipped rule and private counter service scripts, with independent router, worker and Internet network namespaces linked by a fourth isolated bridge namespace. The router has one interface carrying both traffic directions. This checks actual IPv4 forwarding and packet-level filtering. AWS networking, IAM enforcement, throughput on specific EC2 offerings and live AWS boot or termination latency are outside the frozen record's scope.

## Observations

| Frozen pass criterion | Observed |
| --- | --- |
| Initial launch and health | Five reconciliations over 150 simulated seconds created one instance. The EC2 request explicitly associated a public IPv4 address in the public subnet. Source/destination checking began enabled and was disabled by the running-instance reconciliation. At t+240s both private tables still had no default route and remained pending without a health sample. At t+270s both default routes became active and preferred on the first ENI after a sample. |
| Steady load and missing samples | An ordinary worker ENI occupied the first subnet. Repeated 10 Mbps samples for 660s and four absent samples over 120s each held at one machine and one launch total. During missing samples the active defaults stayed on the first ENI and placement became pending. |
| Growth and ceiling | With one subnet occupied, two consecutive 160 Mbps readings held at one instance; the third triggered one extra launch (t+1170s). After health, the second private subnet used the new ENI and the occupied first kept its original ENI. Both subnets remained on those ENIs with two workers and six 160 Mbps samples (180s), at the configured ceiling of two machines and two launches. |
| Drain and failure | The worker ENI in the second subnet was removed. At t+2100s, after 600s of quiet observations, the spare machine remained present while its route became pending. It was still present after another 60s and terminated at t+2190s after 90s drain grace. Both routes were then active on the first ENI. After simulating its stopped state, one replacement launched and both routes were active and preferred on the replacement by t+2340s. |
| Explicit teardown | Two consecutive removal reconciliations each left zero owned live instances, route tables, security groups, ENIs and volumes. Original route tables matched the initial snapshot and the entire call history contained zero managed NAT gateway calls. |
| Linux IPv4 forwarding | A TCP worker request received `reply:vnat002` from the external listener. That listener saw the router source `198.18.0.2`. The real private counter service, queried through the handler's `probe`, increased from `(0, 1, 262144)` to `(556, 3, 262144)` (accepted bytes, connection count, connection limit). |
| Negative control: unrelated default route | An unrelated gateway default inserted into an owned private table produced the explicit refusal `refusing to change an unrelated default route`. The entire table stayed identical and the reconcile performed zero EC2 writes. |
| Negative control: unsolicited inbound | A TCP attempt from the Internet namespace to a confirmed private listening socket timed out. The router's FORWARD DROP policy recorded 2 dropped packets and 120 bytes, confirming traffic reached the rule path. |

## Repeat

From the repository on a dedicated Linux machine, with Python and the handler's pinned dependencies installed:

```sh
sudo env PYTHONPATH="$PWD/aws-handler:$PWD/sdk/python/src" \
  /path/to/venv/bin/python -u docs/testing/1.2.8/daemon/helpers/VNAT-002/check.py
```

The script deletes its four namespaces and terminates its listener processes in its finalizer. It never sets host forwarding, routing or firewall state.
