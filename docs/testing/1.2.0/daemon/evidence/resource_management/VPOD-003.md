# VPOD-003 memory cap, cgroup OOM, burst and host-pressure measurements

Both parts of the record were run on the 1.2.0 release candidate on 2026-12-13. The binary is the pinned Linux x86-64 release build `nca 1.2.0`, SHA-256 `1170c46df4c6724979154f4522f9a6384de7c53dc5f516784ac677060cb84153` (the `nca-1.2.0` named in `CANDIDATE.md`). The source is `release/1.2.0` at `2e95890a`. The helper runs record `git rev-parse HEAD` of the evidence branch (`d00e637b`, one commit of helpers and results on top of `2e95890a`), which is why the fixture line of the raw files shows that value. No product code was changed or built.

The criteria's local part used the Docker fixture and the existing helper. The host-pressure part could not be run there, because the Docker machines share the WSL kernel and a host-wide OOM would hit every other workload on the laptop. It ran in a disposable KVM virtual machine with its own kernel. The earlier build's observations of the local part (2026-12-12, binary `353aa9b9...`) are replaced by this rerun; the old raw files are in the git history.

## Part 1: cgroup-local limits, OOM, burst and control (Docker fixture)

Fixture: `LIVE_PREFIX=nca-p203`, `LIVE_SUBNET_PREFIX=172.31.205`, four machines m1, m2, m4 (voting controllers) and m3, enrolled with the candidate. WSL2 kernel 6.18.58.1-microsoft-standard-WSL2, cgroup v2, each machine container limited to 3 GiB (machine cgroup `memory.max` 3221225472, `memory.current` about 0.3 GB at start, 2 CPUs). Each allocation runs the pinned BusyBox image; the helper compiles a static workload that touches 16 MiB per second. One run of each mode, both passed on the first run; the fixture was cleaned afterwards.

| Clause | Observed |
|---|---|
| Default 256 MiB cap | The default app's runtime read (`max_memory`) and its cgroup `memory.max` both read 268435456 bytes (256 MiB). |
| Exact 64 MiB limits, omitted cap, null cap, independent CPU maximum | Apps with 64 MiB reserved and the cap omitted, `max_memory: null`, and `max_cpu: 0.5` all read exactly 67108864 bytes in the cgroup before the workload and in the runtime pod (`reserved_memory` and `max_memory`). The independent-CPU pod showed `max_cpu` 0.5 against 0.05 for the others, so the CPU maximum did not change the memory cap. |
| Cgroup-local OOM within 30 s, marker, exit 137 | The Docker `oom` event came 3.12 to 4.59 s after the workload started (limit 30 s), followed by a `die` event with `exitCode` 137, in all three app cases and the job. |
| Failure report matching the marker within 10 s, replacement on the same host within backoff plus 10 s | The pod listing showed `failed`, `container exited with code 137 (OOM-killed: out of memory)` 1.42, 0.48 and 3.46 s after the `oom` event (omitted, null, independent CPU). The replacement was ready on m1 again 2.02, 1.31 and 3.76 s after the `oom` event (5.91, 5.89 and 6.88 s after the workload began), against a limit of 1 s backoff plus 10 s. Docker showed the replacement `start` 1.4 to 3.3 s after the `die`. |
| Job, single attempt | The manual job with `retries: 0` ended `failed` with the reason `container exited with code 137 (OOM-killed: out of memory)`, `exit_code` 137 and exactly one attempt. The report came 0.42 s after the `oom` event. |
| Idle neighbor and daemon survive | After every fault the neighbor app's container ID was unchanged (`538978f7591d`) and `systemctl is-active nca` read `active` on m1. The helper asserts both and finished without a failure. |
| 160 MiB for 30 s with 64 MiB reserved and 256 MiB cap | `memory.current` read 164.8 to 166.1 MiB in each of ten samples over 31.18 s, `memory.max` 268435456, `oom` 0 in `memory.events`. The pod read reserved 64 MiB, cap 256 MiB. |
| Control: no cap, usage above 128 MiB | A plain `docker run` container with no `--memory` read `memory.max` `max` and 131.8 MiB resident (bound 128 MiB), with `oom` 0 and `oom_kill` 0. |

The helper stops its clock right after copying the allocator, so the times above come from `cgroup_oom_timing.py`, which re-expresses the Docker event times against the same origin.

```bash
export NCA_BIN=$HOME/nca120p/bin/nca-1.2.0 LIVE_PREFIX=nca-p203 LIVE_SUBNET_PREFIX=172.31.205
export PYTHONPATH=sdk/python/src PYTHONDONTWRITEBYTECODE=1
bash docs/testing/1.2.0/daemon/helpers/shared/live.sh prepare && bash docs/testing/1.2.0/daemon/helpers/shared/live.sh enroll
helper=docs/testing/1.2.0/daemon/helpers/resource_management/pod_limits.py
python3 "$helper" memory > oom.jsonl
python3 "$helper" memory-burst > burst.jsonl
python3 docs/testing/1.2.0/daemon/helpers/resource_management/VPOD-003/cgroup_oom_timing.py oom.jsonl burst.jsonl > cgroup-oom-timing.json
bash docs/testing/1.2.0/daemon/helpers/shared/live.sh clean
```

## Part 2: five host-pressure trials in a KVM guest

Guest: Ubuntu 24.04 cloud image booted with QEMU 10.2.1 and KVM through `scripts/live/vm/vm.sh` (REC-020's virtual machine, unchanged), 2 vCPUs, 2063192064 bytes of RAM (1967 MiB), no swap (`swapon --show` empty, `overcommit_memory` 0), 6 GB qcow2 disk. Kernel `6.8.0-147-generic`, cgroup v2 (`cgroup2fs`, controllers cpuset cpu io memory hugetlb pids rdma misc, all in `subtree_control`), Docker 29.1.3 with the systemd cgroup driver, containerd 2.2.1, runc 1.3.4. The guest ran the candidate directly as its host daemon: `nca install` then `nca init` on the guest, a one-machine cluster (machine allocatable memory 1423161549 bytes of 2063192064, 1.75 of 2 CPUs). The workload images (registry, BusyBox, Caddy, CoreDNS) were loaded with `docker save | docker load` from the WSL engine; the pressure image (BusyBox plus `touch_pressure.c`) was built in the guest and served from a registry container on 127.0.0.1:5000. The SDK ran in the guest from the repository source. The virtual machine, its disk and the downloaded image were deleted afterwards.

Each trial deployed three apps under a trial-specific name and removed them before the next one:

- `burst-a` and `burst-b`: 64 MiB reserved, 1024 MiB hard cap, a workload that grows by 16 MiB per second to 900 MiB when told to.
- `steady`: 256 MiB reserved, 512 MiB hard cap, held at 192 MiB, below its reservation.

The steady pod went first and held for 15 s, then both bursting pods began growing together. The sum of the three pods' use exceeds the guest's memory while each stays under its own cap, so the kernel's global OOM killer acts. After the last kernel kill the driver waited until no new kill came for 12 s, then released the pressure by telling every container's workload to free its memory (`touch /tmp/release`) and watched until each app had a ready current allocation. The go signal is a file inside the container, so a container that the daemon restarts in place keeps it and grows again at 16 MiB per second until it is told to release (a brand-new container would start idle). The driver also recorded, every 0.5 s, `memory.current`, `memory.peak` and `memory.events` of each pod's cgroup, the pod listing every 0.25 s, and the Docker events.

Reclaim protection the daemon applied (identical in all five trials, read from each pod's cgroup before pressure and from `docker inspect`):

| Pod | `memory.low` | `memory.min` | `memory.high` | `memory.max` | `memory.swap.max` | `memory.oom.group` | Docker `OomScoreAdj` | kernel `oom_score_adj` |
|---|---:|---:|---|---:|---:|---:|---:|---:|
| burst-a, burst-b | 67108864 (64 MiB) | 0 | max | 1073741824 | 0 | 0 | 968 | 968 |
| steady | 268435456 (256 MiB) | 0 | max | 536870912 | 0 | 0 | 870 | 870 |

The daemon set `MemoryReservation` (which is `memory.low`), `Memory` and `MemorySwap` (the hard limit, no swap) and `OomScoreAdj`. It set no `memory.min` and no `memory.oom.group`. The parent `system.slice` had `memory.low` 0 and `memory.min` 0, so the pods' `memory.low` protection did not extend up the tree. The `low` counter in each pod's `memory.events` stayed 0, and `high` and `max` stayed 0: the protection was never used and no pod reached its own cap.

| Trial | MemAvailable at start (MiB) | Kernel victim | Victim anon-rss at kill (MiB) | Peak `memory.current` a / b / steady (MiB) | Docker `oom` event after kernel kill (s) | Failure report after kernel kill (s) | Restart `start` after kill (s) | Pod ready again after kill (s) | Pressure released after kill (s) |
|---|---:|---|---:|---|---:|---:|---:|---:|---:|
| 1 | 1445 | burst-a | 698.5 | 674 / 803 / 195 | -0.02 | 7.24 | 8.97 | 10.31 | 12.6 |
| 2 | 1476 | burst-b | 688.0 | 884 / 670 / 194 | -0.07 | 5.83 | 6.37 | 7.65 | 12.0 |
| 3 | 1471 | burst-a | 688.0 | 674 / 869 / 194 | 0.13 | 5.50 | 5.77 | 7.04 | 12.2 |
| 4 | 1466 | burst-a | 688.0 | 674 / 866 / 194 | 0.40 | 5.62 | 6.06 | 7.19 | 12.5 |
| 5 | 1436 | burst-a | 690.0 | 674 / 866 / 196 | 0.55 | 5.97 | 6.42 | 7.62 | 13.0 |

What each trial showed:

- **Host OOM.** Every trial had exactly one kernel OOM kill, always global: `oom-kill:constraint=CONSTRAINT_NONE,...,global_oom,task_memcg=/system.slice/docker-<id>.scope,task=touch-pressure`, followed by `Out of memory: Killed process <pid> (touch-pressure) ... oom_score_adj:968`. There was no `Memory cgroup out of memory` line in the guest's log. Five host OOMs in five trials. The kernel invoked the killer from the driver's `python3` process in each case. The victims' anon-rss at the kill was 688 to 698.5 MiB, and the largest `memory.current` of any pod in any trial was 884 MiB, so each pod stayed below its own hard cap (1024 MiB for the bursting pods, 512 MiB for steady; the steady pod stayed below its 256 MiB reservation as well).
- **Victim order.** The kernel picked a bursting pod each time (burst-a in four trials, burst-b in one), and never the in-reservation pod, in line with the `OomScoreAdj` values. Any order is accepted by the criteria.
- **Which pod the killed process belonged to.** The kernel line names the container's cgroup `docker-<64-hex>.scope`. The Docker `nca.alloc` and `nca.allocated_at` labels of that container give the pod, for instance container `df8e496a...` is pod `p003t1-burst-a:0:42`. The kill's `oom` and `die` (exit code 137) Docker events carry the same container.
- **Matching failure report for each kernel-reported pod OOM.** For all five kills the daemon's pod listing showed the same pod id as `failed` with `container exited with code 137 (OOM-killed: out of memory)`, 5.50 to 7.24 s after the kernel's kill line (4.3 to 5.2 s after the container's `die` event, which came 0.7 to 2.0 s after the kernel line; in the idle-fixture cases of Part 1 the report followed the `die` by 0.2 to 3.2 s). Five kernel kills, five matching reports, none missing.
- **Recovery within backoff plus 10 s.** The daemon restarted the killed container in place (same pod id and container id, a Docker `start` 5.8 to 9.0 s after the kernel line), and the listing showed it ready 7.04 to 10.31 s after the kernel line. That is inside the 11 s allowed (the daemon's start backoff is 1 s, `daemon/src/lib.rs`) even if counted from the kill instead of from the release of pressure. The survivors were still holding about 700 to 880 MiB when this happened, so recovery came with the pressure still on; it was not waited for. The pressure was released 12.0 to 13.0 s after the kill, and every app already had a ready current allocation at that moment, so the time from release to ready is 0 s for all three apps in all five trials. The surviving pods were never restarted: they had no Docker `oom` or `die` event before teardown. The restarted pod had begun growing again (48 to 97 MiB at the release), and within 2.3 to 3.3 s of the release every pod's `memory.current` had fallen from 786-851 MiB (the surviving burster) and 193 MiB (steady) to between 0 and 129 MiB.
- **Daemon and Docker.** Neither was killed by the host OOM: `systemctl is-active docker nca` read `active` after every trial and the admin API answered throughout. The `api_down` entries in the raw results are the driver's own pod-listing requests for an app removed in the previous trial's teardown (`not_found`), not outages. The "once reachable" allowance was therefore not needed.

Kernel kill lines (full dumps are in `dmesg.log.gz`, 5 `Out of memory` lines, 0 `Memory cgroup out of memory`):

```
2026-12-13T11:11:15,816827+00:00 Out of memory: Killed process 15432 (touch-pressure) total-vm:721960kB, anon-rss:715264kB, ... oom_score_adj:968
2026-12-13T11:12:52,394615+00:00 Out of memory: Killed process 16775 (touch-pressure) total-vm:705576kB, anon-rss:704512kB, ... oom_score_adj:968
2026-12-13T11:14:24,547305+00:00 Out of memory: Killed process 17737 (touch-pressure) total-vm:705576kB, anon-rss:704384kB, ... oom_score_adj:968
2026-12-13T11:15:57,278469+00:00 Out of memory: Killed process 18655 (touch-pressure) total-vm:705576kB, anon-rss:704512kB, ... oom_score_adj:968
2026-12-13T11:17:28,571068+00:00 Out of memory: Killed process 19476 (touch-pressure) total-vm:721960kB, anon-rss:706432kB, ... oom_score_adj:968
```

Limits of what was observed:

- One kill per trial. After the victim died, the survivors' use fitted in the guest, so no second pod was killed and the in-reservation pod was never a victim. The kill came 48 to 67 s after the bursting pods were told to grow, before they reached their 900 MiB targets.
- The inspect taken at the `oom` event read `OOMKilled: true`; the exit code 137 comes from the `die` event and from the daemon's report. The helper did not re-inspect the container after its `die`.
- The guest is a one-machine cluster with the daemon on the guest itself; it did not run the fixture's machine containers. The wall clock of the guest was a few seconds ahead of the WSL host's; every duration above is taken inside the guest.
- The first launch of the driver failed in its environment capture (a `ps` format specifier that does not exist) before any app was deployed. The format was replaced by reading `/proc` and the whole run was started again; no trial had run before. Its leftover partial copy in the results directory was overwritten by the second run's collection.

```bash
export NCA_BIN=$HOME/nca120p/bin/nca-1.2.0
vmh=docs/testing/1.2.0/daemon/helpers/resource_management/VPOD-003/host_pressure_vm.sh
export VM_DIR=$HOME/nca120p/vm-vpod003 VM_SSH_PORT=22203 VM_CPUS=2 VM_MEM_MB=2048 VM_DISK=6G
bash "$vmh" create && bash "$vmh" provision && bash "$vmh" run 5 && bash "$vmh" destroy
python3 docs/testing/1.2.0/daemon/helpers/resource_management/VPOD-003/analyse_host_pressure.py \
  docs/testing/1.2.0/daemon/evidence/resource_management/assets/VPOD-003/host-pressure > summary.json
```

## Files

- [pod_limits.py](../../helpers/resource_management/pod_limits.py) and [touch_memory.c](../../helpers/resource_management/touch_memory.c): the local part, run unchanged.
- [VPOD-003 helpers](../../helpers/resource_management/VPOD-003/): `host_pressure_vm.sh` (guest create, provision, run, destroy), `host_pressure.py` (the driver that runs in the guest), `touch_pressure.c`, `analyse_host_pressure.py`, `cgroup_oom_timing.py`.
- [Kernel, machine headroom, app and job OOM events and reports](assets/VPOD-003/oom.jsonl)
- [Memory burst and uncapped control](assets/VPOD-003/burst.jsonl)
- [Docker event timing of the cgroup-local cases](assets/VPOD-003/cgroup-oom-timing.json)
- [Host-pressure results](assets/VPOD-003/host-pressure/): `trials.jsonl` (environment, settings, results per trial), `summary.json` (per-trial timeline), `pods.json` (every pod state change with times), `docker-events.json`, `kernel-oom-kills.json`, `samples.jsonl.gz` (cgroup samples), `dmesg.log.gz` and `kernel-journal.log.gz` (guest kernel log), `nca-journal.log.gz`, `docker-journal.log.gz`, `guest.txt`, `driver.log`.
