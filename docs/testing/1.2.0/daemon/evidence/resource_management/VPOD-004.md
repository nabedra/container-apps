# VPOD-004 autoscaling and metering

**PASS.** The `1.2.0` candidate ran locally on three voting controllers in WSL. The checkout baseline is `9b8f5b27d9ca80310ed6fdea6bd239395b627466`. The candidate source fingerprint and local build are recorded with the logs. The fixture used controlled container statistics and clocks with production APIs, scheduler, worker reconciliation, metering and Raft replication.

- A 0.4-core sample against 0.5 reserved and 2 maximum gave 80% utilization and the 70% CPU policy committed two replicas. A separate 384 MiB sample against 512 MiB reserved and 1 GiB maximum gave 75% and committed two under the 70% memory policy. Both zero-minimum policies were rejected at `scale.min`. An external total sample woke a separate app from zero.
- All 20 seeds matched the independent target and cooldown oracle at each of 40 committed scale changes. Identical deploys and a leader change from controller 0 in term 2 to controller 2 in term 3 retained the counts and the 10:00:05 UTC change time. The counts remained unchanged at 10:01:04.999 UTC, and the downscale committed at 10:01:05 UTC within two evaluation intervals. An identical suspended-app deploy preserved the target of two and zero ready pods. An explicit start restored two ready pods.
- The app and one manual job attempt accrued zero usage during the 30 s unplaced interval. Each was placed at 11:00:30 UTC, showed time reserved before readiness or job start at 11:00:45, retained its reservation while terminating, and released at 11:02:30. Each first closed worker checkpoint carried 120,000 pod-ms, 60,000 reserved core-ms and 61,440,000 reserved MiB-ms. The 90 s active sample interval yielded 36,000 used core-ms and 34,560,000 used MiB-ms. The per-run usage and grouped job row agreed.
- At USD 60 per core-hour and USD 120 per GiB-hour, the recorded reserved CPU charge was USD 1.00 and the memory charge was USD 2.00 for each workload. The independent conversion from 60,000 core-ms and 61,440,000 MiB-ms yielded the same USD 3.00 total.
- The isolated cap-substitution control held the CPU policy at one replica when the reservation oracle required two. It reported 240,000 reserved core-ms and 122,880,000 reserved MiB-ms and charged USD 8.00 per workload. Both usage rows still carried 36,000 actual core-ms and 34,560,000 actual MiB-ms. Both baseline tests failed their behavioral assertions in the control run.

- [Reproduction commands](../../helpers/resource_management/VPOD-004/README.md)
- [Seed inputs, pod reads, deploys and committed scale histories](assets/VPOD-004/autoscaling.log)
- [Placement, sample, release, first closed checkpoint and cost histories](assets/VPOD-004/metering.log)
- [Cap-substitution control run](assets/VPOD-004/cap-control.log)
- [Build and environment provenance](assets/VPOD-004/provenance.txt)
