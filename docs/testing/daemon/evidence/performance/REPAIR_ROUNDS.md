# Performance fixture repair rounds

## Nomad Docker workload provisioning

The first hosted wave at `686548a` formed the actual Nomad quorums for PERF-002/003/007/020 and did not bring their Docker tasks to Ready or completed. It recorded CNI discovery warnings and early client RPC permission denials, which did not prevent registration or quorum formation. No task-based comparator samples qualified. Its separate PERF-005 job completed all seven Nomad client-down measurements. [Initial run](https://github.com/nabedra/container-apps/actions/runs/47735394965)

The second wave at `61005d8` installed verified CNI v1.6.2 and confirmed the expected client binaries. The failover shard's pinned Nomad quorum formed and scheduled allocations. The bounded setup witness recorded 30 failed tasks with `Failed Validation`, before the Docker driver could start containers. That rules out a missing allocation as the cause of the timed precondition failure. The nca repeats had min/median/max 3.200783/3.400544/4.000682 s and again missed the absolute failover median. [Follow-up job](https://github.com/nabedra/container-apps/actions/runs/47739241007/job/146366395981)

The final fixture round corrects the JSON job contract. Nomad 1.10.5 declares Docker task labels as a list of string maps. The previous request used a single bare map. This round retains the checksum-verified preflight and the original default Docker group networking used by the first measurement wave. The matched comparators can qualify only if the task and one-attempt/no-pull preconditions hold. [Pinned driver schema](https://github.com/hashicorp/nomad/blob/v1.10.5/drivers/docker/config.go)

| Record | Terminal result at `45a2a4a` |
| --- | --- |
| PERF-002 | Nomad completed all 300 samples with 20 task helpers. Nomad p95 RSS was 1,483,184 KiB and one-core CPU 1.44739%. The paired nca standby measured 56,268 KiB and 0.38398%. The product role differs from the required plain member. [Member pair](https://github.com/nabedra/container-apps/actions/runs/47740458892/job/146370225544) |
| PERF-003 | Nomad ran the cached workloads, but its leader journal showed a leadership change in the measured window. The nca absolute window had 62,824 KiB p95 RSS and 0.83603% of one core. No Nomad leader ratio qualified. [Leader pair](https://github.com/nabedra/container-apps/actions/runs/47740458892/job/146370225602) |
| PERF-007 | Nca measured 3.201086/3.399255/3.500772 s min/median/max. Nomad measured 2.399820/3.032567/3.289276 s. The ratio 1.120917× met 1.5×, and nca missed the 3 s absolute median. [Failover pair](https://github.com/nabedra/container-apps/actions/runs/47740458892/job/146370225584) |
| PERF-020 | Zero pulls and 200 measured successful single attempts per product. Min/p50/p99/max were 1.145645/1.604873/1.856330/1.934035 s for nca and 0.169605/0.193175/0.728263/0.942373 s for Nomad. Nca missed the 1.5 s p50 gate and the 1.5× p99 ratio at 2.548983×. [Job pair](https://github.com/nabedra/container-apps/actions/runs/47740458892/job/146370225342) |

The Nomad fixture campaign is closed after three rounds. PERF-003 retains the invalidated leadership window as evidence of its qualifying precondition. PERF-007 and PERF-020 retain the measured product misses.
