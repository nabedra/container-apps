# VZERO-003 · PASS

Tested `05374fba4523cbe417bfd8acd0c7ff6ec234f711` in a separate WSL Ubuntu clone.
The SDK and daemon match candidate `c7da30f5e22b29f9b7adea29a4ff48b12ca5c330`.
Binary from `36598852c91951edd78d1952bb12127be55ed9a4`, SHA-256
`86780ee44231eaa7462decf104850c73672918688f173a56bad83117f42e7bb2`.
Three local Docker machines each had two CPUs, 3 GiB and the same cached Python image
from a local registry. The starting load was 2.42. All traffic stayed local.

The Python SDK deployed the private app on machine 3 before deploying its callers.
Port 8080, no route, CPU only, minimum 0, maximum 3 and a 30 s cooldown.
One ready pod was observed after 2.34 s. At 33.78 s from submission it had zero pods
and status said `sleeping`.

| Check | Observation |
| --- | --- |
| Lookup and denial | Machine 2 resolved `private.internal` to `240.0.0.2`. Machine 1's ungranted pod got a TCP refusal at that address. All 29 samples over 23.35 s from lookup showed zero pods. |
| First POST from machine 2 | One socket, one POST, no retry. Machine 3 returned 200 in 1.031 s. The server saw the encoded path, repeated query, custom header and 1,048,576 bytes with the expected SHA-256 exactly once. One ready pod, `private:0:72`. |
| Open request | HTTP 200 after 60.096 s from the same server process. All 76 samples showed that same ready pod. It slept again after 37.06 s quiet. |
| 20 calls together from zero | All 20 distinct IDs matched their 200 responses within 2.765 s. One server process answered, one ready pod `private:0:88`. Four samples showed only zero or one pod. |
| Removed grant | The same caller pod and container lost its grant. After sleep at 40.56 s, TCP to the cached address was refused before connection. All 20 samples over 15.74 s counted zero. |
| Stopped and fixed zero | With the TCP grants in place, neither service name resolved. No response, 19 samples each, zero pods over 15.74 s and 15.65 s respectively. |
| Routed app | With a grant, the app slept at 38.74 s. Its public route returned 200 from zero. After 34.32 s quiet it slept again, then `routed.internal` returned 200 in 0.837 s with a new server process. |
| Minimum 1 control | The otherwise equivalent private app stayed on `steady:0:47`, ready in all 411 samples over 328.19 s. |

The largest gap between consecutive pod observations across the five histories was
0.819 s. Each history lists elapsed seconds and all pod IDs with readiness flags.
The first run completed with no failed checks.

[Requests, timings and pod samples](assets/VZERO-003/events.jsonl) ·
[Build and local fixtures](assets/VZERO-003/environment.txt)

To repeat from the Linux clone with `nca-live-machine:1`, `registry:2.8.3` and
`python:3.13-alpine` cached locally, run

```sh
export CARGO_TARGET_DIR="$HOME/.cache/nabedra-pr1-target" CARGO_PROFILE_DEV_DEBUG=0
(cd daemon && cargo build --locked --offline --bin nca -j 4)
bash docs/testing/1.2.10/daemon/helpers/VZERO-003/run.sh "$CARGO_TARGET_DIR/debug/nca" /tmp/vzero003
```
