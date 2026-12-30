# VROLL-002 on 1.3.0, once more beside VROLL-005

**PASS**, 2026-12-30, in one run: 49 PASS, 0 FAIL, 0 NOT OBSERVED ([output](assets/VROLL-002/result.txt)). The record and its check are
unchanged. **It does not cover the two gaps that [VROLL-005](rollouts/VROLL-005.md) shows on the same program.**
[Record](../../../1.2.6-rollouts/daemon/rubrics/rollouts.csv) · [The check](../../../1.2.12-rollouts/daemon/helpers/VROLL-002/EXPECTED.md) ·
[The runs before](../../../1.2.12-rollouts/daemon/evidence/VROLL-002-1.3.0.md)

- **Program:** `nca 1.3.0`, release build of `0239f2445`, SHA-256 `342e3f8ee4c4c1325457501faff9032e9c3860f92e1abde4d50189ec8284dc10`,
  the file of VROLL-005.
- **Check:** as in `613b46030`, which is the check of the runs before.
- **Machine:** the same laptop, with three containers as machines. 12:13 to 12:46 UTC, load 0.85 at the start and at most 2.7. A look
  every 5 s found no compiler ([environment](assets/VROLL-002/environment.txt)).
- **Control:** the build was not made again. The control of (5) held: all 37 wrong numbers are FAIL ([output](assets/VROLL-002/others.txt)).

| | GET failed | POST failed (limit) | From the old version, for 60 s | The message, and on the wire at that moment | The next good version |
| --- | ---: | ---: | ---: | --- | ---: |
| (a) 500 to all | 0 of 8,777 | 1 of 1,755 (10) | 7,200 of 7,200 | 5 of 5, and 6 of 6 | 12.9 s |
| (b) 500 to 30% | 0 of 8,965 | 0 of 1,793 (10) | 7,199 of 7,199 | 6 of 15, and 6 of 16 | 12.9 s |
| (c) closes the connection | 0 of 8,769 | 2 of 1,754 (10) | 7,200 of 7,200 | 5 of 5, and 6 of 6 | 12.9 s |
| (d) exits after 3 s | 0 of 8,932 | 0 of 1,787 (10) | 7,200 of 7,200 | 7 of 148, and 7 of 148 | 12.4 s |
| (e) never answers | 0 of 9,101 | 7 of 1,820 (15) | 7,200 of 7,200 | 6 of 6, and 8 of 8 | 13.0 s |
| (f) 500 after 5 s | 0 of 9,267 | 2 of 1,854 (10) | 7,201 of 7,201 | 12 of 395, and 18 of 401 | 12.9 s |

The message may be up to 0.35 s behind the wire, as the check says. [Each request](assets/VROLL-002/wire.jsonl.gz).

| | Wanted | Seen |
| --- | --- | --- |
| 4. Old containers stopped or restarted | 0 | 0 of 18 |
| 8. Good versions that take over | 20 of 20 | 20 of 20, in 11.2 to 11.9 s |
| 9. The leader killed 0.09 s after (a) is ready | (a) gets nothing 3 s after its first 500 | last request after 0.34 and 0.32 s |
| 9. One ingress cut off from the controller, 0.11 s after | the same | last request after 0.50 and 0.34 s |
| 10. A third version during the trial of (a) | old, then third | 2,776 of 2,776, no container of (a) left |

k3s beside it, without a limit: 6,672 of 7,200 requests failed in 60 s ([numbers](assets/VROLL-002/k3s.json)).

**Not observed:** real machines and a real network, and how often 1.3.0 stops a good version.

## Again

```bash
docs/testing/1.2.12-rollouts/daemon/helpers/VROLL-002/run.sh NCA OUT product
```
