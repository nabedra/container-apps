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

Thirteen records: [setup.csv](rubrics/setup.csv), [cluster_link.csv](rubrics/cluster_link.csv), [performance.csv](rubrics/performance.csv) and [speed.csv](rubrics/speed.csv). The five of speed.csv were added on 2026-12-22, when the owner made [faster pods and rollouts](../../../../plans/1.2.5/performance.md) part of 1.2.5, before their product code.

| Record | Name | Kind | Status | Note |
|---|---|---|---|---|
| VSET-001 | Two commands build a cluster | use-case | PENDING | No check has run. |
| VLINK-001 | One command sets up the first machine and links the cluster to a website | use-case | PENDING | No check has run. |
| VLINK-002 | The website can use the whole API through the link | use-case | PENDING | No check has run. |
| VLINK-003 | A link can do only what the owner allowed | invariant | PENDING | No check has run. |
| VLINK-004 | The owner can cut a link off at any time | liveness | PENDING | No check has run. |
| VLINK-005 | A broken link comes back by itself | liveness | PENDING | No check has run. |
| VLINK-006 | A change is made at most once, and never late | invariant | PENDING | No check has run. |
| VLINK-007 | The website gets an answer quickly | use-case | PENDING | No check has run. |
| VFAST-001 | A pod is ready in 200 ms when the image is on the machine | use-case | PENDING | No check has run. |
| VFAST-002 | A rollout takes as long for 12 pods as for one | use-case | PENDING | No check has run. |
| VFAST-003 | A thousand apps do not slow the cluster down | use-case | PENDING | No check has run. |
| VFAST-004 | A slow registry delays only its own app | invariant | PENDING | Not to be checked as written: it rests on a wrong assumption. The record says an app deployed by tag waits for its registry and goes on by itself. The product resolves the tag before it stores the deploy, so the call fails after at most 60 s and no app exists that could wait. Proposed to the owner: withdraw it. |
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
