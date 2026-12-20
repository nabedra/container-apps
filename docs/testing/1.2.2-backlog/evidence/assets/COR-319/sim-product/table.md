Run mode sim, usage_settle 5000 ms; times in ms from the first placement (1797773536144).

| workload | interval (instance) | machine | placed (+ms) | ready (+ms) | stopped (+ms) | stop entry | true ms | pod_ms | error pod_ms | error cpu (ms) | error memory (ms) |
|---|---|---|---|---|---|---|---|---|---|---|---|
| a319 | a319/main/0 | 1 | 0 | 37392 | 174851 | release(confirmed) | 174851 | 174830 | -21 | -21 | -21 |
| a319 | a319/main/1 | 2 | 47601 | 84176 | 162828 | release(confirmed) | 115227 | 115205 | -22 | -23 | -22 |
| a319 | a319/main/2 | 3 | 94290 | 130430 | 150795 | release(confirmed) | 56505 | 56483 | -22 | -23 | -22 |
| cron319 | cron319.r-39ac862e5c5a9b40/1 | 3 | 84287 |  | 114448 | record_job_attempt(succeeded) | 30161 | 30286 | +125 | +125 | +125 |
| hdl319 | hdl319.r-d12957369c020ce5/1 | 2 | 230572 |  | 240887 | record_job_attempt(succeeded) | 10315 | 11091 | +776 | +773 | +776 |
| lr319 | lr319/main/0 | 1 | 174932 | 211998 | 227456 | release(confirmed) | 52524 | 52502 | -22 | -22 | -22 |
| never319 | never319/main/0 | 1 | 0 |  | 60174 | release(confirmed) | 60174 | 60138 | -36 | -36 | -36 |
| trg319 | trg319/main/0 | 1 | 230543 | 231649 | 243366 | release(confirmed) | 12823 | 12801 | -22 | -23 | -22 |
