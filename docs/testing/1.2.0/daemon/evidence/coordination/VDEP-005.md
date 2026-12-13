# VDEP-005 scoped authorization

The WSL Docker fixture enrolled three voting controllers and one worker. On candidate SHA-256 `466ea21743af236a1ee13aad8e46bb7ce06692f65268eb3aff90439f4f2fde10`, a deploy key issued for one app and one job previewed an allowed image change, committed it, and waited for the authorized deployment through the SDK. Through the CLI on a follower, the same key deployed permitted literal configuration and received a scope error when stopping the app. A separate admin key successfully deployed to the recreated app.

All 76 focused attempts returned `403 forbidden` and left the selected durable state tables identical. The direct TLS cases covered new objects, secret binding changes, network grants, storage, privilege, job triggers, placement, stopped/runtime controls, key and machine operations, mixed batches, and reads or writes after same-name recreation. The checker scanned refusal bodies and the CLI outputs for test credentials. Raw records contain route, outcome, and request ID.

A scoped deploy receipt was saved on the original candidate. The same receipt returned `200` with its idempotency key before and after the rolling binary replacement to SHA-256 `35af98cbc9ab4a363c1dc5c244340baa97ce967a7911d04093a3b2375d214ae1`. Its stale review returned `409` without the key. After the app was removed and recreated on the patched candidate, the saved request returned `403`. After revocation it returned `401`. Both refusals preserved the durable state fingerprint.

With the patched executable and the worker's own public CA pinned, its TLS listener returned `403` to an authentic admin key for cluster status, token inventory, deploy preview, and token issuance. Durable state stayed identical after each request. The worker's local status command succeeded.

The [six-role run](../../helpers/coordination/VDEP-005/roles.py) stopped partway through seed 14 of 20. The [partial trace](assets/VDEP-005/roles.jsonl) contains 3,344 matching responses on 42 paths. The interruption prevented the final state comparison. Complete route and mutation coverage and the final durable-state check remain open.

- [Scoped declaration and route checks](../../helpers/coordination/VDEP-005/protected.py)
- [Redacted request results](assets/VDEP-005/protected.jsonl)
- [Patched replay check](../../helpers/coordination/VDEP-005/scoped_replay.py)
- [Cross-candidate replay observations](assets/VDEP-005/scoped-replay.jsonl)
- [Worker listener check](../../helpers/coordination/VDEP-005/worker.py)
- [Worker results](assets/VDEP-005/worker.jsonl)

```bash
export LIVE_PREFIX=nca-v3batch LIVE_SUBNET_PREFIX=172.31.237
suite=docs/testing/1.2.0/daemon
export PYTHONPATH=sdk/python/src:$suite/helpers/coordination
python3 "$suite/helpers/coordination/VDEP-005/protected.py"
python3 "$suite/helpers/coordination/VDEP-005/scoped_replay.py" \
  --patched-sha256 35af98cbc9ab4a363c1dc5c244340baa97ce967a7911d04093a3b2375d214ae1
python3 "$suite/helpers/coordination/VDEP-005/worker.py"
```

Run the replay check on a fixture already using the patched executable or supply its staged path with `--replace-with` to test a receipt retained across rolling replacement.
