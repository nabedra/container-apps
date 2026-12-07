# Python SDK code and performance review

The review is **not accepted**. All 62 rubric records have individual evidence. The current dispositions include hosted HTTPS, installed-wheel typing and real three-voter fleet results. The latest distribution checks are still running.

| Category | Total | PASS | FAIL | UNVERIFIED |
|---|---:|---:|---:|---:|
| Compatibility | 8 | 1 | 2 | 5 |
| Correctness | 23 | 1 | 1 | 21 |
| Edge cases | 12 | 3 | 0 | 9 |
| Fault tolerance | 11 | 0 | 0 | 11 |
| Security | 8 | 0 | 0 | 8 |
| Total | 62 | 5 | 3 | 54 |

- The 45d2a75 hosted run passed the wire checks and the installed SDK strict typing job. Mypy reported no issues in ten package modules or the 21-expression client. Strict pyright reported zero errors. Some callable handles still expose Any, and the complete client coverage requirement remains. [Typing](https://github.com/nabedra/container-apps/actions/runs/47720770054/job/146307779267), [wire](https://github.com/nabedra/container-apps/actions/runs/47720770054/job/146307668260).
- The installed wheel passed T8 and the focused 25-test review on four independently provisioned three-voter fleets across Python 3.11–3.14. Python 3.11 planned 4,089,446 bytes in 35.2 ms and applied it in 134.1 ms with 8,189,451 B peak traced apply memory. The daemon accepted exactly 4 MiB and rejected 4 MiB plus one byte in 14.4 ms without advancing the revision. The lowered-client-cap negative control remains. [Python 3.11 live](https://github.com/nabedra/container-apps/actions/runs/47720770054/job/146308762900), [all live jobs](https://github.com/nabedra/container-apps/actions/runs/47720770054).
- The third installer harness round verified wheel and offline sdist inventories in all nine hosted environments. The subsequent runtime tests passed on all four Ubuntu legs. The Windows blocked-read defect and macOS certificate fixture defect independently failed their runtimes and then passed focused Python 3.14 reruns. [Distribution verification](https://github.com/nabedra/container-apps/actions/runs/47721439398), [Windows and macOS verification](https://github.com/nabedra/container-apps/actions/runs/47722653977).
- The 30-reference image corpus and 100-event sync, async and list corpus both passed, including their tag-dropping and unknown-event-filtering negatives. [Image and event witnesses](https://github.com/nabedra/container-apps/actions/runs/47722653977/job/146313647332).
- The 28d5d93 fleet passed the 1 MiB SDK upload-cap negative and exact blueprint boundaries. The same fleet recovered a 131,055-byte multibyte value in a complete 131,072-byte `NAME=value\0` entry and rejected one excess byte with no revision change. The Latin-1 scratch mutation failed the separate 131,072-byte SDK wire-value test as intended. [Live acceptance](https://github.com/nabedra/container-apps/actions/runs/47724004551/job/146318964447), [wire control](https://github.com/nabedra/container-apps/actions/runs/47724538353/job/146319617495).
- Hosted jobs used GitHub-hosted runners and the existing disposable cluster provisioning. WSL and native laptop evidence required by some CSV rows remains outstanding. [Repair rounds](REPAIR_ROUNDS.md).
