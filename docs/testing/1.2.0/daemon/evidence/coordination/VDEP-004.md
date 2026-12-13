# VDEP-004 deployment replay and no-op redeploy

The WSL Docker fixture ran three voting controllers and one worker on executable SHA-256 `466ea21743af236a1ee13aad8e46bb7ce06692f65268eb3aff90439f4f2fde10`. In 20 schedules with seeds 147233–147252, a direct TLS caller sent a reviewed commit and closed the connection after observing its durable receipt, without reading the reply. Ten schedules stopped the leader, waited for a different voter to lead and retried through a surviving follower. The other ten retried through a different controller with the same leader.

Each authorized replay matched the stored receipt and left one revision and one rollout generation for that write. All three voters held the same deployment row after the old leader returned and the pod reached Ready. Submitting the stale review without the original key failed in every schedule. Changing the body under the original key also failed in every schedule. The trace records all request IDs, receipt IDs, receipt hashes, revisions and generations.

A separate app autoscaled from one to two Ready replicas and recorded a cooldown timestamp. A direct redeploy with reversed routes and explicit caps equal to the reservations preserved the revision, generation, live activation, runtime override, and cooldown timestamp. Repeating while stopped preserved those fields and the stopped state. Changing the tag before these redeploys produced zero new tag reads and retained the first digest. One explicit refresh made one tag read and installed the second digest. Rollback restored the first digest without a tag read. Stale conditional rollback and removal each returned `409 conflict`.

- [Reproducer](../../helpers/coordination/VDEP-004/replay.py)
- [Raw results](assets/VDEP-004/replay.jsonl)

```bash
export LIVE_PREFIX=nca-v3batch LIVE_SUBNET_PREFIX=172.31.237
suite=docs/testing/1.2.0/daemon
export PYTHONPATH=sdk/python/src:$suite/helpers/coordination
python3 "$suite/helpers/coordination/VDEP-004/replay.py"
```

## Optimized release recheck

The recheck used the three-voter `nca-v3check` fixture and executable SHA-256 `7c75af816c239c22127b5213ba7006b7341cfef84fa2ddc3134ceee050836acb`.

All 20 dropped-reply schedules passed, including 10 leader replacements. Each retry returned the original receipt with one new revision and one rollout generation. All voters held the same deployment row after the old leader returned and the rollout reached Ready. Every changed-body and stale-preview control returned `409`.

The equivalent direct deploy preserved revision 479, generation 1, the runtime override and cooldown, and the Ready or stopped state. It retained the original digest with zero tag reads after the tag had moved. Explicit refresh read the tag once and installed the new digest in revision 480. Rollback restored the original digest in revision 481 with zero tag reads. Stale conditional rollback and removal each returned `409`.

- [Optimized release replay and image pin trace](assets/VDEP-004/replay-7c75af8.jsonl)
- [Fixture check runner](../../helpers/coordination/v3check_recheck.py)

```bash
export LIVE_PREFIX=nca-v3check LIVE_SUBNET_PREFIX=172.31.238 CHECK_FOREIGN_REVIEW=0
coord=docs/testing/1.2.0/daemon/helpers/coordination
export PYTHONPATH=sdk/python/src:$coord PYTHONDONTWRITEBYTECODE=1
sha=7c75af816c239c22127b5213ba7006b7341cfef84fa2ddc3134ceee050836acb
python3 "$coord/v3check_recheck.py" replay "$sha" > replay-7c75af8.jsonl
```
