# Older records checked again on 1.2.6

The new ingress, name server and WireGuard code touch records of earlier releases. Their rows are unchanged; [READINGS.md](../READINGS.md) says how a row that names Caddy or `wg` is read.

| Record | Status | Note |
|---|---|---|
| COR-079 | PASS | [Evidence](evidence/recheck/COR-079.md). Attempt 1 of 2, product of `71880554a`. |
| COR-080 | PASS | [Evidence](evidence/recheck/COR-080.md). Attempt 1 of 2, product of `71880554a`. |
| COR-081 | PASS | [Evidence](evidence/recheck/COR-081.md). Attempt 1 of 2, product of `71880554a`. |
| COR-082 | PASS | [Evidence](evidence/recheck/COR-082.md). Attempt 1 of 2, product of `71880554a`. |
| COR-083 | PARTIAL_PASS | [Evidence](evidence/recheck/COR-083.md). Attempt 1 of 2, product of `71880554a`. The client's own `X-Forwarded-For` is dropped, the row wants it kept. The same since 1.2.2. |
| COR-084 | PASS | [Evidence](evidence/recheck/COR-084.md). Attempt 1 of 2, product of `71880554a`. |
| FT-026 | PASS | [Evidence](evidence/recheck/FT-026.md). Attempt 1 of 2, product of `71880554a`. |
| FT-027 | PASS | [Evidence](evidence/recheck/FT-027.md). Attempt 1 of 2, product of `71880554a`. |
| FT-028 | PASS | [Evidence](evidence/recheck/FT-028.md). Attempt 1 of 2, product of `71880554a`. |
| PERF-001 | PARTIAL_PASS | [Evidence](evidence/recheck/PERF-001.md). Attempt 1 of 2, on `fab6016a3`. Every size holds; the program has 0.497 of the size of k3s, and 0.5 is the limit. Not observed: the run on a GitHub-hosted ubuntu-24.04 runner, because it ran on AWS. |
| PERF-019 | FAIL | [Evidence](evidence/recheck/PERF-019.md). Attempt 1 of 2, on `fab6016a3`. The first answer from a new image comes after 10.26 s, with k3s after 3.01 s; the row allows 1.5 times. NCA holds a new pod for 10 s before it gets requests, as 1.2.5 did. The other bounds hold and no request failed. |
| REC-019 | PARTIAL_PASS | [Evidence](evidence/recheck/REC-019.md). Attempt 1 of 2, product of `71880554a`. Every sentence about the product holds. The control sentence can't be observed, because the ingress starts from its last table. |
| SEC-001 | PASS | [Evidence](evidence/recheck/SEC-001.md). Attempt 1 of 2, product of `71880554a`. |
| SEC-014 | PASS | [Evidence](evidence/recheck/SEC-014.md). Attempt 1 of 2, product of `71880554a`. |
| VCERT-001 | PASS | [Evidence](evidence/recheck/VCERT-001.md). Attempt 2 of 2, product of `71880554a`; attempt 1 failed because of the check. |
| VCERT-002 | PASS | [Evidence](evidence/recheck/VCERT-002.md). Attempt 1 of 2, product of `71880554a`. |
| VCERT-003 | PASS | [Evidence](evidence/recheck/VCERT-003.md). Attempt 1 of 2, product of `71880554a`. |
| VCERT-004 | PARTIAL_PASS | [Evidence](evidence/recheck/VCERT-004.md). Attempt 2 of 2, product of `71880554a`; attempt 1 failed because of the check. One sentence can't be observed: the cluster refuses to make the custom-role token it asks for. |
| VNET-004 | PASS | [Evidence](evidence/recheck/VNET-004.md). Attempt 1 of 2, product of `71880554a`. |
| VSET-001 | PASS | [Evidence](evidence/recheck/VSET-001.md). Attempt 1 of 2, product of `71880554a`. |
| VUPD-001 | PASS | [Evidence](evidence/recheck/VUPD-001.md). Attempt 1 of 2, product of `71880554a`. |
| VUPD-002 | PASS | [Evidence](evidence/recheck/VUPD-002.md). Attempt 1 of 2, product of `71880554a`. |
