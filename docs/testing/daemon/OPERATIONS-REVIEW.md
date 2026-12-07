# Daemon operations acceptance

Each of the 171 records below has a per-record source review, verification evidence, a performance or resource assessment, and an `Outstanding` line. The category links go to the record-level index. Open an ID's evidence link for its remaining clause, exact scenario or comparator precondition.

| Record set | Reviewed | PASS | FAIL | UNVERIFIED |
| --- | ---: | ---: | ---: | ---: |
| [Fault tolerance](STATUS.md#fault-tolerance) | 36 | 3 | 1 | 32 |
| [Recovery](STATUS.md#recovery) | 28 | 2 | 0 | 26 |
| [Resource management](STATUS.md#resource-management) | 23 | 1 | 0 | 22 |
| [Security](STATUS.md#security) | 43 | 1 | 0 | 42 |
| [Scalability](STATUS.md#scalability) | 17 | 0 | 4 | 13 |
| [Performance](PERFORMANCE-REVIEW.md) | 24 | 2 | 8 | 14 |
| **Total** | **171** | **9** | **13** | **149** |

## Significant open acceptance conditions

- Measured failures include the initial silent-registry timing under the installed Docker Engine, four scalability gates and eight performance records. The registry fixture passed its cached start and stop limits while Docker ended the initial silent request at about 15 s, outside the prescribed five-to-six-minute failure window. At the 203-node admin gate, both tested follow-up routing choices missed 1 s. [FT-014](evidence/fault_tolerance/FT-014.md) · [SCA-007](evidence/scalability/SCA-007.md) · [Performance failure measurements](PERFORMANCE-REVIEW.md)
- The compact membership join implementation was reverted after its convergence regression. Its code and tests remain reproducible at the experimental revision. Restored stock membership still misses the large-cluster join gate. The fresh-volume capacity repair measures new enrollments, while existing stored zero capacity has no authenticated update path and remains unknown until reenrollment. [SCA-004](evidence/scalability/SCA-004.md) · [RES-003](evidence/resource_management/RES-003.md)
- The four- and five-node stock implementations fill standby positions before an ordinary node remains plain. Measurements at those sizes exercise standbys, and the six- and seven-node diagnostics exercise real plain members. The native laptop timing stayed paused. The capped Nomad and k3s comparator campaigns identify their specific readiness, process accounting, timing or workload prerequisites. [PERF-002](evidence/performance/PERF-002.md) · [PERF-005](evidence/performance/PERF-005.md) · [PERF-010](evidence/performance/PERF-010.md) · [Nomad fixture rounds](evidence/performance/REPAIR_ROUNDS.md)
- The custom-role and join changes passed their directed live checks and the final 221-case HTTP matrix across 20 seeds. The two rubric-specific altered-daemon controls and the 5 s authority-change measurement population remain open. Stock Ubuntu and all three VMs passed the Unix-socket restrictions and the mode control. For listeners, the direct inventories and real wildcard-bind detector qualified. The external probe population and off-pod DNS query remain unexecuted. [SEC-030](evidence/security/SEC-030.md) · [SEC-031](evidence/security/SEC-031.md) · [SEC-034](evidence/security/SEC-034.md) · [SEC-035](evidence/security/SEC-035.md) · [SEC-001](evidence/security/SEC-001.md)
- Some fault, recovery and resource obligations still lack their prescribed populations even though related smoke or simulation checks passed. For example, REC-004 proved ordinary recovery with the same identity in the baseline fixture and still lacks the fifty-seed topology, placement and time oracle. RES-010 still lacks the CLI/SDK allocation and shortage checks for fractional CPU rounding. [REC-004](evidence/recovery/REC-004.md) · [RES-010](evidence/resource_management/RES-010.md)
