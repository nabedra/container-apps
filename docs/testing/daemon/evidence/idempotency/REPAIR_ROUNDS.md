# Idempotency repair rounds

| Defect | Round | Change | Outcome |
|---|---:|---|---|
| IDM-004 Keyed job creation or manual cron run reports a fresh ID on replay | 1 | Save the committed nonsecret run ID and job name in the retained response. Older retained data without a recoverable identifier reports unknown outcome on patched ingress. | Commit `71dfab3`. Hosted three-voter concurrent replay and leadership-change fixture with a missing-ID control. Results pending. [Hosted acceptance](https://github.com/nabedra/container-apps/actions/runs/47743205931/job/146378982374) |
