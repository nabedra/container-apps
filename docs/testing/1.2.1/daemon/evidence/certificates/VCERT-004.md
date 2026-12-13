# VCERT-004 Key confidentiality and access

**Verdict: PASS**, after one attempt and one correction of the record. Date: 2026-12-13. Product: `release/1.2.1` (live runs on the binary from `eae440ee`; no product code changed for this record).

## What was observed

| Part of the pass criteria | Where | Result |
|---|---|---|
| The key's base64 body, its DER bytes and the password are absent from every admin API answer (add, list, get, remove, the conflict error) and from the event stream | test `authorization_and_secrecy` in `daemon/tests/v3_certificates.rs`, and the [live note](VCERT-004-live.md) | pass |
| Absent from each daemon's log, `GET :2019/config`, the Caddy autosave file and a backup archive | [live note](VCERT-004-live.md) | pass |
| Absent from the serialized view of each machine, and from `state.db` and `local.db` as raw bytes | test and [live note](VCERT-004-live.md) | pass |
| Found only in `certs/<id>/key.pem` on the two ingress machines, mode 0600 inside a 0700 directory; nothing on the non-ingress machine | [live note](VCERT-004-live.md) | pass |
| Admin key: all four routes allowed | [live note](VCERT-004-live.md) | pass |
| Peer key route: `403` and no key for a non-ingress machine, for an unselected ID, and for one selected plus one unselected ID | test and live | pass |
| Control: the ingress machine's request for its selected ID returns the key, and the search finds a planted copy | test and live | pass |

Statuses per credential on add, list, get, remove, as printed by the test:

| Credential | add | list | get | remove | Where |
|---|---|---|---|---|---|
| Read key | 403 | 200 | 200 | 403 | test and live |
| Deploy key | 403 | 403 | 403 | 403 | test and live |
| Infrastructure key | 403 | 403 | 403 | 403 | test and live |
| Join token | 403 | 403 | 403 | 403 | test and live |
| Responder attempt credential | 403 | 403 | 403 | 403 | test |
| Custom-role token granted `certificates.read` | 401 | 401 | 401 | 401 | test |

## The attempt: a real responder attempt credential

The first version of the test never obtained one, and the live script found no way to mint one, so the record stood at PARTIAL_PASS.

The cause was in the test. Only infrastructure jobs get an API key: `run_environment` in `daemon/src/state/handlers.rs` adds `NCA_API_KEY` only to handler runs, and the test had declared an ordinary job. The test now declares an infrastructure job on `capacity.needed`, deploys an app no machine can place, waits for the cluster to start the attempt, and uses that attempt's key while it runs (PR #89).

- Certificate routes with that key: `403` on all four.
- Control: `GET /v3/machines` with the same key answers `200`, so the key is live and the `403` is an authorization answer, not a rejected credential.

## The correction of the record

The frozen record said list and get accept "the custom role `certificates.read`". Custom roles were removed in 1.1.0 and no release build can create one. The record now says such a token is refused on all four routes. The old and new text are in [STATUS.md](../../STATUS.md#rubric-change-after-the-freeze) (PR #87), and `docs/api/v3.md` was corrected to match (PR #88).

Observed: a token bound to a custom role with `certificates.read`, minted through the legacy role route that only test builds have, gets `401` on all four certificate routes. That is the same status a `registries.read` role token gets on `GET /v3/registries`. On the live cluster `/v3/tokens` answered `400` when asked for the role.

## Limits

- The responder attempt credential was observed in the fixed test only, in one run, not on the live cluster.
- "An ingress machine in committed state" was not tested against a machine that is not yet committed.
- The test log prints the statuses per credential but not one line per searched place; those are reported as passed because the test ended `ok`.
