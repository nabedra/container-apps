# VDEP-006 configuration updates and routine diagnostics

**PARTIAL_PASS on 2026-12-12.** The disposable WSL Docker fixture ran three voting controllers and one worker. All four executables matched the 1.2.0 candidate SHA-256 `7c75af816c239c22127b5213ba7006b7341cfef84fa2ddc3134ceee050836acb`.

Two equal SDK writes to a new configuration secret each returned version 1. The metadata read returned version 1, and the app kept its Ready generation 1 pod. A different synthetic value advanced the metadata to version 2 and produced a distinct Ready pod in generation 2. Both pods reported that the projected file was readable and nonempty. Cleanup confirmed that the app and secret were absent and zero owned workload containers remained.

The scan found zero matches for the two synthetic values across 40,352 bytes in 56 raw API bodies, 12 CLI stdout and stderr captures, three SDK representations and one raw `app.created` watch event. The API bodies included preview and commit, rollout status, app declaration, status, pods and history, secret metadata, and missing-resource responses. The CLI captures included successful reads and a missing-secret error. Positive controls detected both plaintext values, four JSON-escaped variants and both base64 forms in independent in-memory captures. The trace retains only outcome and scan counts. [Sanitized results](assets/VDEP-006/diagnostics-7c75af8.jsonl)

Each of the four NCA journal queries returned zero bytes for the test window. The full rubric needs journal entries from the exercised operations, fixture credential coverage for keys, registry passwords, join tokens and webhook keys, and evidence for issuance, bootstrap, malformed deployment, invalid authentication, app and job failures, provider callbacks, event delivery beyond the watch, diagnostic exports and raw backup.

Earlier runs supply historical context. The 1.1.0 launch checked broader daemon output redaction and equal-value updates. A separate 1.2.0 build exercised projected file contents and cleanup, equal writes, and routine diagnostics. The 1.2.0 SDK loopback run exercised diagnostic redaction on synthetic peer responses. [SEC-204](../../../../daemon/evidence/security/SEC-204.md) · [COR-215](../../../../daemon/evidence/correctness/COR-215.md) · [VPOD-007](../resource_management/VPOD-007.md) · [PYV-003](../../../sdk/python/evidence/security/PYV-003.md)

Run the helper from the repository root in WSL with the local fixture already running. [Helper](../../helpers/coordination/VDEP-006/diagnostics.py) · [Local fixture](../../helpers/shared/README.md)

```bash
export LIVE_PREFIX=nca-v3check LIVE_SUBNET_PREFIX=172.31.238 PYTHONDONTWRITEBYTECODE=1
coord=docs/testing/1.2.0/daemon/helpers/coordination
export PYTHONPATH=sdk/python/src:$coord
sha=7c75af816c239c22127b5213ba7006b7341cfef84fa2ddc3134ceee050836acb
python3 "$coord/VDEP-006/diagnostics.py" "$sha" > diagnostics-7c75af8.jsonl
```
