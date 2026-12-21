# 1.2.5 review

| Metadata | Value |
|---|---|
| Repository | nabedra/container-apps |
| Baseline | Not set. The work starts after 1.2.4 |
| Plan | Not written |
| Rubric frozen | No. The owner reads it first. |

Use case, from [docs/product/USE_CASES.md](../../../product/USE_CASES.md): "I can link a private cluster to my platform and control it from there."

A cluster opens the link from the inside, and the platform uses the normal `/v3` API through it. NCA ships both ends.

## Records

Eight records: [cluster_link.csv](rubrics/cluster_link.csv) and [performance.csv](rubrics/performance.csv).

| Record | Name | Kind | Status | Note |
|---|---|---|---|---|
| VLINK-001 | One command links a cluster that accepts no connections | use-case | PENDING | No check has run. |
| VLINK-002 | The platform gets the same API as a direct client | use-case | PENDING | No check has run. |
| VLINK-003 | A link can do only what the owner allowed | invariant | PENDING | No check has run. |
| VLINK-004 | The owner can cut a link off at any time | liveness | PENDING | No check has run. |
| VLINK-005 | A broken link comes back by itself | liveness | PENDING | No check has run. |
| VLINK-006 | A change cut off by a broken link is made at most once, and never later | invariant | PENDING | No check has run. |
| VLINK-007 | One cluster's link never reaches another cluster | invariant | PENDING | No check has run. |
| VLINK-008 | A call through the link stays quick beside many links and streams | use-case | PENDING | No check has run. |

## Decided while writing

These are proposals until the owner has read them.

- Five things are outside every link, `admin` included (VLINK-003). With an API key, a backup or a controller of its own, a platform would keep access after the owner cut it off.
- A restored backup brings back no link (VLINK-004). An old backup would otherwise bring back a link the owner had removed.
- A call to a disconnected cluster fails at once and is never kept (VLINK-006). A deploy that arrives hours later could undo a newer one.
- The records don't say how messages travel. They only require outgoing HTTPS, so a kept-open connection and long polling can both pass.

## Not covered

- Limits finer than the API key scopes, such as which image repositories or domains a platform may use.
- Networks that only let traffic out through an HTTP proxy.
- More than one platform end behind one URL.
