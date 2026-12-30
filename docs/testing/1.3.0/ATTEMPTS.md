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

## The owner's round of 2026-12-30

The owner asked for the partial and failed records to be worked on until they
pass, with at most three attempts each, counted from here. This replaces the
allowances above for these records. Rehearsals of a fixture judged no sentence
and used no attempt. The two blocked records were taken along.

| Record | Attempts used | Result | Product of the counted run |
| --- | ---: | --- | --- |
| VBOX-001 | 2 | PASS. In the first, 4 of 20 starts at once took longer than a second | `791e33558` |
| VBOX-002 | 1 | PASS | `63f97d169` |
| VBOX-003 | 2 | PASS twice. The second repeats the timed wakes on the final build | `b21858253`, `18ad54a4c` |
| VBOX-004 | 1 | PASS | `18ad54a4c` |
| VBOX-006 | 2 | PASS. In the first the fixture's client ended before the search in the fork | `d3c858e34` |
| VBOX-008 | 1 | PASS. It had passed on `e9b95e0fa` before this round | `18ad54a4c` |
| VBOX-009 | 3 | PASS. The first two were rehearsed by a program. In the third a person clicked | `18ad54a4c` |
| VBOX-010 | 3 | PASS. One attempt for each of Linux, Windows and macOS | `0aee66fcc` |
| VBOX-012 | 2 | PASS. The first failed on a wrong control in the check | `0aee66fcc` |
| VBOX-016 | 1 | PASS | `b21858253` |
| VBOX-018 | 1 | PASS | `63f97d169` |
| VBOX-019 | 1 | PASS | `d3c858e34` |
| VBOX-020 | 2 | PASS twice. The second repeats the whole check on the final product | `0aee66fcc`, `18ad54a4c` |
| VBOX-021 | 3 | PASS three times, because the launcher and then the engine changed | `b21858253`, `791e33558`, `18ad54a4c` |
| VBOX-022 | 2 | PASS twice. The second repeats the whole record on the final product | `1c67938a9`, `18ad54a4c` |
| PYBOX-001 | 3 | PASS. The first two missed one granted connection of the fixture | `079262794` |
| TSBOX-001 | 2 | PASS twice. The second also covers the stored options and `restarted_at` | `80b112e71` |

### Defects found and repaired in this round

| Defect | Repair |
| --- | --- |
| A guest with full memory was killed when it wrote to its disk, slept or was forked | #1074: a soft limit where the hard one was, and 256 MiB of room above it |
| An engine could not open KVM where the host's group has no name, or TUN without udev | #1068: device nodes of its own |
| A machine said it was ready although no guest could start there | #1070: it starts one empty VM first and reports why that fails |
| The idle clock counted short bursts of CPU as use | #1067: 5% of a core, averaged over 10 s |
| After every restart of the daemon no sandbox started or woke for about a minute | #1082: the machine reports "ready" again after 1.7 s |
| A fork stopped the original until its disk copy was synced | #1081: only the clone happens inside the pause |
| A redirect could send guest traffic past the gateway and its counters | #1065: no ICMP redirects |
| The first Matplotlib import timed out in a new sandbox | #1063: the font list is part of the default image |
| Twenty starts at once waited in systemd's queue and for the disk | #1084: at most two requests to systemd at a time, no helper program, and the new disk is synced beside the boot |
| A fork's original stood still for seconds while its memory was written | #1089: memory that was never used is left out, and a fork writes past the page cache |
| A wake whose guest never answered left the sandbox `failed` and its files out of reach | #1090: it starts from its disk in the same call |
| A resized sandbox could hang at its wake after heavy writing | #1091: its engine wakes without io_uring |
| A restart of the machine, a dead engine or a wake that failed once left a sandbox `failed` for good | #1093: it is `asleep` with the reason, and the next use starts it |
| The sandbox runtime could not be built for a release any more | #1086: the package pins follow Alpine's revisions, and the kernel builds on processors with AMX |

### Judged and not run again

Repairs that landed after a counted run were read against what that run
observed. #1065 to #1070 and #1074 came before the counted runs of the records
they touch, or do not touch what earlier ones observed. #1081 changes only when
the disk copy is synced, and #1082 only when a machine reports itself again.

#1084 changed how an engine starts. VBOX-001 ran on it, and VBOX-021 ran again.
#1089, #1090, #1091 and #1093 changed saving memory, waking and what a dead engine
leaves behind. VBOX-003, 004, 008, 009, 020, 021 and 022 ran on the product that has them
all, `18ad54a4c`. The others were not repeated:

- **VBOX-001**: the path of a first start is the same after its counted run.
- **VBOX-016**: the code of the deadlines did not change. VBOX-003 covers its wakes and
  VBOX-008 its return from the store.
- **VBOX-002, 006, 010, 012, 018, 019, PYBOX-001 and TSBOX-001**: what they observed
  lies outside the changed code, or a record above covers the changed part.
