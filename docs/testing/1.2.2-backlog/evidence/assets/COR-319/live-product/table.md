Run mode live, usage_settle 5000 ms; times in ms from the first placement (1797772521298).

| workload | interval (instance) | machine | placed (+ms) | ready (+ms) | stopped (+ms) | stop entry | true ms | pod_ms | error pod_ms | error cpu (ms) | error memory (ms) |
|---|---|---|---|---|---|---|---|---|---|---|---|
| a319 | a319/main/0 | 1 | 0 | 36705 | 178293 | release(confirmed) | 178293 | 178265 | -28 | -29 | -28 |
| a319 | a319/main/1 | 2 | 47189 | 83360 | 166146 | release(confirmed) | 118957 | 118932 | -25 | -25 | -25 |
| a319 | a319/main/2 | 3 | 94343 | 130553 | 154078 | release(confirmed) | 59735 | 59711 | -24 | -25 | -24 |
| cron319 | cron319.r-0e4d1b53cc757dd1/1 | 3 | 84404 |  | 122606 | record_job_attempt(succeeded) | 38202 | 39180 | +978 | +978 | +978 |
| hdl319 | hdl319.r-7cd8127ba060f540/1 | 1 | 221397 |  | 234499 | record_job_attempt(succeeded) | 13102 | 13140 | +38 | +38 | +38 |
| lr319 | lr319/main/0 | 1 | 178783 | 196101 | 217952 | release(confirmed) | 39169 | 39125 | -44 | -45 | -44 |
| never319 | never319/main/0 | 1 | 0 |  | 62230 | release(confirmed) | 62230 | 62206 | -24 | -24 | -24 |
| trg319 | trg319/main/0 | 1 | 221432 | 223492 | 239966 | release(confirmed) | 18534 | 18509 | -25 | -34 | -25 |
