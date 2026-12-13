# VDEP-001 bootstrap and failover

The WSL Docker fixture enrolled three voting Debian controllers and one worker with the local `1.2.0` candidate based on `9b8f5b2`, binary SHA-256 `466ea21743af236a1ee13aad8e46bb7ce06692f65268eb3aff90439f4f2fde10`. The first controller enrolled the second, and the second enrolled the worker and third controller. All three controllers reported the same cluster ID and three voter IDs. The worker's local status agreed on the cluster ID and reported its nonvoting role.

Each controller returned `410 incompatible_api` to a v2 path and a v3 request specifying API version 2, both over TLS and on its local Unix socket. The status was identical before and after the probes on each listener. Stopping leader `m1` allowed a new leader to take over and a fixed CLI call through `m2` to commit a deployment. The restarted controller read that app in 3.45 seconds. All three preserved the recorded ID and voter membership.

The unused correct invites succeeded during setup. Expired, wrong-role and replayed invites, a 1.1 peer and remaining-use checks are still required.

- [Fixture and enrollment](../../helpers/shared/live.sh)
- [Socket and failover reproducer](../../helpers/coordination/VDEP-001/failover.sh)
- [TLS version probes](../../helpers/coordination/VDEP-001/versions.py)
- [Raw results](assets/VDEP-001/bootstrap.txt)
