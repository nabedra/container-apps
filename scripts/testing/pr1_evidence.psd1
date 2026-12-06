@{
    Commit = 'd28b8f0871a6d697f6d5a76d6342ab680e98b75c'
    Branch = 'impl/integration'
    Records = @{
        'CON-006' = @{
            Status = 'PASS'
            Evidence = @(
                'The approved contract allows identical conditional applies to succeed at the current revision. Exactly one fresh revision-advancing write may consume a shared expected revision. Retained-key replay precedes the comparison.'
                'A later hosted run on 807ecea failed seed 2, round 798. After the ordered rollback, apply con006-2-798-a with expected revision 858 returned Unavailable and the audit could not find its entry through applied index 1682. The audit pinned the leader for the seed and discarded the structured error detail. The trace left that attempt unresolved. [Failing hosted test](https://github.com/nabedra/container-apps/actions/runs/47692841911/job/146219040610)'
                'The revised checker ran all 50,000 rounds across seeds 0–49 and independently evaluated 100,200 committed deliveries. It resolved ambiguous responses by retrying the identical key and command, then read the current leader after a quorum read and compared definitive replies, retained outcomes, live rows and revision history to the committed log. Fifty dropped successful replies replayed across leader transfer, and fifty unavailable stale attempts were verified absent before their identical retries conflicted without advancing the revision. The complete rerun passed, including seed 2 and a spontaneous no-leader response in seed 11. [Corrected simulation and exact invocation](assets/CON-006/settled-simulation.txt)'
                'The previous implementation evidence includes 50,000 simulated rounds and 100 CLI rounds on three Docker machines. Both apply/apply and apply/rollback races were exercised. [Original simulation log](assets/CON-006/implementation-simulation.txt) · [Live log](assets/CON-006/implementation-live.txt) · [100-round transcript](assets/CON-006/implementation-live-rounds.ndjson)'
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
        'REC-022' = @{
            Status = 'PASS'
            HistoricalStatus = 'UNVERIFIED'
            Evidence = @(
                'The approved contract keeps unresolved times eligible after an outage unless an authenticated cutoff commits against its current fence.'
                'The live run on 807ecea stopped all three Docker voters for 421.512 seconds. Two one-minute crons shared this outage. The cutoff case kept only the latest unresolved tick, the no-cutoff case replayed all eligible ticks, and both recorded the next tick. All 15 rows matched on every voter and the receipt survived retry and read through different voters. [Live run](assets/REC-022/implementation-live.txt) · [Common rows](assets/REC-022/common-occurrences.txt) · [Receipt](assets/REC-022/implementation-receipt.json)'
                'The independent ordinary-only repeat used a fresh three-voter fleet and ran no cutoff command. All seven missed ticks and the next scheduled tick matched across all voters after the 421.281-second complete outage. [Independent live run and command](assets/REC-022/ordinary-live.txt) · [Common rows](assets/REC-022/ordinary-occurrences.txt)'
                'The hosted three-machine, two-client catch-up, recovery-fence and replay profiles exhausted with zero states queued (607,825, 2,578,135 and 58,809 distinct states). Each profile enabled one quorum loss and one leader change. The record_every_missed mutant violated only REC022_CatchUpAtMostOne in eight states with its matched control passing. The future and unfenced cutoff mutants each violated REC022_RecoveryCutoffFenced with their matched control passing. [Hosted Cron](https://github.com/nabedra/container-apps/actions/runs/47691443782/job/146214684886)'
                'The pinned 807ecea seeded run passed all 50 seeds and four outage/cutoff combinations per seed. The suite also checked the stale and future cutoff paths and retry receipts. [Seeded suite log and command](assets/REC-022/implementation-simulation.txt)'
            )
        }
        'COR-110' = @{
            Status = 'PASS'
            HistoricalStatus = 'UNVERIFIED'
            Evidence = @(
                'The three-voter integration passed seeds 0–19 against two real HTTP receivers. It checked exact and empty filters, unread backlog, a failed and an accepted delivery across edits, stable ID replay, omission from the deleted list on every voter, and an in-flight acknowledgement across delete and recreate. The deferred TCP request reached the old route after the edit. [Control and cached-route run](assets/COR-110/cached-route-pair.txt)'
                'The paired cached-worker URL mutation kept the committed claim but used the first authorized route for later grants. The cursor passed the first post-edit range while R2 received zero of the 50 expected events. The unmodified control passed the same test. [Reproduction and patch](../../helpers/correctness/COR-110/README.md)'
                'The supplemental signed edit checked both received bodies against both keys and observed the same event ID under the old and new committed grant positions. The old position could neither obtain a fresh claim nor complete the old one after the edit. The cursor advanced after the current receiver completed. [Signed edit and exact invocation](assets/COR-110/signed-edit.txt)'
                'The hosted WebhookEdit control exhausted and caught send_worker_snapshot on COR110_DeliveryFollowsSubscription. [Hosted WebhookEdit](https://github.com/nabedra/container-apps/actions/runs/47691443782/job/146214684922)'
            )
        }
        'REC-024' = @{
            Status = 'PASS'
            Evidence = @(
                'The approved at-least-once contract applies while the subscription remains active and still matches the event. An inherited completion that settles before dispatch can suppress replay. A still-unread event retries with the stable ID after takeover.'
                'Hosted verification passed the surviving-prefix and overwritten-prefix profiles, witnesses and named resume_from_sent negative controls. [Webhook](https://github.com/nabedra/container-apps/actions/runs/47691443782/job/146214684917) · [WebhookProtocol](https://github.com/nabedra/container-apps/actions/runs/47691443782/job/146214684967)'
                'The earlier test timed out at seed 71 waiting for the old completion on two disks. Pausing all replication replies before releasing HTTP could stall an unrelated in-flight heartbeat and let the term change during test setup. The corrected fixture observes the actual claim term and loses only successful Raft replies covering the exact completion index. It independently checks both logs and the former leader still unread before the kill. The original observation did not establish a delivery failure. [Earlier implementation workflow](https://github.com/nabedra/container-apps/actions/runs/47691988569) · [Corrected implementation workflow](https://github.com/nabedra/container-apps/actions/runs/47693945029)'
                'The corrected local source completed seeds 0–99 in 471.52 s. Fifty inherited completions required no replay and fifty absent completions required the same-ID retry within the bound. All 500 IDs were received in each seed. [Exact invocation, checksums and all seed outcomes](assets/REC-024/implementation-run.txt)'
            )
        }
        'RES-020' = @{
            Status = 'PASS'
            Evidence = @(
                'The logical committed cursor is the first unread sequence, one greater than the persisted last-resolved acknowledgement when representable. Retention uses the minimum over every committed subscription, protects that first unread position and may expire a quiet tail already resolved by every subscription.'
                'The two-subscription trim control exhausted 48,600 states. Its required trim_to_acknowledged_webhook mutant failed RES020_RetainedForAllSubscribers with the control passing. The supplemental retention profile exhausted 402,636 states and checked the unread boundary and quiet tail with matched mutants. [Webhook](https://github.com/nabedra/container-apps/actions/runs/47691443782/job/146214684917) · [WebhookProtocol](https://github.com/nabedra/container-apps/actions/runs/47691443782/job/146214684967)'
                'The local three-voter production-path workload published 10,000 protected IDs in 59.944 seconds. The down receiver returned 503 for 90.006 seconds. It caught up without a missing protected ID. All voter logs matched at a common applied index and the trim floor reached the expected boundary 423 ms after catch-up. The harness asserts the 32-second retained-event bound no later than 10 seconds after catch-up. [Exact invocation and local log](assets/RES-020/implementation-run.txt)'
            )
        }
    }
}
