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

## Memory restore on the same host

The first VBOX-003 wake lost the program and changed the boot ID. The
engine could not enable demand paging. The memory controller killed the
fallback copy. Before the restore fix the following attempts remain.

| Record | Left | Reason |
| --- | ---: | --- |
| VBOX-003 | 1 | Failed wake. Preserve the observed sleep, reads and lists |
| VBOX-004 | 2 | A live fork also restores memory |
| VBOX-022 | 2 | The second scheduled update checks continuity of a compatible wake |
| VBOX-021 | 1 | The unit must retain isolation and enforce the guest allocation |
| PYBOX-001, TSBOX-001 | 1 and 2 | Both clients exercise live copies |

Keep the existing host confinement, guest memory size and accounting.
VBOX-006 has exhausted its attempts. It has no new secret checks or changes
to its verdict in this round.

## CLI directory upload

VBOX-012 has one attempt left. At `569dd7058` the SDK, v3, streaming and
edit checks passed. The CLI copy failed before the expected files arrived.
The CLI set a literal pathspec mode that Git's ignore command refuses.
The final attempt fixed CLI path selection and compiled on Linux.
The owner stopped repeats before the CLI directory check ran again.

## Owner's instructions after the wake measurements

On 2026-12-29 the owner initially allowed one more repair and a check
limited to failed parts of affected records. Before any such work began,
the owner excluded automatic sleep, the 4 GiB wake time and other
performance issues and asked to avoid repeat tests. Keep the measured
results. The size decision remains in effect. Continue first-time
functional checks. Do not retry the delayed image control or remeasure
the idle timers and wake times.

## KVM readiness after an update

VBOX-022 reached 1.3.0 on all five machines. A worker advertised itself
as ready, but systemd could not determine the supplementary groups for the
first guest (216/GROUP). The device had group ID 991. The worker lacked
a kvm group entry. The precise cause of that failure was not isolated.

Before this functional repair the following records each have zero
ordinary attempts and the owner's one additional repair available.

| Record | Scope |
| --- | --- |
| VBOX-017 | A host must be able to give its unprivileged engine access to the device before taking work. |
| VBOX-022 | Readiness of the upgraded worker before the first guest. |
| VBOX-024 | A worker without suitable access must stay out of runtime acquisition. |

Limit the change to readiness and an actionable remedy. Keep the existing
guest device permissions and host isolation. Compile the change. The
owner excluded repeat tests, so these results stay on their original
builds. The additional allowance does not turn a failed check into a pass.

## Capacity reports during sandbox preparation

The 1.3.0 runs of VQUO-001 and VUSE-001 each have one ordinary attempt
left before this repair. Both live clusters completed the main scenario.
Their in-process checks and controls waited for an injected machine size
and stopped before the main assertions. No API responses from that wait
were saved. A read of the code found that a sandbox status change can
publish the initial capacity and reserve over a newer report.

Limit the repair to preserving the current machine report when writing
the sandbox field. Leave all eligibility decisions and quota and usage
semantics intact. Compile only. Neither record will be run again.

The change at `cb7325567` updates only the sandbox field in the current
report, in one SQLite statement. The library passed an offline, locked
Linux compile. The code review established that later status writes could
overwrite capacity. No repeat check established that this explains the
two timeouts or confirmed the behavior of the repair at runtime.

## Distinct sandbox engine users

VBOX-021 has zero ordinary attempts and one owner-authorized functional
repair available. Both guests ran with the same non-root host user and
group. The separate namespace and file checks did not expose a peer file.
Scope the repair to the per-guest service identity. Keep the existing
service names, private paths, device restrictions and resource limits.
Preserve existing running machines through daemon upgrades. Compile the
change only and keep the original result. No repeat check.

## Public sandbox events

VBOX-020 has one ordinary attempt left before this repair. The first
check saw 49 committed sandbox events but none of them in the public
cluster event log. The public catalog omits the sandbox types. Keep
the existing access checks, redact private data and preserve old event
names and formats. Align supported filter names in the daemon and the
Python SDK, and describe the public lifecycle events in the API reference.
Compile only. Do not repeat the live check.

## Release workflow on 2026-12-30

PERF-001 has one ordinary attempt left. VBOX-024 has no attempts left,
including the additional host-readiness repair. Both results stand.
The workflow still rejected the exact x86_64 size the owner accepted.
Apply that decision only to packaging the `v1.3.0` Linux amd64 asset.
Carry the workflow's selected Rust toolchain into the external engine
build directory. Keep all other size limits and signature checks.
No product, runtime, rubric, comparison or evidence changes. No build,
publication or repeat check.
