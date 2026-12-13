# VCERT-005 Expiry and recovery

**Verdict: PASS**, after one attempt to close a gap in what was observed. Date: 2026-12-13. Product: `release/1.2.1` with PR #84 (live runs on `eae440ee`).

## What was observed

| Part of the pass criteria | Where | Result |
|---|---|---|
| With a controlled clock, exactly one `certificate.expiring` each with `days_left` 30, 14, 7 and 1, then exactly one `certificate.expired`, in order, with `id`, `domains` and `expires_at` | `daemon/tests/v3_certificates.rs`, test `expiry_events`, both phases | pass |
| Repeating the proposal at every step, changing the leader between two thresholds and restarting between two others repeats and loses nothing | same test | pass, see the limits |
| A certificate that expires two minutes after it is added is still returned by a handshake after `expires_at`, and `nca cert list` still holds it | [live note](VCERT-005-live.md) | pass, both runs |
| The worker ingress machine, cut off from every voter and with its daemon restarted, keeps returning the uploaded leaf | [live note](VCERT-005-live.md) | pass, 15 handshakes over 75 s |
| Backup, restore into a new cluster, join an ingress machine: the same fingerprint is served | [live note](VCERT-005-live.md) | pass, on both machines of the restored cluster |
| Control: before the upload the handshake does not return that fingerprint | [live note](VCERT-005-live.md) | pass |

## The gap and how it was closed

The first version of `expiry_events` built every `CertificateExpiry` command by hand, so nothing showed that the leader would propose them. The record stood at PARTIAL_PASS for that reason.

PR #84 adds `StateStore::due_certificate_expiries(now)` and makes the leader's `CertificateExpiryTask` call it, so the task and the test go through one function. The second phase of the test never builds a command: at each controlled time it asks for the due list and applies exactly what comes back.

| Time | Commands returned |
|---|---|
| At creation, 31 days before `not_after`, and 1 s before the 30-day threshold | none |
| 30, 14, 7 and 1 days before `not_after`, and at `not_after` | one command each, `days` 30, 14, 7, 1, 0 |
| The same time again after applying, and after reopening the store | none |
| 5 and 400 days after `not_after` | none |
| A certificate first seen with 9.5 days left | one command, `days` 14; its event carries `days_left` 10 |

The term changes from the 7-day step and again from the 1-day step, and the store is reopened before the 1-day step and after every step.

## Limits

- The leader change in the test is a different term on the applied entries, and the restart is a reopened store. No real election took place, and the task's own timer (at each term start, then hourly) was not run. The live runs lasted minutes, so no expiry event was expected there and none was looked for.
- In the cut-off run the daemon restart did not restart the proxy container, so the run shows that serving continued, not that the daemon rebuilt the proxy files from its sealed key cache.
- The control was taken for the two-minute certificate, not for the certificate used in the cut-off and restore steps.
- The live runs used the binary from `eae440ee`, before PR #84. That PR changes no behaviour: the task calls the same rule through a new method.
