# VDEP-003 reviewed deployments

The WSL Docker fixture ran three voting controllers and one worker on the `1.2.0` executable with SHA-256 `466ea21743af236a1ee13aad8e46bb7ce06692f65268eb3aff90439f4f2fde10`. The reviewed batch contained a route, an environment secret binding, a literal file, a new app granting traffic to an existing target app, and a job. A before-and-after comparison covered cluster and resource revisions, declarations, job and run inventory, 501 event IDs, app histories and sources, pods and allocated resources. The SDK preview through follower `m1` left every observed field unchanged.

The registry recorded one successful lookup of the mutable tag during preview. After the tag moved to a second manifest and an unrelated declaration changed, the reviewed commit made zero tag lookups. The app history recorded the original reviewed digest. The preview and commit changes excluded the secret and file canaries in plaintext, JSON-escaped and base64 forms.

Fresh previews refused six changes made before commit: target edit, target deletion and recreation, secret rotation, a conflicting route claim, creation of a reviewed absent name, and creation followed by deletion of that name. Each request returned `409 conflict` and left the pre-commit snapshot unchanged. Changed declaration, refresh policy, adoption list, token bytes and caller were refused with `409`. A revoked caller received `401`. A separate local cluster identity refused the authentic review token with `409` and preserved its revision and app count. A fresh review committed the new graph at the second digest. The CLI preview and commit through the controller Unix socket also succeeded.

- [Reproducer](../../helpers/coordination/VDEP-003/review.py)
- [Raw results and redacted diff](assets/VDEP-003/review.jsonl)

```bash
export LIVE_PREFIX=nca-v3batch LIVE_SUBNET_PREFIX=172.31.237
suite=docs/testing/1.2.0/daemon
export PYTHONPATH=sdk/python/src:$suite/helpers/coordination
CHECK_FOREIGN_REVIEW=1 python3 "$suite/helpers/coordination/VDEP-003/review.py"
```

The foreign check requires a second disposable fixture initialized as `nca-v3check` on `172.31.238.0/24`. The script only sends the reviewed commit probe and compares before-and-after status on that fixture.

## Optimized release recheck

The recheck used the three-voter `nca-v3check` fixture and executable SHA-256 `7c75af816c239c22127b5213ba7006b7341cfef84fa2ddc3134ceee050836acb`. This was a single-fixture run. The foreign-cluster check was covered by the earlier run above.

Preview through follower m2 preserved the snapshot, including 887 event IDs. It looked up the mutable tag once. After a tag move and an unrelated declaration edit, the reviewed commit kept the original digest and issued zero lookups. The diff and receipt excluded the secret and file canaries. All six intervening graph changes and all five changes to the review request or its caller returned `409` and left the pre-commit snapshot unchanged. A revoked caller received `401`. The fresh review and CLI commit both succeeded.

- [Optimized release review trace and redacted diff](assets/VDEP-003/review-7c75af8.jsonl)
- [Fixture check runner](../../helpers/coordination/v3check_recheck.py)

```bash
export LIVE_PREFIX=nca-v3check LIVE_SUBNET_PREFIX=172.31.238 CHECK_FOREIGN_REVIEW=0
coord=docs/testing/1.2.0/daemon/helpers/coordination
export PYTHONPATH=sdk/python/src:$coord PYTHONDONTWRITEBYTECODE=1
sha=7c75af816c239c22127b5213ba7006b7341cfef84fa2ddc3134ceee050836acb
python3 "$coord/v3check_recheck.py" review "$sha" > review-7c75af8.jsonl
```
