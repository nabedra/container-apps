# VCERT-005 Expiry and recovery

**Verdict: PARTIAL_PASS.** Date: 2026-12-13. Product: `release/1.2.1` at `eae440ee`. No fix attempt was needed. Every observation made passed; one part of the product has no observation at all.

## What was observed

| Part of the pass criteria | Where | Result |
|---|---|---|
| With a controlled clock, exactly one `certificate.expiring` each with `days_left` 30, 14, 7 and 1, then exactly one `certificate.expired`, in order, with `id`, `domains` and `expires_at` | `daemon/tests/v3_certificates.rs`, test `expiry_events` | pass |
| Repeating the proposal at every step, changing the leader between two thresholds and restarting between two others repeats and loses nothing | same test | pass, see the limit below |
| A certificate that expires two minutes after it is added is still returned by a handshake after `expires_at`, and `nca cert list` still holds it | [live note](VCERT-005-live.md) | pass, both runs |
| The worker ingress machine, cut off from every voter and with its daemon restarted, keeps returning the uploaded leaf | [live note](VCERT-005-live.md) | pass, 15 handshakes over 75 s |
| Backup, restore into a new cluster, join an ingress machine: the same fingerprint is served | [live note](VCERT-005-live.md) | pass, on both machines of the restored cluster |
| Control: before the upload the handshake does not return that fingerprint | [live note](VCERT-005-live.md) | pass |

## Why not PASS

No test and no live run has seen a running cluster emit an expiry event on its own.

- `expiry_events` applies `Command::CertificateExpiry` to the state store directly with chosen times. The leader's task that decides which threshold to propose (`state::certificates::due_expiries`, called hourly from `CertificateExpiryTask`) is not reachable from a test, because the module is `pub(crate)`.
- The leader change in the test is a different term on the applied entries, and the restart is a reopened store. No real election took place.
- The live run lasted minutes and the task runs at each term start and then hourly, so no expiry event was expected there and none was looked for.

What is proven is the rule that makes each event appear once. What is not proven is that the leader proposes it.

## Other limits

- In the cut-off run the daemon restart did not restart the proxy container, so the run shows that serving continued, not that the daemon rebuilt the proxy files from its sealed key cache.
- The control was taken for the two-minute certificate, not for the certificate used in the cut-off and restore steps.
