| # | Call | Request | R | I | D | A | Order | Documents | Gate in the daemon |
|---|---|---|---|---|---|---|---|---|---|
| 1 | `cluster.status` | `GET /v3/cluster/status` | o | o | F | o |  | docs/api/v2.md:162, docs/api/v2.md:756 (R I); docs/api/v3.md:95 | mod.rs:283-289 |
| 2 | `cluster.resources` | `GET /v3/cluster/resources` | o | o | F | o |  | docs/api/v2.md:162, docs/api/v2.md:757 (R I); docs/api/v3.md:95 | mod.rs:283-289 |
| 3 | `cluster.metrics` | `GET /v3/cluster/metrics` | o | F | F | o |  | docs/api/v2.md:758 (R); docs/api/v3.md:46 (read keys: ordinary reads) | mod.rs:290 |
| 4 | `cluster.watch` | `GET /v3/events` | o | F | F | o |  | docs/api/v2.md:162 (infrastructure: no events), docs/api/v2.md:761 (R) | mod.rs:290 |
| 5 | `deploy[app, env]` | `POST /v3/deploy` | F | F | o | o |  | docs/api/v3.md:50, :73 (deploy keys change code and literal environment) | mod.rs:301 for R I; mod.rs:554-562 + v3.rs:77-112, v3.rs:114-137 + batch.rs:46-59 for D |
| 6 | `deploy[app, dry_run]` | `POST /v3/deploy` | F | F | o | o |  | docs/api/v3.md:50 (deploy and preview) | mod.rs:301 for R I; mod.rs:554-562 + v3.rs:77-112 for D |
| 7 | `deploy[job, env]` | `POST /v3/deploy` | F | F | o | o |  | docs/api/v3.md:73 (workloads such as job/report) | mod.rs:301 for R I; mod.rs:554-562 + v3.rs:77-112, v3.rs:114-137 + batch.rs:46-59 for D |
| 8 | `deploy[webhook]` | `POST /v3/deploy` | F | F | F | o |  | docs/api/v3.md:73 (workloads only; plans/1.2.0/cluster.md:129 denies webhooks) | mod.rs:301 for R I; v3.rs:114-137 + batch.rs:46-59 for D (webhook/ is not a grant) |
| 9 | `deploy[prices]` | `POST /v3/deploy` | F | F | F | o |  | docs/api/v3.md:73; plans/1.2.0/cluster.md:129 denies prices | mod.rs:301 for R I; v3.rs:114-137 + batch.rs:46-59 for D |
| 10 | `deploy[machine_scale]` | `POST /v3/deploy` | F | F | F | o |  | docs/api/v3.md:73 (existing allowed ordinary workloads only) | mod.rs:301 for R I; v3.rs:114-137 + batch.rs:46-59 for D |
| 11 | `deploy[app outside the grant]` | `POST /v3/deploy` | F | F | F | o |  | docs/api/v3.md:50, :73 (existing allowed workloads only) | mod.rs:301 for R I; v3.rs:114-137 + batch.rs:46-59 for D (workload outside token scope) |
| 12 | `deploy[app connects_to]` | `POST /v3/deploy` | F | F | F | o |  | docs/api/v3.md:73 (they cannot change grant topology) | mod.rs:301 for R I; v3.rs:114-137 + batch.rs:46-59 for D (deployment exceeds workload scope) |
| 13 | `deploy[new app]` | `POST /v3/deploy` | F | F | F | o |  | docs/api/v3.md:50 (existing allowed workloads only) | mod.rs:301 for R I; v3.rs:114-137 + batch.rs:46-59 for D |
| 14 | `apps.list` | `GET /v3/apps` | o | F | F | o |  | docs/api/v3.md:52, :46; docs/api/v2.md:769 | mod.rs:290 |
| 15 | `apps.get[web]` | `GET /v3/apps/{id}` | o | F | o | o |  | docs/api/v3.md:52 (deploy keys can get their app) | mod.rs:290; mod.rs:554-562 + v3.rs:77-112 |
| 16 | `apps.get[outside the grant]` | `GET /v3/apps/{id}` | o | F | F | o |  | docs/api/v3.md:52 (only their app) | mod.rs:290; mod.rs:554-562 + v3.rs:77-112 (workload outside token scope) |
| 17 | `apps.status` | `GET /v3/apps/{id}/status` | o | F | o | o |  | docs/api/v3.md:52 (deploy keys can get their app and status) | mod.rs:290; mod.rs:554-562 + v3.rs:77-112 |
| 18 | `apps.pods` | `GET /v3/apps/{id}/pods` | o | F | F | o |  | docs/api/v3.md:52 | mod.rs:290 |
| 19 | `apps.metrics` | `GET /v3/apps/{id}/metrics` | o | F | F | o |  | docs/api/v3.md:52 | mod.rs:290 |
| 20 | `apps.history` | `GET /v3/apps/{id}/history` | o | F | F | o |  | docs/api/v3.md:52 | mod.rs:290 |
| 21 | `apps.sources` | `GET /v3/apps/{id}/sources` | o | F | F | o |  | docs/api/v3.md:52 | mod.rs:290 |
| 22 | `apps.logs` | `GET /v3/apps/{id}/logs` | o | F | F | o |  | docs/api/v3.md:52 | mod.rs:290 |
| 23 | `apps.stop` | `POST /v3/apps/{id}:stop` | F | F | F | o |  | docs/api/v3.md:53 (admin) | mod.rs:301 |
| 24 | `apps.start` | `POST /v3/apps/{id}:start` | F | F | F | o |  | docs/api/v3.md:53 (admin) | mod.rs:301 |
| 25 | `apps.restart` | `POST /v3/apps/{id}:restart` | F | F | F | o |  | docs/api/v3.md:53 (admin) | mod.rs:301 |
| 26 | `apps.rollback` | `POST /v3/apps/{id}:rollback` | F | F | F | o |  | docs/api/v3.md:53 (admin) | mod.rs:301 |
| 27 | `apps.metrics_push` | `POST /v3/apps/{id}/metrics` | F | F | F | o |  | docs/api/v2.md:779 (A) | mod.rs:301 |
| 28 | `apps.set_max_runtime` | `POST /v3/apps/{id}:set-max-runtime` | F | F | F | o |  | docs/api/v3.md:53 (admin) | mod.rs:301 |
| 29 | `apps.remove` | `DELETE /v3/apps/{id}` | F | F | F | o | last (removal) | docs/api/v3.md:54 (admin) | mod.rs:301 |
| 30 | `jobs.list` | `GET /v3/jobs` | o | F | F | o |  | docs/api/v3.md:55 | mod.rs:290 |
| 31 | `jobs.get[job]` | `GET /v3/jobs/{id}` | o | F | o | o |  | docs/api/v3.md:55 (deploy keys can get their job) | mod.rs:290; mod.rs:554-562 + v3.rs:77-112 |
| 32 | `jobs.run` | `POST /v3/jobs/{id}/runs` | F | F | F | o |  | docs/api/v3.md:56 (admin) | mod.rs:301 |
| 33 | `jobs.pause` | `POST /v3/jobs/{id}:pause` | F | F | F | o |  | docs/api/v3.md:56 (admin) | mod.rs:301 |
| 34 | `jobs.resume` | `POST /v3/jobs/{id}:resume` | F | F | F | o |  | docs/api/v3.md:56 (admin) | mod.rs:301 |
| 35 | `jobs.remove` | `DELETE /v3/jobs/{id}` | F | F | F | o | last (removal) | docs/api/v3.md:56 (admin) | mod.rs:301 |
| 36 | `jobs.runs.list` | `GET /v3/runs` | o | F | F | o |  | docs/api/v3.md:57 (read) | mod.rs:290 |
| 37 | `jobs.runs.get` | `GET /v3/runs/{id}` | o | F | F | o |  | docs/api/v3.md:57 | mod.rs:290 |
| 38 | `jobs.runs.logs` | `GET /v3/runs/{id}/logs` | o | F | F | o |  | docs/api/v3.md:57 | mod.rs:290 |
| 39 | `jobs.runs.wait` | `GET /v3/runs/{id}` | o | F | F | o |  | docs/api/v3.md:57 (polls GET /v3/runs/{id}) | mod.rs:290 |
| 40 | `jobs.runs.cancel` | `POST /v3/runs/{id}:cancel` | F | F | F | o |  | docs/api/v3.md:58 (admin) | mod.rs:301 |
| 41 | `machines.list` | `GET /v3/machines` | o | o | F | o |  | docs/api/v3.md:64 (read or infrastructure) | mod.rs:283-289 |
| 42 | `machines.get` | `GET /v3/machines/{id}` | o | o | F | o |  | docs/api/v3.md:64 | mod.rs:283-289 |
| 43 | `machines.metrics` | `GET /v3/machines/{id}/metrics` | o | o | F | o |  | docs/api/v3.md:64 | mod.rs:283-289 |
| 44 | `machines.pods` | `GET /v3/machines/{id}/pods` | o | o | F | o |  | docs/api/v3.md:64 | mod.rs:283-289 |
| 45 | `machines.drain_status` | `GET /v3/machines/{id}/drain` | o | o | F | o |  | docs/api/v3.md:64 | mod.rs:283-289 |
| 46 | `machines.invite[worker]` | `POST /v3/machines:invite` | F | o | F | o |  | docs/api/v3.md:63 (infrastructure may invite workers) | mod.rs:296 + scope.rs:102-115 |
| 47 | `machines.invite[controller]` | `POST /v3/machines:invite` | F | F | F | o |  | docs/api/v3.md:63; docs/api/v2.md:162 (no controller invites) | mod.rs:296 + scope.rs:102-115 |
| 48 | `machines.label` | `POST /v3/machines/{id}:label` | F | F | F | o |  | docs/api/v2.md:162 (nothing else); docs/api/v2.md:803 (A) | mod.rs:301 |
| 49 | `machines.drain[controller]` | `POST /v3/machines/{id}:drain` | F | F | F | - | last (spare worker) | docs/api/v3.md:65 (infrastructure for workers); docs/api/v2.md:162 (no voter removal) | mod.rs:297 + scope.rs:117-130 |
| 50 | `machines.remove[controller]` | `DELETE /v3/machines/{id}` | F | F | F | - | last (spare worker) | docs/api/v3.md:65; docs/api/v2.md:162 (no voter removal) | mod.rs:298 + scope.rs:117-130 |
| 51 | `machines.drain[worker]` | `POST /v3/machines/{id}:drain` | F | o | F | o | last (spare worker) | docs/api/v3.md:65 (infrastructure for workers) | mod.rs:297 + scope.rs:117-130 |
| 52 | `machines.remove[worker]` | `DELETE /v3/machines/{id}` | F | o | F | o | last (spare worker) | docs/api/v3.md:65 | mod.rs:298 + scope.rs:117-130 |
| 53 | `volumes.list` | `GET /v3/volumes` | o | o | F | o |  | docs/api/v3.md:59 (read or infrastructure) | mod.rs:283-289 |
| 54 | `volumes.get` | `GET /v3/volumes/{id}` | o | o | F | o |  | docs/api/v3.md:59 (the record's volumes.status; README: RES-018 reading) | mod.rs:283-289 |
| 55 | `volumes.remove` | `DELETE /v3/volumes/{id}` | F | F | F | o | last (removal) | docs/api/v3.md:60 (admin) | mod.rs:301 |
| 56 | `volumes.done` | `POST /v3/volumes/{id}:done` | F | o | F | o | last (volume answer) | docs/api/v3.md:61 (infrastructure) | mod.rs:299 |
| 57 | `volumes.failed` | `POST /v3/volumes/{id}:failed` | F | o | F | o | last (volume answer) | docs/api/v3.md:61 (infrastructure) | mod.rs:299 |
| 58 | `secrets.list` | `GET /v3/secrets` | o | F | F | o |  | docs/api/v2.md:162 (no secrets), docs/api/v2.md:930 (R); docs/api/v3.md:95 | mod.rs:290 |
| 59 | `secrets.get` | `GET /v3/secrets/{id}` | o | F | F | o |  | docs/api/v2.md:162, docs/api/v2.md:931 (R) | mod.rs:290 |
| 60 | `secrets.set` | `PUT /v3/secrets/{id}` | F | F | F | o |  | docs/api/v2.md:932 (A); docs/api/v3.md:95 | mod.rs:301 |
| 61 | `secrets.remove` | `DELETE /v3/secrets/{id}` | F | F | F | o | last (removal) | docs/api/v2.md:934 (A) | mod.rs:301 |
| 62 | `tokens.list` | `GET /v3/tokens` | F | F | F | o |  | docs/api/v3.md:46 (token inventory requires admin); docs/api/v2.md:161 | mod.rs:282 |
| 63 | `tokens.create` | `POST /v3/tokens` | F | F | F | o |  | docs/api/v3.md:62 (admin) | mod.rs:301 |
| 64 | `tokens.revoke` | `DELETE /v3/tokens/{id}` | F | F | F | o | last (removal) | docs/api/v2.md:909 (A) | mod.rs:301 |
| 65 | `usage.query` | `GET /v3/usage` | o | F | F | o |  | docs/api/v3.md:46 (usage queries), docs/api/v2.md:986 | mod.rs:290 |
| 66 | `usage.costs` | `POST /v3/usage:costs` | o | F | F | o |  | docs/api/v2.md:161 (plus POST usage:costs, a read), docs/api/v2.md:987 | mod.rs:295 |
| 67 | `prices.get` | `GET /v3/prices` | o | F | F | o |  | docs/api/v2.md:988 (R) | mod.rs:290 |
| 68 | `prices.remove` | `DELETE /v3/prices` | F | F | F | o | last (removal) | docs/api/v2.md:990 (A) | mod.rs:301 |
| 69 | `webhooks.list` | `GET /v3/webhooks` | o | F | F | o |  | docs/api/v2.md:975 (R) | mod.rs:290 |
| 70 | `webhooks.get` | `GET /v3/webhooks/{id}` | o | F | F | o |  | docs/api/v2.md:976 (R) | mod.rs:290 |
| 71 | `webhooks.deliveries` | `GET /v3/webhooks/{id}/deliveries` | o | F | F | o |  | docs/api/v2.md:980 (R) | mod.rs:290 |
| 72 | `webhooks.test` | `POST /v3/webhooks/{id}:test` | F | F | F | o |  | docs/api/v2.md:979 (A) | mod.rs:301 |
| 73 | `webhooks.remove` | `DELETE /v3/webhooks/{id}` | F | F | F | o | last (removal) | docs/api/v2.md:978 (A) | mod.rs:301 |
| 74 | `certificates.list` | `GET /v3/certificates` | o | F | F | o |  | docs/api/v3.md:69, :176 (deploy keys, infrastructure keys and join tokens get 403 on all four) | mod.rs:290 |
| 75 | `certificates.get` | `GET /v3/certificates/{id}` | o | F | F | o |  | docs/api/v3.md:70 | mod.rs:290 |
| 76 | `certificates.add` | `POST /v3/certificates` | F | F | F | o |  | docs/api/v3.md:68 (admin) | mod.rs:301 |
| 77 | `certificates.remove` | `DELETE /v3/certificates/{id}` | F | F | F | o | last (removal) | docs/api/v3.md:71 (admin) | mod.rs:301 |
| 78 | `machine_scale.get` | `GET /v3/machine-scale` | o | o | F | o |  | docs/api/v3.md:66 (read or infrastructure) | mod.rs:283-289 |
| 79 | `machine_scale.remove` | `DELETE /v3/machine-scale` | F | F | F | o | last (removal) | docs/api/v3.md:67 (admin) | mod.rs:301 |

79 rows, 67 SDK methods. Per key: read: 37 permitted, 42 refused; infrastructure: 15 permitted, 64 refused; deploy: 6 permitted, 73 refused; admin: 77 permitted, 0 refused, 2 not run.

o = succeeds; F = exactly ForbiddenError, code forbidden, status 403, a request id, 1 request; - = not run.
Gate names are lines of `daemon/src/api/v2/mod.rs` (and `scope.rs`, `v3.rs`, `state/batch.rs`) at commit `99c364ed`.
