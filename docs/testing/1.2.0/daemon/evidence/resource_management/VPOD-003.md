# VPOD-003 memory cap, cgroup OOM and burst measurements

The local candidate passed the cgroup-local OOM, recovery, burst and no-cap control checks on 2026-12-12. The candidate was built from base commit `9b8f5b27d9ca80310ed6fdea6bd239395b627466` plus the 1.2.0 workspace changes. Its binary SHA-256 was `353aa9b9c14c9e7f221977aedb93f5b598e1e37ad2cafe1464a3a8c4cc418c03`. The WSL2 kernel was 6.18.58.1 with cgroup v2 and a 3 GiB outer machine limit. Each allocation used a BusyBox image pinned by the fixture-local registry. The helper compiled a static workload that touches 16 MiB per second.

The default app's runtime read and cgroup reported 256 MiB. Three apps at 64 MiB reservation with omitted cap, null cap, and an independent 0.5 CPU maximum read exactly 64 MiB in their cgroups and runtime pods. Each yielded a Docker OOM event and exit 137, a matching NCA failure for the pod, and recovery on the same host in 5.834–6.910 s from launching the memory workload. The job's single attempt yielded the matching OOM diagnostic and exit 137. Each fault left the idle neighbor's container ID and the daemon service intact.

The burst app reserved 64 MiB with a 256 MiB cap. Resident memory stayed above 160 MiB for 31.286 s with zero OOM events. The uncapped control exceeded 128 MiB with zero cgroup OOM events. The five isolated host-pressure trials, including a host OOM and identity-matched recovery after relief, remain open. The local Docker machines share the WSL kernel. The fixture can isolate a container OOM, but inducing host-wide memory exhaustion there could disrupt other workloads. These trials require a disposable host with its own kernel.

```bash
export PYTHONPATH=sdk/python/src PYTHONDONTWRITEBYTECODE=1
helper=docs/testing/1.2.0/daemon/helpers/resource_management/pod_limits.py
python3 "$helper" memory
python3 "$helper" memory-burst
```

- [Kernel, machine headroom, app and job OOM events and reports](assets/VPOD-003/oom.jsonl)
- [Memory burst and uncapped control](assets/VPOD-003/burst.jsonl)
