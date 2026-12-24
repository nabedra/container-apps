# VFAST-001 and VSTART-001, second run: what is expected, fixed before it

Everything in [../EXPECTED.md](../EXPECTED.md) (VFAST-001) and in
[VSTART-001's final round](../../../../../1.2.4/daemon/helpers/VSTART-001/final/EXPECTED.md) holds: the builds,
the fixture, the repetitions, the counts, the statistics, the bounds and the controls. This file holds only what
differs. It is the one rerun the rules allow and the first used attempt of VFAST-001; there is no further run.

## Changes

`common.py`, `part1.py`, `part2.py` and `driver.sh` here are changed copies; `quiet_wait.py` is new.
`measure.py`, VSTART-001's `run.sh` and `cluster.sh` are run unchanged.

1. **One harness fault.** A machine's own network namespace (the one of its PID 1) and those of the cluster's two
   ingress containers are no sandbox of an app. Exactly those are excluded, and printed.
2. **A quiet laptop.** Before the first cluster and before every counted part: two minutes in a row, sampled every
   5 s, with the 1-minute load below 4, no compiler or model checker and no container of others above 0.2 of a
   core. At most 120 minutes before the first cluster, 30 before each counted part; then the run goes on. Before
   the warm-ups and before the clusters of the controls the committed waits (load below 8) stay.
3. **More written down, nothing judged differently**: `nca`'s journal of the three machines (collected by the
   committed `run.sh`; checked here for suppressed lines), a 5 s record of load, compilers, containers of others
   and running processes, send and Ready times of every sample, the wall times of part (2)'s counted part.
4. Names: output, work directory and done file are `f-st2`'s.

## Readings, fixed before the run

1. **The flagged namespace is not the one the correction names.** The task's text: the sentence "flagged a
   machine's own network namespace in 25 of 75 observations", and "Exclude exactly those". The first run's data
   (`inventory.json.gz`): every flag is namespace `4026531833` with 0 processes, which is the network namespace of
   the laptop (the WSL host, the same inode as its `/proc/self/ns/net`), seen from inside a machine; the machines'
   own are others (`4026537299`, `4026537406`, `4026537513`), and both ingress containers use host networking, so
   theirs is their machine's own. The ordered exclusion therefore removes none of the earlier flags. Checked: the
   exclusion exactly as ordered. Printed beside it, not excluded: how many repetitions are flagged by anything
   other than the laptop's own namespace with 0 processes. Which of the two counts decides is the orchestrator's.
2. **Compiler or model checker**: a process that `pgrep -af 'rustc|cargo|sccache|java|tlc'` shows and whose
   program is one of those. A shell or a lock waiter that only names one in its arguments is none. An `sccache`
   server without a job (idle on this laptop for the whole day, so the sentence read literally never holds) is
   none; its jobs have arguments and `rustc` children.
3. **Container not mine**: any running container whose name does not begin with `nca-ts-`; 0.2 of a core is 20 %
   of `docker stats --no-stream` in the waits, and 0.2 cores of its cgroup's CPU time between two samples during a
   counted part.
4. **Disturbed**: a counted part during which a 5 s sample shows a compiler or model checker, or a 1-minute load
   above 8. A disturbed part is neither stopped nor repeated.

A trial of part a (1 warm-up, 2 repetitions of each part, `TRIAL=1`) may follow this commit to see that the
changed harness works. Its numbers are not evidence and nothing here changes because of them.
