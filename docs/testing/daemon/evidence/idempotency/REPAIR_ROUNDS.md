# Idempotency repair rounds

| Defect | Round | Change | Outcome |
|---|---:|---|---|
| IDM-004 Keyed job creation or manual cron run reports a fresh ID on replay | 1 | Save the committed nonsecret run ID and job name in the retained response. Older retained data without a recoverable identifier reports unknown outcome on patched ingress. | Product commit `71dfab3`. The final test-only checkpoint `068e9fb` passed all 30 seeds and 12 routes, plus job and cron failover with the original two run IDs. It supersedes the earlier seed-4 digest using coherent authoritative snapshots. The isolated original-ID behavior failed the expected identity assertion. [Fixed results](https://github.com/nabedra/container-apps/actions/runs/47755301667/job/146417179848) [Wrong-ID control](https://github.com/nabedra/container-apps/actions/runs/47755301667/job/146417179312) |
