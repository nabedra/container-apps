# 1.2.5 review

| Metadata | Value |
|---|---|
| Repository | nabedra/container-apps |
| Baseline | Not set. The work starts from 1.2.4 |
| Plan | [plans/1.2.5](../../../../plans/1.2.5/README.md) |
| Rubric frozen | 2026-12-21, before any product code. |

Use case, from [docs/product/USE_CASES.md](../../../product/USE_CASES.md): "I can link a private cluster to my platform and control it from there." VSET-001 serves "I start with one machine and add more."

The owner also changed 26 older records with this release: [what 1.2.5 does to them](../README.md).

## The shape the records assume

The owner makes a token on the platform's website and runs `nca setup <token>` on the first machine. The other machines join as in any cluster.

The cluster calls one HTTPS route of the platform's website. The call carries the answers that are ready, and the website's answer carries the next requests for the `/v3` API. The cluster carries them out on its own API. Nothing else is needed on either side, so it works from a serverless website such as nabedra.com.

A cluster that can be reached from the internet uses the same link, so a platform has one way to control both.

## Records

On 2026-12-24 the fixes of `backlog/1.2.2` were merged in, newest verdicts first: [what was seen on that build](../README.md#with-the-fixes-of-backlog122-merged-in-2026-12-24). VFAST-001 passes there. The table below is of `982a4fc9`.

Each record gets at most two attempts: a fix round that touches it, or a tester's rerun of its check, uses one. The verdicts below are those of 2026-12-23, on the commit that ships: `release/1.2.5` at `982a4fc9`, with the speed work merged (PR #668). Every record was checked once on it, on GitHub runners where its text allows and on the laptop where it names it. The older records checked again have their verdicts in [../README.md](../README.md), and what was decided or found on the way is in [../READINGS.md](../READINGS.md).

Twelve records: [setup.csv](rubrics/setup.csv), [cluster_link.csv](rubrics/cluster_link.csv), [performance.csv](rubrics/performance.csv) and [speed.csv](rubrics/speed.csv). The four of speed.csv were added on 2026-12-22, when the owner made [faster pods and rollouts](../../../../plans/1.2.5/performance.md) part of 1.2.5, before their product code.

| Record | Name | Kind | Status | Note |
|---|---|---|---|---|
| VSET-001 | Two commands build a cluster | use-case | PASS | Every sentence observed on `982a4fc9`, the control included, on a GitHub runner: `nca setup` took 1.7 s and each join 1.6 s. An earlier check found that `nca cluster status` showed no address; PR #623 added it. One attempt used. [Evidence](evidence/setup/VSET-001.md), [readings](../READINGS.md) |
| VLINK-001 | One command sets up the first machine and links the cluster to a website | use-case | PASS | Every sentence observed on `982a4fc9`, the control included, on a GitHub runner: for 16 minutes after setup no port answered from outside and no connection left the cluster except to the platform. An earlier check saw each daemon try the cloud metadata address when it started; PR #651 made it ask only on a cloud. One attempt used. [Evidence](evidence/cluster_link/VLINK-001.md), [readings](../READINGS.md) |
| VLINK-002 | The website can use the whole API through the link | use-case | PASS | Every sentence observed on `982a4fc9`, the control included: 38 requests gave the same statuses direct and through the link, 600 of 600 log lines arrived once and in order, and 19 requests were answered within 1.6 s while one took 20 s. One of the 38 pairs differed in which machine led the cluster, because the leader changed between the two reads; read again back to back it was equal. That second read used one attempt. [Evidence](evidence/cluster_link/VLINK-002.md), [readings](../READINGS.md) |
| VLINK-003 | A link can do only what the owner allowed | invariant | PASS | Every sentence observed on `982a4fc9`, the control included: 390 compared pairs with no unequal status, 100 of 100 requests outside every link refused, and no forged request answered with a `2xx`. For two refused requests the event cursor moved, each time by an event the leader writes on a timer, stamped before the request reached the cluster. [Evidence](evidence/cluster_link/VLINK-003.md), [readings](../READINGS.md) |
| VLINK-004 | The owner can cut a link off at any time | liveness | PASS | Every sentence observed on `982a4fc9` in four scenarios, the control included: the last call came 0.085 s after the removal and none after it, and 707 of 707 requests to the app were answered. [Evidence](evidence/cluster_link/VLINK-004.md) |
| VLINK-005 | A broken link comes back by itself | liveness | PASS | Every sentence observed on `982a4fc9`, the control included, on GitHub runners: the link came back after 2.5 s, 4.1 s, 6.1 s, 15.7 s and 2.6 s in the five scenarios, and none of 11,822 requests to the app failed. An earlier check, on a busy laptop, lost 12 of 2,786 requests in one scenario; why was never established. One attempt used. [Evidence](evidence/cluster_link/VLINK-005.md), [readings](../READINGS.md) |
| VLINK-006 | A change is made at most once, and never late | invariant | PASS | Every sentence observed on `982a4fc9`, the control included, on a GitHub runner, in an in-process cluster as the record asks: 2,000 writes each made one change and 400 expired deploys were refused. An earlier check found a deploy carried out late when the website's answer travelled for 20 s; PR #634 fixed it. One attempt used. [Evidence](evidence/cluster_link/VLINK-006.md), [readings](../READINGS.md) |
| VLINK-007 | The website gets an answer quickly | use-case | PASS | Every sentence observed on `982a4fc9`, the control included: 95% of the answers within 1.88 s (bound 3 s) and 0.16 s (bound 0.5 s), 150 and 10 calls in 5 idle minutes (bounds 150 and 12). Every part began at a load below 8. [Evidence](evidence/performance/VLINK-007.md), [readings](../READINGS.md) |
| VFAST-001 | A pod is ready in 200 ms when the image is on the machine | use-case | FAIL | On `982a4fc9`, on a quiet laptop, half of the pods were ready after 0.259 s on a first deploy and after 0.213 s for one more pod, against 0.200 s. The bound for 95% of the pods, 0.400 s, held (0.308 s and 0.228 s), and so did every other sentence; the 1.2.4 build took 0.811 s and 0.494 s. The fastest of the 210 first deploys took 0.235 s. A first run, on a busy laptop, judged nothing; the second used one attempt. [Evidence](evidence/speed/VFAST-001.md), [readings](../READINGS.md) |
| VFAST-002 | A rollout takes as long for 12 pods as for one | use-case | PASS | Every sentence observed on `982a4fc9`, the control included: all 12 new pods were ready 1.0 s after the deploy, the last old container was gone after 11.9 s and none of 1,505 requests failed; a version that exits at once was reported failed after 12.2 s; with room for only 2 extra pods the rollout took 64.5 s. The 1.2.4 build took 141.7 s. Another project's compile jobs ran on the laptop meanwhile, which can only slow a rollout. [Evidence](evidence/speed/VFAST-002.md), [readings](../READINGS.md) |
| VFAST-003 | A thousand apps do not slow the cluster down | use-case | PASS | Every sentence observed on `982a4fc9`, the control included, on a GitHub runner: with 1,000 apps at zero pods a pod starts as fast as without them (0.94 times), and the idle daemon uses 0.78 times the CPU and 36.2 MB more memory (bound 40 MB). The memory was read at the end of the 60 idle seconds, as fixed before the run; right after the deploys it was 46.8 MB more. The 1.2.4 build used 7.0 times the CPU. [Evidence](evidence/speed/VFAST-003.md), [readings](../READINGS.md) |
| VFAST-005 | A ready pod gets traffic at once, on every machine | use-case | PASS | Every sentence observed on `982a4fc9`, the control included, on a GitHub runner: 95% of 40 pods got their first answer within 0.072 s of being ready (bound 0.3 s), and a pod that stopped being ready got its last request within 0.3 s in 20 of 20 cases. The 1.2.4 build took 0.482 s. [Evidence](evidence/speed/VFAST-005.md), [readings](../READINGS.md) |

## Decided by the owner on 2026-12-21

- The scopes of API keys are enough. There is no finer limit, such as which image repositories or domains a platform may use.
- The simplest implementation that lets nabedra.com control the cluster.
- One token from the website and one command on the first controller. The rest is the normal setup. `nca setup` without a token creates an ordinary cluster. It replaces `nca init` and `nca install`, which are deleted.
- The cluster is either in a private network that can only reach the platform, or public. Its apps are served to their users straight from the cluster, by the domain attached on the platform.

## Chosen while writing

The owner has not confirmed these one by one.

- Five things are outside every link, `admin` included (VLINK-003). With an API key, a backup or a controller of its own, a platform would keep access after the owner cut it off.
- A restored backup brings back no link (VLINK-004). An old backup would otherwise bring back a link the owner had removed.
- The token is swapped for a key the cluster makes itself (VLINK-001). A token typed in a command stays in the shell's history, so it must be worthless afterwards. This one was added at the freeze.
- No streams through the link (VLINK-002). The website asks for new log lines instead.

## Not covered

- The website's side: keeping one customer's requests and answers apart from another's, and who may send which request. That belongs to the platform. For Nabedra it is in the records of `nabedra-web`.
- The traffic of the apps. It goes from their domain to the cluster's ingress and never through the link.
- Networks that only let traffic out through an HTTP proxy.

## Decided by the owner on 2026-12-22

- VFAST-004, "A slow registry delays only its own app", is withdrawn before any check of it ran. It said that an app deployed by tag waits for its registry and goes on by itself. A deploy looks its tags up before anything is stored, so a slow registry fails that one call and there is no app that could wait. The number is not used again.
