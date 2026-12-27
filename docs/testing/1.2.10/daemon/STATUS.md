# daemon 1.2.10

| ID | Name | Kind | Status | Note |
| --- | --- | --- | --- | --- |
| VCTL-001 | One invitation supplies the address | use-case | PASS | [Four join paths and untrusted peer refusal](evidence/controllers/VCTL-001.md) |
| VCTL-002 | A grant limits every retry | invariant | PASS | [Verified grant limits and interrupted promotion recovery](evidence/controllers/VCTL-002.md) |
| VCTL-003 | Grow and shrink without picking roles | liveness | PASS | [One to three votes and back with 53 successful requests](evidence/controllers/VCTL-003.md) |
| VCTL-004 | Only a majority can replace a voter | invariant | PASS | [Majority replacement and isolation under live traffic](evidence/controllers/VCTL-004.md) |
| VCTL-005 | Upgrades preserve old authority | invariant | PASS | [Signed upgrade, old joins and restore controls](evidence/controllers/VCTL-005.md) |
| VCTL-006 | Promotion and drains respect worker limits | invariant | PASS | [Worker limits and disk handoff locally, three-zone enforcement on AWS](evidence/controllers/VCTL-006.md) |
| VCTL-007 | Only authorized gaps launch machines | use-case | PASS | [Verified local installer plans and worker protections](evidence/controllers/VCTL-007.md) |
| VCTL-008 | More workers leave votes stable | use-case | PASS | [Stable voters at 3 and 30 workers, placement controls](evidence/controllers/VCTL-008.md) |
| VZERO-003 | An allowed app gets the first response from a sleeping private app | use-case | PASS | [First POST intact, 20 calls shared one start, revoked access denied](evidence/sleep_and_wake/VZERO-003.md) |
