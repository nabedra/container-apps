# VCTL-002 · PASS

Tested `4c64ad672dce39abd0e96927d9e016423feb1530` with binary SHA-256
`037b43fba29886fd032efb5bf7fd10e621919975d67ced71240a69ce9fdd99fc`.
WSL Ubuntu, Docker 29.1.3, isolated systemd machines with two CPUs and 3 GiB each,
local registry, simulated HTTPS site and webhook receiver. The cluster, CLI, job,
authorization checks and state stores were real.

## [First run](assets/VCTL-002/run1.jsonl) · [five machines](assets/VCTL-002/environment1.txt)

- The owner default was one use of auto. Explicit worker, auto and controller
  issued their requested grants. An omitted v3 role, one label and two uses all
  defaulted to worker. Infrastructure and the linked admin site each advertised and
  issued worker by default and refused auto and controller with HTTP 403.
- Requesting controller with a worker invitation failed with one use left. The
  valid join succeeded. Another machine narrowed auto to worker. Both workers
  had zero signing or vault keys, zero replicated rows or Raft entries and no vote.
- Unconfirmed, expired, revoked, altered and replayed invitations returned 401.
  A different recipient key returned 409. A synthetic joining client discarded
  the first 200 response body. Retrying the same installation and key recovered
  one identical machine and address block, still narrowed, with no controller
  material, automatic eligibility or uses left.
- We blocked the automatic machine's outgoing API traffic. A client with its
  own machine certificate completed delivery and discarded the signing and
  vault keys before storage. The other worker and a mismatched certificate
  request both got 403. Delivery consumed generation 47. Reusing 47 or giving
  a different installation for 49 returned 403. Before and after restarting
  the isolated daemon, the leader classified it as trusted while it held zero
  controller keys. Reconnection produced one confirmed activation, all three
  keys and a learner under the original identity.

The fixture omitted the required worker bounds for the capacity responder.
Deploy validation stopped the job and webhook, leaving no plan or callback.
With zero responder CPU required, zero remaining CPU met that requirement
and the first controller join used the invitation. This did not exercise a
shortfall. The second run covered these affected observations only.

## [Responder rerun](assets/VCTL-002/run2.jsonl) · [two machines](assets/VCTL-002/environment2.txt)

- With worker bounds 1–32 the live capacity job defaulted to worker and both
  higher roles returned 403. The ordinary webhook got a signed join event
  without an API credential. Its signing secret returned 401 for both requests.
- The controller needed 250 more millicores for the job. The refusal left one
  use. With normal system reserves the same grant enrolled the controller with
  all three keys. The cluster retained its single vote.
- No tested secret appeared in events, replicated operations, receipts,
  deployment plans, delivered events or daemon journals. The two runs scanned
  113,733 and 29,709 bytes of replicated operations. Only the second had a
  deployment plan and a real callback to scan.

All 12 rerun observations passed. The surrounding WSL login shell reported
exit 1, also reproduced with a separate script that explicitly exited 0.
No fixture containers, networks or volumes remained.

## Reproduce

In a private Linux clone with Python `cryptography`, OpenSSL, Docker and the
three images named by [the runner](../../helpers/VCTL-002/run.sh) already local,
run the corrected full fixture. Appending `responders` selects just the second part.

```sh
bash -l docs/testing/1.2.10/daemon/helpers/VCTL-002/run.sh /path/to/nca /tmp/vctl002
```
