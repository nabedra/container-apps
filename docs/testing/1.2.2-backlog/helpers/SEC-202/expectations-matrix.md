| # | Row | Request | R | I | D | A | Admin order | Documents | Gate |
|---|---|---|---|---|---|---|---|---|---|
| 1 | `info` | `GET /v3/info` | o | o | o | o |  | v3.md:52 (D: PYSEC-010 E6), v3.md:95 | mod.rs RI; v3.rs D |
| 2 | `cluster.status` | `GET /v3/cluster/status` | o | o | F | o |  | v2.md:162, :756 (R I) | RI |
| 3 | `cluster.resources` | `GET /v3/cluster/resources` | o | o | F | o |  | v2.md:162, :757 (R I) | RI |
| 4 | `cluster.metrics` | `GET /v3/cluster/metrics` | o | F | F | o |  | v3.md:46 (read keys: ordinary reads), v2.md:758 (R) | R |
| 5 | `events` | `GET /v3/events?limit=5` | o | F | F | o |  | v2.md:162 (infrastructure: no events), :761 (R) | R |
| 6 | `events.follow` | `GET /v3/events?follow=true` | o | F | F | o |  | v2.md:761 (R) | R |
| 7 | `backup` | `GET /v3/backup` | F | F | F | o |  | v3.md:46 (backup requires admin) | A |
| 8 | `restore-authority` | `GET /v3/restore-authority` | F | F | F | o |  | v3.md:46 (restore authority requires admin) | A |
| 9 | `deployments.get` | `GET /v3/deployments/{dep}` | o | F | o | o |  | v3.md:51 (deploy keys limited to the authorized batch) | R; v3.rs D |
| 10 | `apps.list` | `GET /v3/apps` | o | F | F | o |  | v3.md:52 | R |
| 11 | `apps.get` | `GET /v3/apps/{a}` | o | F | o | o |  | v3.md:52 (deploy keys can get their app) | R; v3.rs D |
| 12 | `apps.status` | `GET /v3/apps/{a}/status` | o | F | o | o |  | v3.md:52 (and status) | R; v3.rs D |
| 13 | `apps.pods` | `GET /v3/apps/{a}/pods` | o | F | F | o |  | v3.md:52 | R |
| 14 | `apps.logs` | `GET /v3/apps/{a}/logs?tail=5` | o | F | F | o |  | v3.md:52 (pod logs) | R |
| 15 | `apps.metrics` | `GET /v3/apps/{a}/metrics` | o | F | F | o |  | v3.md:52 | R |
| 16 | `apps.history` | `GET /v3/apps/{a}/history` | o | F | F | o |  | v3.md:52 | R |
| 17 | `apps.sources` | `GET /v3/apps/{a}/sources` | o | F | F | o |  | v3.md:52 | R |
| 18 | `machines.list` | `GET /v3/machines` | o | o | F | o |  | v3.md:64 (read or infrastructure) | RI |
| 19 | `machines.get` | `GET /v3/machines/{m_ctl}` | o | o | F | o |  | v3.md:64 | RI |
| 20 | `machines.metrics` | `GET /v3/machines/{m_ctl}/metrics` | o | o | F | o |  | v3.md:64 | RI |
| 21 | `machines.pods` | `GET /v3/machines/{m_ctl}/pods` | o | o | F | o |  | v3.md:64 | RI |
| 22 | `machines.drain-status` | `GET /v3/machines/{m_ctl}/drain` | o | o | F | o |  | v3.md:64 | RI |
| 23 | `volumes.list` | `GET /v3/volumes` | o | o | F | o |  | v3.md:59 (read or infrastructure) | RI |
| 24 | `volumes.get` | `GET /v3/volumes/{vol_get}` | o | o | F | o |  | v3.md:59 | RI |
| 25 | `secrets.list` | `GET /v3/secrets` | o | F | F | o |  | v2.md:162 (no secrets), :930 (R) | R |
| 26 | `secrets.get` | `GET /v3/secrets/{s1}` | o | F | F | o |  | v2.md:162, :931 (R) | R |
| 27 | `tokens.list` | `GET /v3/tokens` | F | F | F | o |  | v3.md:46 (token inventory requires admin) | A |
| 28 | `certificates.list` | `GET /v3/certificates` | o | F | F | o |  | v3.md:69, :176 | R |
| 29 | `certificates.get` | `GET /v3/certificates/{cert}` | o | F | F | o |  | v3.md:70, :176 | R |
| 30 | `jobs.list` | `GET /v3/jobs` | o | F | F | o |  | v3.md:55 | R |
| 31 | `jobs.get` | `GET /v3/jobs/{j}` | o | F | o | o |  | v3.md:55 (deploy keys can get their job) | R; v3.rs D |
| 32 | `runs.list` | `GET /v3/runs` | o | F | F | o |  | v3.md:57 (read) | R |
| 33 | `runs.get` | `GET /v3/runs/{run_done}` | o | F | F | o |  | v3.md:57 | R |
| 34 | `runs.logs` | `GET /v3/runs/{run_done}/logs` | o | F | F | o |  | v3.md:57 | R |
| 35 | `webhooks.list` | `GET /v3/webhooks` | o | F | F | o |  | v2.md:975 (R) | R |
| 36 | `webhooks.get` | `GET /v3/webhooks/{h}` | o | F | F | o |  | v2.md:976 (R) | R |
| 37 | `webhooks.deliveries` | `GET /v3/webhooks/{h}/deliveries` | o | F | F | o |  | v2.md:980 (R) | R |
| 38 | `machine-scale.get` | `GET /v3/machine-scale` | o | o | F | o |  | v3.md:66 (read or infrastructure) | RI |
| 39 | `deploy[app env]` | `POST /v3/deploy` | F | F | o | o |  | v3.md:50, :73 (code and literal environment) | A; v3.rs D |
| 40 | `deploy[app dry_run]` | `POST /v3/deploy` | F | F | o | o |  | v3.md:50 (deploy and preview) | A; v3.rs D |
| 41 | `deploy[job env]` | `POST /v3/deploy` | F | F | o | o |  | v3.md:73 (workloads such as job/report) | A; v3.rs D |
| 42 | `deploy[webhook]` | `POST /v3/deploy` | F | F | F | o |  | v3.md:73 (workloads only) | A; v3.rs D |
| 43 | `deploy[machine_scale]` | `POST /v3/deploy` | F | F | F | o |  | v3.md:73 (existing allowed ordinary workloads only) | A; v3.rs D |
| 44 | `deploy[app outside the grant]` | `POST /v3/deploy` | F | F | F | o |  | v3.md:50, :73 | A; v3.rs D |
| 45 | `deploy[new app]` | `POST /v3/deploy` | F | F | F | o |  | v3.md:50 (existing allowed workloads only) | A; v3.rs D |
| 46 | `apps.stop` | `POST /v3/apps/{a}:stop` | F | F | F | o | app lifecycle sequence | v3.md:53 (admin) | A |
| 47 | `apps.start` | `POST /v3/apps/{a}:start` | F | F | F | o | app lifecycle sequence | v3.md:53 (admin) | A |
| 48 | `apps.restart` | `POST /v3/apps/{a}:restart` | F | F | F | o | app lifecycle sequence | v3.md:53 (admin) | A |
| 49 | `apps.rollback` | `POST /v3/apps/{a}:rollback` | F | F | F | o | app lifecycle sequence | v3.md:53 (admin) | A |
| 50 | `apps.set-max-runtime` | `POST /v3/apps/{a}:set-max-runtime` | F | F | F | o | app lifecycle sequence | v3.md:53 (admin) | A |
| 51 | `apps.metrics-push` | `POST /v3/apps/{a}/metrics` | F | F | F | o |  | v2.md:779 (A) | A |
| 52 | `apps.remove` | `DELETE /v3/apps/{rm}` | F | F | F | o | last (removal) | v3.md:54 (admin) | A |
| 53 | `machines.invite[worker]` | `POST /v3/machines:invite` | F | o | F | o |  | v3.md:63 (infrastructure may invite workers) | I A; worker only |
| 54 | `machines.invite[controller]` | `POST /v3/machines:invite` | F | F | F | o |  | v3.md:63; v2.md:162 | I A; worker only |
| 55 | `machines.label` | `POST /v3/machines/{m_ctl}:label` | F | F | F | o |  | v2.md:162 (nothing else), :803 (A) | A |
| 56 | `machines.drain[controller]` | `POST /v3/machines/{m_ctl}:drain` | F | F | F | - | victim machine | v3.md:65; v2.md:162 (no voter removal) | I A; worker only |
| 57 | `machines.remove[controller]` | `DELETE /v3/machines/{m_ctl}` | F | F | F | - | victim machine | v3.md:65; v2.md:162 | I A; worker only |
| 58 | `machines.drain[worker]` | `POST /v3/machines/{victim}:drain` | F | o | F | o | victim machine | v3.md:65 (infrastructure for workers) | I A |
| 59 | `machines.remove[worker]` | `DELETE /v3/machines/{victim}` | F | o | F | o | victim machine | v3.md:65 | I A |
| 60 | `volumes.done` | `POST /v3/volumes/{req1}:done` | F | o | F | o | volume answer | v3.md:61 (infrastructure) | I A |
| 61 | `volumes.failed` | `POST /v3/volumes/{req2}:failed` | F | o | F | o | volume answer | v3.md:61 (infrastructure) | I A |
| 62 | `volumes.remove` | `DELETE /v3/volumes/{retained}` | F | F | F | o | last (removal) | v3.md:60 (admin) | A |
| 63 | `tokens.create` | `POST /v3/tokens` | F | F | F | o |  | v3.md:62 (admin) | A |
| 64 | `tokens.confirm` | `POST /v3/tokens/{tok_pending}:confirm` | F | F | F | o |  | v3.md:62 (admin) | TokenCreator |
| 65 | `tokens.revoke` | `DELETE /v3/tokens/{tok_victim}` | F | F | F | o | last (removal) | v2.md:909 (A) | A |
| 66 | `secrets.put` | `PUT /v3/secrets/{s1}` | F | F | F | o |  | v2.md:932 (A) | A |
| 67 | `secrets.remove` | `DELETE /v3/secrets/{s2}` | F | F | F | o | last (removal) | v2.md:934 (A) | A |
| 68 | `certificates.add` | `POST /v3/certificates` | F | F | F | o |  | v3.md:68 (admin) | A |
| 69 | `certificates.remove` | `DELETE /v3/certificates/{cert}` | F | F | F | o | last (removal) | v3.md:71 (admin) | A |
| 70 | `jobs.run` | `POST /v3/jobs/{j}/runs` | F | F | F | o |  | v3.md:56 (admin) | A |
| 71 | `jobs.pause` | `POST /v3/jobs/{j}:pause` | F | F | F | o | jobs sequence | v3.md:56 (admin) | A |
| 72 | `jobs.resume` | `POST /v3/jobs/{j}:resume` | F | F | F | o | jobs sequence | v3.md:56 (admin) | A |
| 73 | `jobs.remove` | `DELETE /v3/jobs/{jr}` | F | F | F | o | last (removal) | v3.md:56 (admin) | A |
| 74 | `runs.cancel` | `POST /v3/runs/{run_long}:cancel` | F | F | F | o |  | v3.md:58 (admin) | A |
| 75 | `webhooks.test` | `POST /v3/webhooks/{h}:test` | F | F | F | o |  | v2.md:979 (A) | A |
| 76 | `webhooks.remove` | `DELETE /v3/webhooks/{h}` | F | F | F | o | last (removal) | v2.md:978 (A) | A |
| 77 | `machine-scale.remove` | `DELETE /v3/machine-scale` | F | F | F | o | last (removal) | v3.md:67 (admin) | A |

77 rows: 39 write rows over 30 distinct write route-and-method pairs (a verb counts as its own pair), 38 read rows over 34 distinct read routes that the read key may call.
- read: permitted 35, refused 42, not run 0
- infrastructure: permitted 16, refused 61, not run 0
- deploy: permitted 8, refused 69, not run 0
- admin: permitted 75, refused 0, not run 2

o = 2xx; F = 403 `forbidden`, error envelope only; - = not run. Join tokens (value form): F on every row; inner bearer: 401 or 403; no key: 401.
