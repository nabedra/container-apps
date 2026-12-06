@{
    Commit = '15e0b60c2881e73491b5a976dd953fbdf8e2cfa1'
    Branch = 'impl/integration'
    Records = @{
        'CON-006' = @{
            Status = 'PASS'
            Evidence = @(
                'The approved contract allows identical conditional applies to succeed at the current revision. Exactly one fresh revision-advancing write may consume a shared expected revision. Retained-key replay precedes the comparison.'
                'The local implementation evidence covers 50,000 simulated rounds across 50 seeds and 100 CLI rounds on three Docker machines. Both apply/apply and apply/rollback races were exercised. [Simulation log](assets/CON-006/implementation-simulation.txt) · [Live log](assets/CON-006/implementation-live.txt) · [100-round transcript](assets/CON-006/implementation-live-rounds.ndjson)'
                'All six initial-leader and retention partitions exhausted. Both named CON006 mutants violated the exact property in six states with matched controls. All required positive witnesses reached, including both identical-apply orders, transfer retry and fresh evaluation after expiry. [Hosted Blueprint on 938f21d](https://github.com/nabedra/container-apps/actions/runs/47691923221/job/146216251187)'
            )
        }
        'FT-031' = @{
            Status = 'PASS'
            Evidence = @(
                'Ordinary replay retains a due tick through an ambiguous leader gap. An authenticated replicated operator cutoff is the only recovery mechanism that can supersede an unresolved range.'
                'All three policy profiles exhausted with zero states left, with 49,833, 41,584 and 53,224 distinct states respectively. Each fire_on_exact_tick mutant failed the named FT031_DueOccurrenceEventuallyRecorded property with its control passing. The original latest-due mutant is also caught. [Hosted Cron job on 40b7541](https://github.com/nabedra/container-apps/actions/runs/47691443782/job/146214684886)'
                'The deterministic three-voter harness recorded all 9,000 required occurrences across seeds 0–49 with max virtual lateness 13,750 ms against 20,000 ms. The real OpenRaft loopback test observed one successor record 361 ms after its due time. The seven-minute Docker recovery scenario belongs to REC-022 and is separate. [Implementation evidence and command](FT-031-implementation.md)'
            )
        }
        'REC-024' = @{
            Status = 'UNVERIFIED'
            Missing = 'The real-quorum retained/overwritten acknowledgement replay workload must finish with complete per-seed evidence.'
            Evidence = @(
                'The approved at-least-once contract applies while the subscription remains active and still matches the event. An inherited completion that settles before dispatch can suppress replay. A still-unread event retries with the stable ID after takeover.'
                'Hosted verification passed the surviving-prefix and overwritten-prefix profiles, witnesses and named resume_from_sent negative controls. [Webhook](https://github.com/nabedra/container-apps/actions/runs/47691443782/job/146214684917) · [WebhookProtocol](https://github.com/nabedra/container-apps/actions/runs/47691443782/job/146214684967)'
                'The earlier test completed 70 cases before seed 71 timed out waiting for the old completion on two disks. Pausing all replication replies before releasing HTTP could stall an unrelated in-flight heartbeat and let the term change during test setup. The corrected fixture observes the actual claim term and loses only successful Raft replies covering the exact completion index. It independently checks both logs and the former leader still unread before the kill. The original observation did not establish a delivery failure. [Earlier implementation workflow](https://github.com/nabedra/container-apps/actions/runs/47691988569)'
            )
        }
        'RES-020' = @{
            Status = 'PASS'
            Evidence = @(
                'Retention protects the first unread position of the slowest committed subscription and may expire a quiet tail that every subscription already acknowledged.'
                'The two-subscription trim control exhausted 48,600 states. Its required trim_to_acknowledged_webhook mutant failed RES020_RetainedForAllSubscribers with the control passing. The supplemental retention profile exhausted 402,636 states and checked the unread boundary and quiet tail with matched mutants. [Webhook](https://github.com/nabedra/container-apps/actions/runs/47691443782/job/146214684917) · [WebhookProtocol](https://github.com/nabedra/container-apps/actions/runs/47691443782/job/146214684967)'
                'The local three-voter production-path workload published 10,000 protected IDs in 59.944 seconds. The down receiver returned 503 for 90.006 seconds. It caught up without a missing protected ID. All voter logs matched at a common applied index and the trim floor reached the expected boundary 423 ms after catch-up. The harness asserts the 32-second retained-event bound no later than 10 seconds after catch-up. [Exact invocation and local log](assets/RES-020/implementation-run.txt)'
            )
        }
    }
}
