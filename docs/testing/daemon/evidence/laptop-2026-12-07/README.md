# Laptop daemon edge-case observations

The stock Linux daemon executable came from `773aa1b6068120b966e78ffa87f97745f909cc19` with six dispatch source files changed. The runtime source digest was `0f9470a0068a4af602fcfd520a8cfc9bcdbd32fc3c11258c95553c3da1df5465` and the executable SHA-256 was `b07d01847a3d7997d8404a22a2cb138c7156f84190c94a73c30b593cf178b410`. The independent source-plus-tests snapshot and compiled integration tests have separate hashes. [Runtime input manifest](../shared/laptop-review-results/runtime-inputs.json).

The daemon ran in privileged Debian systemd machine containers, each with Docker Engine 26.1.5, on this laptop's WSL 2 Linux 6.18.58.1 kernel. The containers share the laptop's kernel and logical CPUs.

Run the included [driver](../../helpers/shared/laptop_review/stock.py) against this fixture with `NCA_LAPTOP_PRIVATE` pointing to an owner-only directory outside the checkout. The `edge` phase initializes three hosts in enrollment order. The `edge-validation plan-only` phase runs read-only plan cases after all three voters start. It uses HTTPS with the enrolled cluster CA and the local CLI on a voter.

| Record | Local outcome | Elapsed | Evidence |
| --- | --- | ---: | --- |
| EDGE-001 | One voter accepted apply, scale, secret write and backup within 2 s each. The two pods became Ready. Rollout, cron, webhook and altered-build criteria remain. | 95.75 s | [Single machine](edge-stock.jsonl) |
| EDGE-005 | Non-forced CLI leave returned exit 0 on the sole voter. The machine was eligible before the request and its workloads were running. The ensuing leave made the two-enrolled-host fixture unsuitable for EDGE-002. | 0.94 s | [Single machine](edge-stock.jsonl) |
| EDGE-010 | HTTP and CLI plan both accepted a nested unknown option, an impossible February 30 cron and a negative job timeout. | 2.18 s | [Plans](edge-plans.jsonl) |
| EDGE-012 | Both plan interfaces accepted dependency cycles and missing dependency, volume and cell references. | 4.55 s | [Plans](edge-plans.jsonl) |
| EDGE-013 | Both plan interfaces accepted duplicate ports, requests above limits, inverted autoscaling bounds and a route to an undeclared port. | 2.24 s | [Plans](edge-plans.jsonl) |
| EDGE-014 | Exact live request-body and process environment boundaries passed through the installed SDK. Additional route, event, generation and control clauses remain open. | 0.406 s exact-size apply | [Admin boundary cases](edge-admin-boundaries.jsonl) |
| EDGE-015 | A fresh one-machine cluster applied an empty document. A later plan kept existing resources. | 0.18 s | [Fresh empty document](edge-setup-first.jsonl) |
| EDGE-017 | Rollback to revision 999 returned nonzero and left history equal. | 0.08 s | [Fresh rollback](edge-setup-first.jsonl) |
| EDGE-025 | The one-machine CLI rejected zero uses with unchanged token count. The existing hosted corpus carries the broader verdict. | 0.62 s | [Single machine](edge-stock.jsonl) |

The first setup used a sleeping entrypoint in the nginx readiness fixture. After correcting that entrypoint, the next run established the intended Ready precondition before the leave. The logs preserve both runs.

