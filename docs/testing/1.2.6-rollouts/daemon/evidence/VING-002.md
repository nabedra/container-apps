# VING-002 Ingress during rollouts and maintenance

**PASS**, 2026-12-24, attempt 2 of 2. All ten app rollouts became ready and each new version served traffic. During the rollouts, 161,000 requests completed without a failure or an unannounced connection cut. All 20 WebSockets stayed open and echoed all 3,220 messages. The 1.2.5 control passed its quiet phase and failed all three required comparison phases.

| Run detail | Value |
|---|---|
| Pinned test ref | `0fd97afe0d76cec84b36d80cf70103fcea797f96`, merge of release base `b768847ae` and PR #804 product `6c7c8590dd5b7fe8e8bf6ddc88ade1952a120bae` |
| Daemon tree | `2b8dced1fbc37e0dc6a4566c4b8cd60af1919f02` |
| Product binary SHA-256 | `14edcd0c2f597b45dbfd5dbf923322774ae84299efc06440ed4159ababeba0ec` [GitHub build 51586887040](https://github.com/nabedra/container-apps/actions/runs/51586887040) |
| Alternate version binary SHA-256 | `f00be5a0c7ae5156e2ed5b96252eb754d82426bffe4cb86234f2112b9687f637`. Candidate built as 1.2.7 with the check's version patch. |
| Control binary SHA-256 | `963fdb31d44f769350f47ca3b09485e07d525cefb509152490ffa4e54580485a`, release 1.2.5 at `5deee38c9d8b1dcaa351215aa1e5163ee8bb3224` |
| Test host | AWS `m7i.2xlarge`, Ubuntu 26.04, kernel `7.0.0-1021-aws`, 8 CPUs and 30 GB reported by the OS. One host ran both rounds in 1,451 s including setup. The harness exited 0. [Host report](assets/VING-002/host.json) |

Each round used three controller machines in Docker with one ingress. The load targeted 500 requests/s on new connections and 500 requests/s on 150 kept connections, split across HTTP/1.1 in cleartext, HTTP/1.1 over TLS, and HTTP/2 over TLS. Ten cleartext and ten TLS WebSockets sent one message per second to a separate app outside the rollout. [Frozen rubric](../../../1.2.6/daemon/rubrics/ingress.csv) · [Reading](../../../1.2.6/READINGS.md) · [Check](../../../1.2.6/daemon/helpers/VING-002/EXPECTED.md) · [Attempt 1](../../../1.2.6/daemon/evidence/ingress/VING-002.md)

| Criterion | Observed | Requests | Failed requests or unannounced cuts | WebSocket echoes |
|---|---|---:|---:|---:|
| Product quiet phase | 240 s with all 20 WebSockets open | 239,834 | 0 | 4,780/4,780 |
| (1) Route changes | 60 additions answered 200 and 60 removals answered 404 | 95,000 | 0 | 1,900/1,900 |
| **(2) Rollouts under load** | **10/10 ready and all ten new versions answered. 80,500 requests in each connection group over 161.069 s, about 500 requests/s per group.** | **161,000** | **0** | **3,220/3,220** |
| (3) Certificate changes | 10 uploads, each new certificate presented on the domain | 43,000 | 0 | 860/860 |
| (4) Daemon restarts and stop | Three new main process IDs and a 60.003 s stop | 143,000 | 0 | 2,860/2,860 |
| (5) Ingress version changes | Four verified replacements, from 1.2.6 to 1.2.7 and back twice | 104,001 | 0 | 2,080/2,080 |
| (1)–(5) together | Zero connections refused, reset, or cut without notice. All 20 WebSockets stayed open. | 546,001 | 0 | 10,920/10,920 |
| (6) Ingress killed | Three verified `SIGKILL` recoveries. Zero refused new connections and zero responses on new connections over 2 s. The slowest answer on a new connection was 576 ms. | | | |

In (5), 400 HTTP/1.1 closes and 200 HTTP/2 closes were announced by the protocol. In (6), the killed processes took 53 in-flight requests and 421 kept connections with them. Of those requests, 24 had opened a connection for that request. The latest such connection for each kill opened 20, 22 and 3 ms before its first observed request loss. The losses for each kill fell within 2 ms of one another. There were zero WebSocket events in (6). [Product judgment](assets/VING-002/product-judgment.txt) · [Traffic summaries](assets/VING-002/product-phases.json) · [Recorded actions](assets/VING-002/product-actions.json)

The 1.2.5 quiet phase passed with 239,837 requests, zero failures or cuts, and 4,780/4,780 echoes in 240 s. The pinned check uses Bash's clock for the phase marks, which corrects the late control marker reported in attempt 1. The frozen control requires at least one of (1), (3) and (5) to fail. All three failed. [Control judgment](assets/VING-002/control-judgment.txt) · [Traffic summaries](assets/VING-002/control-phases.json) · [Recorded actions](assets/VING-002/control-actions.json)

| Control phase | Failed requests | Unannounced cuts | WebSocket events |
|---|---:|---:|---:|
| (1) Route changes | 72 | 11,304 | 1,720 |
| (3) Certificate changes | 3 | 942 | 200 |
| (5) Caddy version changes | 2,894 | 378 | 90 |

## Run command

From the tester clone root, using AWS harness commit `7dd29dcde` and the default product and control phases

```sh
git switch --detach 7dd29dcde
AWS_PROFILE=nca-test scripts/aws/check run VING-002 \
  --ref 0fd97afe0d76cec84b36d80cf70103fcea797f96 \
  --out .run/ving002-rollouts-126-final
```
