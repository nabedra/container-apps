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

Each record gets at most two attempts: a fix round that touches it, or a tester's rerun of its check, uses one. The verdicts below are those of 2026-12-22, before the speed work for 1.2.5 is merged; every record is checked once more on the commit that ships. The eight older records checked again have their verdicts in [../README.md](../README.md).

Twelve records: [setup.csv](rubrics/setup.csv), [cluster_link.csv](rubrics/cluster_link.csv), [performance.csv](rubrics/performance.csv) and [speed.csv](rubrics/speed.csv). The four of speed.csv were added on 2026-12-22, when the owner made [faster pods and rollouts](../../../../plans/1.2.5/performance.md) part of 1.2.5, before their product code.

| Record | Name | Kind | Status | Note |
|---|---|---|---|---|
| VSET-001 | Two commands build a cluster | use-case | PASS | Every sentence observed on `3b5e15ad`, the control included, on a GitHub runner. The first check found that `nca cluster status` showed no address; PR #623 added it and the second check saw it. One attempt used. [Evidence](evidence/setup/VSET-001.md), [readings](../READINGS.md) |
| VLINK-001 | One command sets up the first machine and links the cluster to a website | use-case | PARTIAL_PASS | Every sentence observed on `8a44782f`, the control included, except one clause of (4): each daemon tries the cloud metadata address `169.254.169.254:80` once when it starts, with or without a link. The firewall let none through. PR #651 makes the daemon ask that address only on a cloud; not checked since. One attempt used. [Evidence](evidence/cluster_link/VLINK-001.md), [readings](../READINGS.md) |
| VLINK-002 | The website can use the whole API through the link | use-case | PASS | Every sentence observed on `8a44782f`, the control included: 38 requests gave the same answers direct and through the link, and 19 requests were answered within 1.5 s while one took 20 s. [Evidence](evidence/cluster_link/VLINK-002.md), [readings](../READINGS.md) |
| VLINK-003 | A link can do only what the owner allowed | invariant | PASS | Every sentence observed on `8a44782f`, the control included: 390 compared pairs with no unequal status, and 100 of 100 requests outside every link refused. For one of 202 refused writes the event cursor moved, by a timer event of an idle machine. [Evidence](evidence/cluster_link/VLINK-003.md), [readings](../READINGS.md) |
| VLINK-004 | The owner can cut a link off at any time | liveness | PASS | Every sentence observed on `8a44782f` in four scenarios, the control included: no call and no change after the removal. [Evidence](evidence/cluster_link/VLINK-004.md) |
| VLINK-005 | A broken link comes back by itself | liveness | PARTIAL_PASS | Every time bound held on `8a44782f` (3.9 s, 4.3 s, 6.1 s, 14.8 s, 3.5 s) and the control was caught. "No request to the app failed" was false in one scenario of five: 12 of 2,786 requests timed out on a busy laptop, and the same timeouts appeared with no fault injected. That scenario, run once more on a GitHub runner at `0d32e205`, lost none of 2,872; why the 12 failed is not established. One attempt used. [Evidence](evidence/cluster_link/VLINK-005.md), [readings](../READINGS.md) |
| VLINK-006 | A change is made at most once, and never late | invariant | PASS | Every sentence observed on `3b5e15ad`, the control included, on a GitHub runner: 2,000 writes each made one change and 400 expired deploys were refused. The first check found a deploy carried out late when the website's answer travelled for 20 s; PR #634 fixed it and the second check saw it refused. One attempt used. [Evidence](evidence/cluster_link/VLINK-006.md), [readings](../READINGS.md) |
| VLINK-007 | The website gets an answer quickly | use-case | PASS | Every sentence observed on `8a44782f`, the control included: 95% of the answers within 1.98 s (bound 3 s) and 0.16 s (bound 0.5 s), 150 and 11 calls in 5 idle minutes (bounds 150 and 12). One idle part began at a load of 11.7; the timed parts began below 8. [Evidence](evidence/performance/VLINK-007.md), [readings](../READINGS.md) |
| VFAST-001 | A pod is ready in 200 ms when the image is on the machine | use-case | PENDING | No check has run. |
| VFAST-002 | A rollout takes as long for 12 pods as for one | use-case | PENDING | No check has run. |
| VFAST-003 | A thousand apps do not slow the cluster down | use-case | PENDING | No check has run. |
| VFAST-005 | A ready pod gets traffic at once, on every machine | use-case | PENDING | No check has run. |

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
