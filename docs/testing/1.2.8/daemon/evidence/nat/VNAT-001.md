# VNAT-001 — Controller runs and private worker launches

**PASS — attempt 1 (2026-12-25 UTC).** Tested commit `f458e27aecf723126495e309c0b3001e25ef1687`.
The debug daemon `nca 1.2.8` was built with `cargo build --locked --offline --bin nca -j 6`
(`CARGO_PROFILE_DEV_DEBUG=0`), SHA-256 `1f03ecc3827b2b83e4f0a5162190663fe0d096b18f8359f7d8b0e7dca1737b26`.
The build passed. A separate `cargo fmt --check` reported wrapping needed at `event_jobs.rs:189`.

## Observations

One disposable Docker controller in Ubuntu WSL, a local registry mirroring `busybox:stable`,
no worker, no apps, and a substitute infrastructure job whose command checks `NCA_EVENT` for
both `nat.reconcile` and the owner's ID before sleeping 40 seconds. The one-minute load average
was 0.376 when the timed check began. The timer interval was 30 seconds. The local EC2 simulation
used the shipped `Launcher` and `MachineSettings` with an in-memory client. Python networking was
blocked entirely in simulation and limited to the fixture's controller API in the live part.

| Frozen pass criterion | Observed |
| --- | --- |
| Two serialized controller runs within four minutes without a worker event | Both completed by 125.51 s; event IDs 3 and 6; each succeeded at attempt 1 with exit 0. The run durations were 40.062 s and 40.054 s. The second was admitted 19.414 s after the first finished; maximum pending or running was one. The complete worker-event listing (`capacity.needed`, `machine.idle`, `machine.lost`) was empty. |
| No new run while paused for one full interval | Pause was committed and the run ID set remained equal for 35.14 s (two before and two after). |
| Reject second owner | Deploy of `nat-second` returned HTTP 409 `conflict`, naming both owners and `nat.reconcile`. The only persisted job was `nat-primary`. |
| No worker launches before readiness; one private launch using a preferred ready route with public IPv4 disabled | Blackholed and disassociated route tables returned `Later` and zero launches. With two active associated routes, the preferred subnet was selected ahead of the ready subnet regardless of enumeration order; one EC2 `RunInstances` request contained a single network interface, device index 0, `AssociatePublicIpAddress=false`, `MinCount=MaxCount=1`. |
| Ordinary worker comparison | One ordinary launch in its explicitly configured subnet used the top-level subnet and security group, without a network-interface override or a NAT route lookup. |
| Negative control: no pool, zero NAT runs over a full interval | Every run listing remained empty over 35.12 s before deploying the pool. |

No sentence of the frozen record was left unchecked. EC2 API behavior was simulated locally; no
AWS account, service, network or live launch was needed. This evidence does not establish real AWS
subnet health or IAM enforcement. The check exited 0 on its first run.

## Reproduction

From the tested repository clone, with the local Docker fixture images already loaded and a Python
environment containing the pinned botocore dependency:

```bash
LIVE_PREFIX=nca128-vnat1 LIVE_SUBNET_PREFIX=172.31.227 \
  bash docs/testing/1.2.8/daemon/helpers/VNAT-001/run.sh \
  /path/to/candidate/nca /path/to/venv/bin/python
```

[Check](../../helpers/VNAT-001/check.py) · [Runner](../../helpers/VNAT-001/run.sh) ·
[Attempt 1 raw output](assets/VNAT-001/attempt-1.log).
