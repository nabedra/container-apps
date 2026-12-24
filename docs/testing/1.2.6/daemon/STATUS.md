# 1.2.6 review

| Metadata | Value |
|---|---|
| Repository | nabedra/container-apps |
| Baseline | `release/1.2.5` |
| Plan | [plans/1.2.6](../../../../plans/1.2.6/README.md) |
| Rubric frozen | 2026-12-24, before any product code. |

Use cases, from [docs/product/USE_CASES.md](../../../product/USE_CASES.md): "I point my domain at the cluster once", "I can bring my own certificate", "NCA updates itself", and the new line the plan proposes about quantum computers.

The plan's table named the nine records and what each has to show. The rows here say the same with the numbers and controls that a check needs.

## Records

**Two commits.** The shipping commit is `fab6016a3`. Records about behaviour ran on `71880554a`. Between the two only the build changed: the whole program is in the library, and SQLite is built without parts that `nca` never uses, which makes the program 36.8 MB instead of 40.6 MB ([PR #778](https://github.com/nabedra/container-apps/pull/778)). Records about speed and size run on `fab6016a3`.

Each record gets at most two attempts: a fix round that touches it, or a tester's rerun of its check, uses one.

| Record | Name | Kind | Status | Note |
|---|---|---|---|---|
| VTLS-001 | A route is all it takes to get HTTPS | use-case | PASS | [Evidence](evidence/certificates/VTLS-001.md). Attempt 1 of 2, product of `71880554a`. |
| VTLS-002 | A certificate is renewed for ever and no visitor notices | liveness | PASS | [Evidence](evidence/certificates/VTLS-002.md). Attempt 1 of 2, product of `71880554a`. Each domain was renewed 6 times; 0 of 40,356 handshakes failed. |
| VTLS-003 | NCA says which DNS record or port is wrong | use-case | PASS | [Evidence](evidence/certificates/VTLS-003.md). Attempt 1 of 2, product of `71880554a`. All seven causes named within 39 s, and each domain recovered without a command. |
| VTLS-004 | It works with the real Let's Encrypt | use-case | PENDING | Not checked yet. |
| VING-001 | Our ingress answers like the one it replaces | invariant | FAIL | [Evidence](evidence/ingress/VING-001.md). Attempt 1 of 2, product of `71880554a`. Of 1,130 requests, 100 are answered and 80 reach the pod in a way that the list written before the build does not name; one broken HTTP/2 request is served, without its broken part, instead of refused. 100,000 mutated requests stopped nothing. The differences are explained in [section 7 of the plan](../../../../plans/1.2.6/README.md). The second attempt is not used: against the list from before the build it cannot pass. |
| VING-002 | Nothing a cluster does to itself loses a request | invariant | PASS | [Evidence](evidence/ingress/VING-002.md). Attempt 1 of 2, product of `71880554a`. 0 of 548,001 requests lost. |
| VING-003 | A running cluster moves from Caddy to our ingress by itself | use-case | PENDING | Not checked yet. |
| VING-004 | Our ingress is at least as fast as Caddy and smaller | use-case | PENDING | Not checked yet. |
| VPQ-001 | Traffic recorded today can't be opened by a quantum computer later | invariant | PASS | [Evidence](evidence/quantum/VPQ-001.md). Attempt 1 of 2, product of `71880554a`. |

## Older records checked again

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
