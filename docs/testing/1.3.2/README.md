# 1.3.2, a controller that is lost during an update

Up to 1.3.1 an update waits forever when a controller is lost for good while it is open.
[VUPD-007](../1.3.1/daemon/evidence/mixed_versions/VUPD-007.md) of 1.3.1 found it. 1.3.2 replaces that controller during the update.

There are two new records, each frozen before anybody who tests had read the fix or run a build of it. `python3 check.py` checks the
freeze and the status. Attempts are in [ATTEMPTS.md](ATTEMPTS.md), and so is why VUPD-008 was frozen a second time.

- [VUPD-008](daemon/rubrics/lost_controllers.csv): a controller is lost at each point of an update, with and without a replacement.
- [VUPD-009](daemon/rubrics/self_update.csv): the update to 1.3.2 as a cluster on 1.3.1 or 1.2.12 gets it.

The helpers of VUPD-006 now take any two versions. Without `FROM` they do what they did for 1.3.1.
