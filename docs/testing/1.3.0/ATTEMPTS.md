# Sandbox checks

Each record starts with two attempts. List every affected record before a fix
and count a diagnostic rerun against the same allowance.

| Record | Before first run | Before second run |
| --- | --- | --- |
| VBOX-024 | 2 left on the host runtime at `5aec70129` | 1 left before the converter fix. Both filesystems reached image conversion. The service manager rejected its settings. Rerun only the two failed boots. |
| VBOX-017 | 2 left at `1765534d9` | 1 left before the CLI fix. The table cut off the device path at `/dev/k…`. Check only the KVM refusal again. |

## Host conversion fix

Before the fix, VBOX-024 had one attempt left. Its two rejection
controls and app on a machine without mkfs.xfs had passed. The same
conversion path also serves the first boot (VBOX-001), custom images (VBOX-013)
and confinement (VBOX-021). Each had two attempts left before this round.

## Outcome

At `b4997b9ac` both failed starts passed on fresh volumes. The original
controls and release size stand. [VBOX-024](daemon/evidence/sandboxes/VBOX-024.md)
has zero attempts left.

At `87bfea54a` the KVM refusal showed the full device path in both the
CLI and the API. All other observations stand from `1765534d9`.
[VBOX-017](daemon/evidence/sandboxes/VBOX-017.md) has zero attempts left.

## Two-machine network check

VBOX-005 has one attempt left. Both guests landed on the same host in the
first fixture. It had enough memory for both. No destination probes ran.
On the remaining attempt give that worker 1.5 GiB and check placement
before the probes. This changes only the VBOX-005 fixture.
