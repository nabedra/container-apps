| Row | Method and route | read | infrastructure | deploy | admin | join-as-worker | join-as-controller | join-as-worker/inner | join-as-controller/inner | none | workers (9 credentials, 2 workers) |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `info` | `GET /v3/info` | 200 x20 | 200 x20 | 200 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `cluster.status` | `GET /v3/cluster/status` | 200 x20 | 200 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `cluster.resources` | `GET /v3/cluster/resources` | 200 x20 | 200 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `cluster.metrics` | `GET /v3/cluster/metrics` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `events` | `GET /v3/events` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `events.follow` | `GET /v3/events` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `backup` | `GET /v3/backup` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `restore-authority` | `GET /v3/restore-authority` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `deployments.get` | `GET /v3/deployments/{}` | 200 x20 | 403 x20 | 200 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `apps.list` | `GET /v3/apps` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `apps.get` | `GET /v3/apps/{}` | 200 x20 | 403 x20 | 200 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `apps.status` | `GET /v3/apps/{}/status` | 200 x20 | 403 x20 | 200 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `apps.pods` | `GET /v3/apps/{}/pods` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `apps.logs` | `GET /v3/apps/{}/logs` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `apps.metrics` | `GET /v3/apps/{}/metrics` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `apps.history` | `GET /v3/apps/{}/history` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `apps.sources` | `GET /v3/apps/{}/sources` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `machines.list` | `GET /v3/machines` | 200 x20 | 200 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `machines.get` | `GET /v3/machines/{}` | 200 x20 | 200 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `machines.metrics` | `GET /v3/machines/{}/metrics` | 200 x20 | 200 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `machines.pods` | `GET /v3/machines/{}/pods` | 200 x20 | 200 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `machines.drain-status` | `GET /v3/machines/{}/drain` | 200 x20 | 200 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `volumes.list` | `GET /v3/volumes` | 200 x20 | 200 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `volumes.get` | `GET /v3/volumes/{}` | 200 x20 | 200 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `secrets.list` | `GET /v3/secrets` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `secrets.get` | `GET /v3/secrets/{}` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `tokens.list` | `GET /v3/tokens` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `certificates.list` | `GET /v3/certificates` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `certificates.get` | `GET /v3/certificates/{}` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `jobs.list` | `GET /v3/jobs` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `jobs.get` | `GET /v3/jobs/{}` | 200 x20 | 403 x20 | 200 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `runs.list` | `GET /v3/runs` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `runs.get` | `GET /v3/runs/{}` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `runs.logs` | `GET /v3/runs/{}/logs` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `webhooks.list` | `GET /v3/webhooks` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `webhooks.get` | `GET /v3/webhooks/{}` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `webhooks.deliveries` | `GET /v3/webhooks/{}/deliveries` | 200 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `machine-scale.get` | `GET /v3/machine-scale` | 200 x20 | 200 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `deploy[app env]` | `POST /v3/deploy` | 403 x20 | 403 x20 | 200 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `deploy[app dry_run]` | `POST /v3/deploy` | 403 x20 | 403 x20 | 200 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `deploy[job env]` | `POST /v3/deploy` | 403 x20 | 403 x20 | 200 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `deploy[webhook]` | `POST /v3/deploy` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `deploy[machine_scale]` | `POST /v3/deploy` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `deploy[app outside the grant]` | `POST /v3/deploy` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `deploy[new app]` | `POST /v3/deploy` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `apps.stop` | `POST /v3/apps/{}:stop` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `apps.start` | `POST /v3/apps/{}:start` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `apps.restart` | `POST /v3/apps/{}:restart` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `apps.rollback` | `POST /v3/apps/{}:rollback` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `apps.set-max-runtime` | `POST /v3/apps/{}:set-max-runtime` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `apps.metrics-push` | `POST /v3/apps/{}/metrics` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `apps.remove` | `DELETE /v3/apps/{}` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `machines.invite[worker]` | `POST /v3/machines:invite` | 403 x20 | 201 x20 | 403 x20 | 201 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `machines.invite[controller]` | `POST /v3/machines:invite` | 403 x20 | 403 x20 | 403 x20 | 201 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `machines.label` | `POST /v3/machines/{}:label` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `machines.drain[controller]` | `POST /v3/machines/{}:drain` | 403 x20 | 403 x20 | 403 x20 | - | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `machines.remove[controller]` | `DELETE /v3/machines/{}` | 403 x20 | 403 x20 | 403 x20 | - | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `machines.drain[worker]` | `POST /v3/machines/{}:drain` | 403 x20 | 202 x20 | 403 x20 | 202 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `machines.remove[worker]` | `DELETE /v3/machines/{}` | 403 x20 | 200 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `volumes.done` | `POST /v3/volumes/{}:done` | 403 x20 | 200 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `volumes.failed` | `POST /v3/volumes/{}:failed` | 403 x20 | 200 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `volumes.remove` | `DELETE /v3/volumes/{}` | 403 x20 | 403 x20 | 403 x20 | 202 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `tokens.create` | `POST /v3/tokens` | 403 x20 | 403 x20 | 403 x20 | 201 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `tokens.confirm` | `POST /v3/tokens/{}:confirm` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `tokens.revoke` | `DELETE /v3/tokens/{}` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `secrets.put` | `PUT /v3/secrets/{}` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `secrets.remove` | `DELETE /v3/secrets/{}` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `certificates.add` | `POST /v3/certificates` | 403 x20 | 403 x20 | 403 x20 | 201 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `certificates.remove` | `DELETE /v3/certificates/{}` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `jobs.run` | `POST /v3/jobs/{}/runs` | 403 x20 | 403 x20 | 403 x20 | 201 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `jobs.pause` | `POST /v3/jobs/{}:pause` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `jobs.resume` | `POST /v3/jobs/{}:resume` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `jobs.remove` | `DELETE /v3/jobs/{}` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `runs.cancel` | `POST /v3/runs/{}:cancel` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `webhooks.test` | `POST /v3/webhooks/{}:test` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `webhooks.remove` | `DELETE /v3/webhooks/{}` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |
| `machine-scale.remove` | `DELETE /v3/machine-scale` | 403 x20 | 403 x20 | 403 x20 | 200 x20 | 403 x20 | 403 x20 | 401 x20 | 401 x20 | 401 x20 | 403 x360 |

77 rows. Cells whose verdict was FAIL or whose dump differed: 2 ({('webhooks.remove', 'join-as-worker/inner'): 1, ('volumes.get', 'join-as-worker'): 1})
