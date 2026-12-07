# Python SDK code and performance review

The review is **not accepted**. All 62 rubric records have individual evidence. The current dispositions include hosted HTTPS, installed-wheel typing and real three-voter fleet results. The latest distribution checks are still running.

| Category | Total | PASS | FAIL | UNVERIFIED |
|---|---:|---:|---:|---:|
| Compatibility | 8 | 1 | 2 | 5 |
| Correctness | 23 | 0 | 5 | 18 |
| Edge cases | 12 | 0 | 1 | 11 |
| Fault tolerance | 11 | 0 | 2 | 9 |
| Security | 8 | 0 | 1 | 7 |
| Total | 62 | 1 | 11 | 50 |

- The 45d2a75 hosted run passed the wire checks and the installed SDK strict typing job. Mypy reported no issues in ten package modules or the 21-expression client. Strict pyright reported zero errors. Some callable handles still expose Any, and the complete client coverage requirement remains. [Typing](https://github.com/nabedra/container-apps/actions/runs/47720770054/job/146307779267), [wire](https://github.com/nabedra/container-apps/actions/runs/47720770054/job/146307668260).
- The installed wheel passed T8 and the focused 25-test review on four independently provisioned three-voter fleets across Python 3.11–3.14. Python 3.11 planned 4,089,446 bytes in 35.2 ms and applied it in 134.1 ms with 8,189,451 B peak traced apply memory. The daemon accepted exactly 4 MiB and rejected 4 MiB plus one byte in 14.4 ms without advancing the revision. The lowered-client-cap negative control remains. [Python 3.11 live](https://github.com/nabedra/container-apps/actions/runs/47720770054/job/146308762900), [all live jobs](https://github.com/nabedra/container-apps/actions/runs/47720770054).
- The installer’s first two substantive repair candidates revealed harness defects. The current candidate captures the real interpreter launcher, isolates the SDK's own imports, and removes all captured build-only distributions before verifying inventory. This final dedicated distribution run also covers the new hosted deadline regressions and mutation checks. [Distribution run](https://github.com/nabedra/container-apps/actions/runs/47721439398).
- Hosted jobs used GitHub-hosted runners and the existing disposable cluster provisioning. WSL and native laptop evidence required by some CSV rows remains outstanding. [Repair rounds](REPAIR_ROUNDS.md).
