Run mode sim, usage_settle 5000 ms; times in ms from the first placement (1797774653048).

| workload | interval (instance) | machine | placed (+ms) | ready (+ms) | stopped (+ms) | stop entry | true ms | pod_ms | error pod_ms | error cpu (ms) | error memory (ms) |
|---|---|---|---|---|---|---|---|---|---|---|---|
| a319 | a319/main/0 | 1 | 0 | 36447 | 173630 | release(confirmed) | 173630 | 136195 | -37435 | -37436 | -37435 |
| a319 | a319/main/1 | 2 | 46519 | 82925 | 161623 | release(confirmed) | 115104 | 77661 | -37443 | -37444 | -37443 |
| a319 | a319/main/2 | 3 | 92975 | 129282 | 149608 | release(confirmed) | 56633 | 19343 | -37290 | -37291 | -37290 |
| cron319 | cron319.r-be72880c054a5b44/1 | 3 | 83028 |  | 113137 | record_job_attempt(succeeded) | 30109 | 30150 | +41 | +41 | +41 |
| hdl319 | hdl319.r-d12957369c020ce5/1 | 1 | 229278 |  | 239364 | record_job_attempt(succeeded) | 10086 | 11056 | +970 | +970 | +970 |
| lr319 | lr319/main/0 | 1 | 173715 | 210724 | 226157 | release(confirmed) | 52442 | 15393 | -37049 | -37050 | -37049 |
| never319 | never319/main/0 | 1 | 0 |  | 60533 | release(confirmed) | 60533 | no row | no row | no row | no row |
| trg319 | trg319/main/0 | 1 | 229278 | 230332 | 241695 | release(confirmed) | 12417 | 10375 | -2042 | -2047 | -2042 |
