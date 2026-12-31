# 1.3.1, the update from 1.2.12

1.3.0 was never published, so a cluster that runs today goes from 1.2.12 straight to 1.3.1. No earlier record covers that step:
[VBOX-022](../1.3.0/daemon/evidence/sandboxes/VBOX-022.md) went from 1.2.12 to 1.3.0, and
[VUPD-001](../1.3.0/daemon/evidence/self_update/VUPD-001.md) from 1.3.0 to a copy of itself.

There are two new records, each frozen before its first run. `python3 check.py` checks the freeze and the status. Attempts are in
[ATTEMPTS.md](ATTEMPTS.md).

- [VUPD-006](daemon/rubrics/self_update.csv): the update as a customer gets it, by the cluster's own daily check. 1.3.1 is to be
  published only if it passes.
- [VUPD-007](daemon/rubrics/mixed_versions.csv): what can go wrong on the way, such as an old controller that leads again.

The records of the new rules for updates that fail are in [1.3.0-rollouts](../1.3.0-rollouts/README.md).
