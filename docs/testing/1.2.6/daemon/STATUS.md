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
| VTLS-004 | It works with the real Let's Encrypt | use-case | PENDING | [Evidence](evidence/certificates/VTLS-004.md). On `fab6016a3` with the real Let's Encrypt: a trusted certificate 7.8 s after the deploy. The renewal is observed on 2026-12-27 or later |
| VING-001 | Our ingress answers like the one it replaces | invariant | FAIL | [Evidence](evidence/ingress/VING-001.md). Attempt 1 of 2, product of `71880554a`. Of 1,130 requests, 100 are answered and 80 reach the pod in a way that the list written before the build does not name; one broken HTTP/2 request is served, without its broken part, instead of refused. 100,000 mutated requests stopped nothing. The differences are explained in [section 7 of the plan](../../../../plans/1.2.6/README.md). The second attempt is not used: against the list from before the build it cannot pass. |
| VING-002 | Nothing a cluster does to itself loses a request | invariant | PASS | [Evidence](evidence/ingress/VING-002.md). Attempt 1 of 2, product of `71880554a`. 0 of 548,001 requests lost. |
| VING-003 | A running cluster moves from Caddy to our ingress by itself | use-case | PASS | [Attempt 2](evidence/ingress/VING-003.md) passed on `fab6016a3`. |
| VING-004 | Our ingress is at least as fast as Caddy and smaller | use-case | PASS | [Evidence](evidence/ingress/VING-004.md). Attempt 1 of 2, product of `fab6016a3`. 3.4 to 4.4 times Caddy's requests a second, p99 lower, 69 MB against 190 MB; 10,000 domains. The median at 2,000 requests a second is 0.14 to 0.22 ms higher than Caddy's, which the row does not judge. |
| VPQ-001 | Traffic recorded today can't be opened by a quantum computer later | invariant | PASS | [Evidence](evidence/quantum/VPQ-001.md). Attempt 1 of 2, product of `71880554a`. |

Older records checked again, and the repository's own tests: [RECHECK.md](RECHECK.md).
