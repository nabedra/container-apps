# VCERT-004 Key confidentiality and access

**Verdict: PARTIAL_PASS.** Date: 2026-12-13. Product: `release/1.2.1` at `eae440ee`. No product fix was needed. Every observation made passed; two credentials named by the record were not observed.

## What was observed

| Part of the pass criteria | Where | Result |
|---|---|---|
| The key's base64 body, its DER bytes and the password are absent from every admin API answer (add, list, get, remove, the conflict error) and from the event stream | test `authorization_and_secrecy` in `daemon/tests/v3_certificates.rs`, and the [live note](VCERT-004-live.md) | pass |
| Absent from each daemon's log, `GET :2019/config`, the Caddy autosave file and a backup archive | [live note](VCERT-004-live.md) | pass |
| Absent from the serialized view of each machine, and from `state.db` and `local.db` as raw bytes | test and [live note](VCERT-004-live.md) | pass |
| Found only in `certs/<id>/key.pem` on the two ingress machines, mode 0600 inside a 0700 directory; nothing on the non-ingress machine | [live note](VCERT-004-live.md) | pass |
| Admin key: all four routes allowed | [live note](VCERT-004-live.md) | pass |
| Read key: list and get allowed, add and remove `403` | test and live | pass |
| Deploy key, infrastructure key, join token: `403` on all four routes | test and live | pass |
| Peer key route: `403` and no key for a non-ingress machine, for an unselected ID, and for one selected plus one unselected ID | test and live | pass |
| Control: the ingress machine's request for its selected ID returns the key, and the search finds a planted copy | test and live | pass |

## Why not PASS

- **Custom role `certificates.read`.** The record says list and get accept this role. They do not, and cannot: `/v3` has refused every custom-role token at authentication since 1.1.0. The test minted such a token through the legacy role route and observed `401` on all four certificate routes, the same status a `registries.read` role token gets on `GET /v3/registries`. On the live cluster `/v3/tokens` answered `400` when asked for the role. The plan took this clause from the older role model. The frozen record was not reworded; whether to drop the clause or to bring custom roles back for `/v3` is a product decision.
- **Responder attempt credential.** Neither the test nor the live run could obtain one: no job attempt carrying an API key started within 20 s in the test, and the live script found no way to mint one. The route gate treats responder attempts as infrastructure credentials, which got `403` on all four routes, but that was read from the code, not observed.

## Other limits

- "An ingress machine in committed state" was not tested against a machine that is not yet committed.
- The test log prints the statuses per credential but not one line per searched place; those are reported as passed because the test ended `ok`.
