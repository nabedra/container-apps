# Scalability repair rounds

## Admin latency under 203-node churn

The PR1 history already attempted several changes against elevated request latency. The evidence includes the indexed network-policy feed, idle Raft timer parking, guarded forward-on-leader-change, large view codec offload and private-view snapshot reduction. The last hosted baseline passed the canonical fixed-seed T5 with `4c7b0fb`. These prior interventions count when a follow-up addresses the same bottleneck. A fresh seed, run, review phase or test does not restart the limit. [PR1 benchmark history](../../../../benchmarks.md)

The new four-CPU hosted T5 run against the integrated source `d24d577` placed the fleet in 20.68 s and reported 1.350 s p99 over 486 counted requests, 16 invariant samples and 2.5 s to settlement. It stopped before autoscaling. Six of its fourteen excluded unavailable responses completed before the injected 5.219 s leader kill. The exact SCA-007 fixture differs in its request pacing, real mutation mix and exclusion interval, so its measurements are reported separately. [Canonical T5 job](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621590)

The first rubric workflow failed in runner resource collection because `cpu.max` was absent at the cgroup root. The workflow at `b95da29` records available controller files and continues. This was an evidence runner repair. [Initial run](https://github.com/nabedra/container-apps/actions/runs/47718710009) [Corrected run](https://github.com/nabedra/container-apps/actions/runs/47719689605)

In the timed candidate data, the first two seeds reach 4.874 s and 5.349 s at p99. The second seed includes a successful image update beginning 3.531 s into churn before the planned kill, lasting 5.362 s. Later outliers include both successful and error responses during restarts and open-loop queue buildup. The mismatch is established. Source attribution to leader selection, pooled transport, durable application or another queue remains open.

The matched 1307 diagnostics collect client admission and response-head times, stage-specific queue/leader/apply observations, Raft leader watch transitions, response reason categories and post-window visibility of uniquely identifiable ambiguous mutations. They retain the same 500 requests, node shape, schedule, conservative response counting and 1 s gate. This is diagnostic work without a product repair.
