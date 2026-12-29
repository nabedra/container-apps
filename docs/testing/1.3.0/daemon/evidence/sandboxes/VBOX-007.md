# VBOX-007 · PASS

On 2026-12-29 both team keys passed all 18 foreign-versus-absent
comparisons each. Each quota race admitted one of three creates.
The slowest waiter ran 4.317 seconds after the sleep request.

[Output and hashes](assets/VBOX-007/run.txt) ·
[Fixture and commands](../../helpers/VBOX-007/README.md)

## Team access

Each key created a guest without supplying labels. Both inherited the
right team. Each guest matched its granted secret in memory and received
the expected reply from its granted Docker app. Each key listed just its
own sleeping box and snapshot. Overriding the team, referencing a foreign
or absent secret or app and attempting to issue an admin key all returned
HTTP 403 for both teams.

All 36 pairs returned HTTP 404 `not_found` with identical bodies after
removing the request ID. This included creating from a named snapshot.
The stored sandbox and snapshot records and last sandbox event stayed
unchanged. No box woke and no copy appeared. For the negative control the
admin listed both boxes and both snapshots and read the correct marker
file in each box.

## Quotas

The app held 3 cores, 7 GiB and one pod. Each case set only the limit
shown. A running guest added a full core, 1 GiB and one pod. Sleeping the
initial guest returned all three figures to the app baseline.

| Limit | Creates running / pending | Fork | Growth | Wake pending at | Waiter running after sleep |
| --- | --- | --- | --- | --- | --- |
| 4 cores | 1 / 2 | 409 | +1 core, 409 | 4 of 4, needs 1 | 3.405 s |
| 8 GiB | 1 / 2 | 409 | +1 GiB, 409 | 8 of 8 GiB, needs 1 GiB | 3.699 s |
| 2 pods | 1 / 2 | 409 | +1 core, 200 | 2 of 2, needs 1 | 4.317 s |

Every blocked create, fork, resize and wake named `team=red`, its holding,
limit and demand. Growing the existing guest under the pod limit raised
the CPU total to five and kept two pods. In each event sequence the
winner slept before the waiter started. Its CPU and memory holdings
fell to zero. Only the waiter held resources alongside the app.

In the CPU case the runner held the slot while waiting for load below
8. The original command-list request returned HTTP 503. The pending
sandbox showed the quota reason and its queued wake ran within 3.405 s
of requesting sleep. The other two requests returned 200. No repeats.

## Environment

One WSL2 Linux 6.18.58.1 x86_64 controller at
`2882b6a07c987fbefba1125326f124a43a6e88ef` used systemd 259, Docker
29.1.3, a 32 GiB XFS volume and KVM guests with 2 GiB disks. Docker
listeners used addresses allocated through the integration app runtime.
Ingress used a test double. The signed fixture used the restored engine
and tools from `b27530db2`. Running controller SHA-256 was
`82d8f52ec9c18fba778483a60fc4e2af4a801d7642f25710c7b14956b8cd6190`.
The first standalone digest identifies the original driver and the
digest marked `-` identifies the guest.
