# PERF-005 — Crash suspicion time versus Nomad and Swarm

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: On the baseline, SWIM suspicion is a local observation. The leader later commits loss through the reachability path. The earlier product has a name for `machine.suspected`, with no committed emitter. The lifecycle event repair and its verification belong to COR-105. [SWIM](../../../../../daemon/src/swim/mod.rs) · [Reachability](../../../../../daemon/src/reconciler/mod.rs)
- Verification: T2 reports a simulated 2,000-member death and checks suspicion on a real in-process member. Live step 7 kills a container without recording suspicion arrival latency. [Fault baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621397) [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: Plain-member host kill to committed suspicion median ≤3 s, max ≤5 s and ≤0.5x each comparator median.
- Hosted diagnostics watch both event types after actual VM-container kills. The stock five-node deployment holds two standbys; the seven-node deployment holds the required two plain members in addition to two standbys. Loss is recorded at its own boundary. A missing suspicion produces a bounded timeout. Nomad and Swarm remain outstanding. [Hosted measurements](https://github.com/nabedra/container-apps/actions/runs/47729180297)
- Outstanding: Five-node plain-member precondition, the committed suspicion path covered by COR-105, and matched Nomad/Swarm detection runs.
- Baseline diagnostic: Neither of seven measured kills produced `machine.suspected` within the 90 s watch window in either topology. All seven standby losses arrived in 59.721–64.699 s (median 63.684 s). All seven plain-member losses arrived in 60.750–67.779 s (median 63.769 s). These loss times do not time the required suspicion event. [Five nodes](https://github.com/nabedra/container-apps/actions/runs/47729180297/job/146334349882) · [Seven nodes](https://github.com/nabedra/container-apps/actions/runs/47729180297/job/146334349895)
- Independent pinned Swarm measured seven real `docker kill` events after warm-up on three managers and two workers. All managers saw all five Ready before each kill. The measured `docker node ls` Down times were 13.309194/13.780332/15.965375 s min/median/max with Debian Engine package `26.1.5+dfsg1-9+deb13u1+b1`. This gives the Swarm comparator half-median of 6.890166 s. The nca role topology and committed-suspicion dependencies prevented a matched run. [Pinned Swarm](https://github.com/nabedra/container-apps/actions/runs/47736470472/job/146357577791) [Package version](https://packages.debian.org/en/stable/docker.io)
