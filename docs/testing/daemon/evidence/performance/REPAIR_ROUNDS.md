# Performance fixture repair rounds

## Nomad Docker workload provisioning

The first hosted wave at `686548a` formed the actual Nomad quorums for PERF-002/003/007/020 and did not bring their Docker tasks to Ready or completed. It recorded CNI discovery warnings and early client RPC permission denials, which did not prevent registration or quorum formation. No task-based comparator samples qualified. Its separate PERF-005 job completed all seven Nomad client-down measurements. [Initial run](https://github.com/nabedra/container-apps/actions/runs/47735394965)

The second wave at `61005d8` installed verified CNI v1.6.2 and confirmed the expected client binaries. The failover shard's pinned Nomad quorum formed and scheduled allocations. The bounded setup witness recorded 30 failed tasks with `Failed Validation`, before the Docker driver could start containers. That rules out a missing allocation as the cause of the timed precondition failure. The nca repeats had min/median/max 3.200783/3.400544/4.000682 s and again missed the absolute failover median. [Follow-up job](https://github.com/nabedra/container-apps/actions/runs/47739241007/job/146366395981)

The final fixture round corrects the JSON job contract. Nomad 1.10.5 declares Docker task labels as a list of string maps. The previous request used a single bare map. This round retains the checksum-verified preflight and the original default Docker group networking used by the first measurement wave. The matched comparators can qualify only if the task and one-attempt/no-pull preconditions hold. [Pinned driver schema](https://github.com/hashicorp/nomad/blob/v1.10.5/drivers/docker/config.go)
