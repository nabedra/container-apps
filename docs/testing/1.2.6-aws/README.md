# AWS helpers of 1.2.6: records

The design is [plans/aws-helpers.md](../../../plans/aws-helpers.md). The five records are frozen since 2026-12-24, before the work started. The rest of 1.2.6 has its own folder, [1.2.6](../1.2.6/).

| Record | What it asks |
|---|---|
| VAWS-001 | Do machines come and go on real AWS, as configured? |
| VAWS-002 | Is a refusal told, and does it cost nothing? |
| VAWS-003 | Are disks made, moved, grown and deleted without losing data? |
| VAWS-004 | Does the helper update with the cluster? |
| VAWS-005 | Can somebody add their own logic, or replace one half? |

Rows: [aws.csv](daemon/rubrics/aws.csv). Hash: [RUBRIC-FREEZE.sha256](RUBRIC-FREEZE.sha256). Verdicts: [STATUS.md](daemon/STATUS.md). How a row is read where it leaves something open: [READINGS.md](READINGS.md).
