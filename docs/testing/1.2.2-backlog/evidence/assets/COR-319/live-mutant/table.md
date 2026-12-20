Run mode live, usage_settle 5000 ms; times in ms from the first placement (1797774023775).

| workload | interval (instance) | machine | placed (+ms) | ready (+ms) | stopped (+ms) | stop entry | true ms | pod_ms | error pod_ms | error cpu (ms) | error memory (ms) |
|---|---|---|---|---|---|---|---|---|---|---|---|
| a319 | a319/main/0 | 1 | 0 | 37230 | 184310 | release(confirmed) | 184310 | 146202 | -38108 | -38108 | -38108 |
| a319 | a319/main/1 | 2 | 47452 | 84878 | 168939 | release(confirmed) | 121487 | 83980 | -37507 | -37507 | -37507 |
| a319 | a319/main/2 | 3 | 95935 | 134157 | 157180 | release(confirmed) | 61245 | 22866 | -38379 | -38379 | -38379 |
| cron319 | cron319.r-330f9bd0a2ffa019/1 | 3 | 85029 |  | 117058 | record_job_attempt(succeeded) | 32029 | 33057 | +1028 | +1028 | +1028 |
| hdl319 | hdl319.r-5b2e95cddcbab71a/1 | 1 | 233742 |  | 249263 | record_job_attempt(succeeded) | 15521 | 15617 | +96 | +95 | +96 |
| lr319 | lr319/main/0 | 1 | 185312 | 205672 | 228928 | release(confirmed) | 43616 | 23164 | -20452 | -20452 | -20452 |
| never319 | never319/main/0 | 1 | 0 |  | 62261 | release(confirmed) | 62261 | no row | no row | no row | no row |
| trg319 | trg319/main/0 | 1 | 233749 | 238184 | 253911 | release(confirmed) | 20162 | 14706 | -5456 | -5462 | -5456 |
