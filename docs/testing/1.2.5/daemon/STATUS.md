# 1.2.5 review

| Metadata | Value |
|---|---|
| Repository | nabedra/container-apps |
| Baseline | Not set. The work starts after 1.2.4 |
| Plan | Not written |
| Rubric frozen | No. The owner reads it first. |

Use case, from [docs/product/USE_CASES.md](../../../product/USE_CASES.md): "I can link a private cluster to my platform and control it from there."

## The shape the records assume

The cluster calls one HTTPS route of the platform's website. The call carries the answers that are ready, and the website's answer carries the next requests for the `/v3` API. The cluster carries them out on its own API. Nothing else is needed on either side, so it works from a serverless website such as nabedra.com.

A cluster that can be reached from the internet uses the same link, so a platform has one way to control both.

## Records

Seven records: [cluster_link.csv](rubrics/cluster_link.csv) and [performance.csv](rubrics/performance.csv).

| Record | Name | Kind | Status | Note |
|---|---|---|---|---|
| VLINK-001 | One command links a cluster to a website, with no open port | use-case | PENDING | No check has run. |
| VLINK-002 | The website can use the whole API through the link | use-case | PENDING | No check has run. |
| VLINK-003 | A link can do only what the owner allowed | invariant | PENDING | No check has run. |
| VLINK-004 | The owner can cut a link off at any time | liveness | PENDING | No check has run. |
| VLINK-005 | A broken link comes back by itself | liveness | PENDING | No check has run. |
| VLINK-006 | A change is made at most once, and never late | invariant | PENDING | No check has run. |
| VLINK-007 | The website gets an answer quickly | use-case | PENDING | No check has run. |

## Decided by the owner on 2026-12-21

- The scopes of API keys are enough. There is no finer limit, such as which image repositories or domains a platform may use.
- The simplest implementation that lets nabedra.com control the cluster.
- The cluster is either in a private network that can only reach the platform, or public.

## Proposed, until the owner has read them

- Five things are outside every link, `admin` included (VLINK-003). With an API key, a backup or a controller of its own, a platform would keep access after the owner cut it off.
- A restored backup brings back no link (VLINK-004). An old backup would otherwise bring back a link the owner had removed.
- No streams through the link (VLINK-002). The website asks for new log lines instead.

## Not covered

- The website's side: keeping one customer's requests and answers apart from another's, and who may send which request. That belongs to the platform. For Nabedra it is in the records of `nabedra-web`.
- The traffic of the apps. It goes from their domain to the cluster's ingress and never through the link.
- Networks that only let traffic out through an HTTP proxy.
