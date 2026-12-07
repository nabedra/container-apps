# Idempotency repair rounds

| Defect | Round | Change | Outcome |
|---|---:|---|---|
| IDM-004 Keyed job creation or manual cron run reports a fresh ID on replay | 1 | Save the committed nonsecret run ID and job name in the retained response. Older retained data without a recoverable identifier reports unknown outcome on patched ingress. | Commit `71dfab3`. Concurrent job and cron replay through a leader change passed on `e345f35`. The expanded fixture stopped at seed 4 on one unattributed state sample. The earlier missing-ID control encountered a fixture setup failure. [Hosted results](https://github.com/nabedra/container-apps/actions/runs/47747364191/job/146392145532) |
