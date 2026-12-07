# Python SDK code and performance review

The review is **not accepted**. All 62 rubric records have individual evidence. The current dispositions include hosted HTTPS, installed-wheel typing and real three-voter fleet results.

| Category | Total | PASS | FAIL | UNVERIFIED |
|---|---:|---:|---:|---:|
| Compatibility | 8 | 3 | 1 | 4 |
| Correctness | 23 | 2 | 1 | 20 |
| Edge cases | 12 | 4 | 0 | 8 |
| Fault tolerance | 11 | 0 | 0 | 11 |
| Security | 8 | 1 | 0 | 7 |
| Total | 62 | 10 | 2 | 50 |

- The final typing candidate passed both checkers on the expanded reference client and revealed 20 concrete types. The strict installed-package check still has one mypy overload error in `ConnectionCollection.delete`. Three typing repair rounds are exhausted. [Typing](https://github.com/nabedra/container-apps/actions/runs/47739763591/job/146368127544).
- The live SDK passed all six deployed curl error equivalence cases, the first-only connect negative, registry authentication, and 15 endpoint-fault cases. The HTTPS matrix checked five leaf types under four SSL process settings on connect, failover and watch reconnect, and detected the hostname-disable mutation. Cell drain evacuated two portable instances and left one constrained instance Pending in 31.45 seconds. One completion event and explicit uncordon recovery were verified. [Live and wire](https://github.com/nabedra/container-apps/actions/runs/47738765590) · [Installed feature checks](https://github.com/nabedra/container-apps/actions/runs/47745241100/job/146386440365).
- The six-node cell authorization test passed through a plain member. The installed Python fleet in the same run timed out while establishing Ready workloads for both the drain and populated-cell scope tests, before either case could start its target operation or assertions. Registry authentication passed again. [Member and live fleet](https://github.com/nabedra/container-apps/actions/runs/47747395140)
- The damaged-profile audit exercised 22 loader calls with zero socket events. The scratch build without JSON error wrapping failed on a raw `JSONDecodeError`. [Profile audit](https://github.com/nabedra/container-apps/actions/runs/47745690563/job/146386841439)
- The installed wheel passed T8 and the focused 25-test review on four independently provisioned three-voter fleets across Python 3.11–3.14. Python 3.11 planned 4,089,446 bytes in 35.2 ms and applied it in 134.1 ms with 8,189,451 B peak traced apply memory. The daemon accepted exactly 4 MiB and rejected 4 MiB plus one byte in 14.4 ms without advancing the revision. [Python 3.11 live](https://github.com/nabedra/container-apps/actions/runs/47720770054/job/146308762900), [all live jobs](https://github.com/nabedra/container-apps/actions/runs/47720770054).
- The third installer harness round verified wheel and offline sdist inventories in all nine hosted environments. The subsequent runtime tests passed on all four Ubuntu legs. The Windows blocked-read defect and macOS certificate fixture defect independently failed their runtimes and then passed focused Python 3.14 reruns. [Distribution verification](https://github.com/nabedra/container-apps/actions/runs/47721439398), [Windows and macOS verification](https://github.com/nabedra/container-apps/actions/runs/47722653977).
- The 30-reference image corpus and 100-event sync, async and list corpus both passed, including their tag-dropping and unknown-event-filtering negatives. [Image and event witnesses](https://github.com/nabedra/container-apps/actions/runs/47722653977/job/146313647332).
- The 28d5d93 fleet passed the 1 MiB SDK upload-cap negative and exact blueprint boundaries. The same fleet recovered a 131,055-byte multibyte value in a complete 131,072-byte `NAME=value\0` entry and rejected one excess byte with no revision change. The Latin-1 scratch mutation failed the separate 131,072-byte SDK wire-value test as intended. [Live acceptance](https://github.com/nabedra/container-apps/actions/runs/47724004551/job/146318964447), [wire control](https://github.com/nabedra/container-apps/actions/runs/47724538353/job/146319617495).
- Hosted jobs used GitHub-hosted runners and the existing disposable cluster provisioning. WSL and native laptop evidence required by some CSV rows remains outstanding. [Repair rounds](REPAIR_ROUNDS.md).
