# Custom role authorization

SEC-034 applies because the CLI, HTTP and Python SDK expose role management and the HTTP API issues tokens for stored roles. The current authorizer denies every custom role and the store accepts unrecognized permission strings. The [stock authorization run](https://github.com/nabedra/container-apps/actions/runs/47736144338) exercises an ordinary viewer and an invalid permission against that implementation.

A custom token is authenticated and authorized on a voter. An enrolled plain member forwards the original caller credential. The voter waits for an authoritative applied Raft read and validates the token and its current role from one SQLite read snapshot. Deleted roles and rows containing unknown permission strings give no grants. The policy does not cache a permission across requests. A read barrier or token lookup failure prevents the handler from running. An authorization decision is linearized before the handler, so a call already authorized concurrently with a change may finish. Later calls observe the changed grants. Existing admin/read/join paths retain their existing handling of credentials, routing and actions.

Permission names are case-sensitive `<collection>.read` and `<collection>.write` values for the allow-listed operations below. Roles have no implied permissions. A write permission never implies a read. Authorization uses the actual matched route template and the template's valid subresource/action when it is generic. An absent mapping, unknown action, alternate noncanonical route spelling, malformed name or method combination grants nothing. A separate SDK or CLI endpoint name confers no authority. Access to `pods.write` includes `exec` and can therefore reveal information available to the running workload. This capability is explicit because `pods.read` only allows ordinary inspection and logs.

| Handler or operation | Required permission |
| --- | --- |
| `GET/HEAD /v1/{status,resources,metrics}` | `cluster.read` |
| `/v1/apps` and `/v1/apps/{app}` reads | `apps.read` for app metadata. Child collection routes have independent gates. |
| App create/update with no child effects | `apps.write`. A fresh write is conditional on version zero. For an update, existing application metadata is compared and the observed version is checked on apply. Omitted children are preserved by `reconcile(..., false)`. Changing inherited env, secret references, placement or quota can reach existing pods and jobs, so it requires `pods.write` and `jobs.write` as well. |
| App create/update with embedded pods/jobs/crons/routes/volumes/connections | `apps.write`, plus the write grant for each embedded child collection. The app spec handler derives the set from its immutable parsed request. |
| App removal | `apps.write` plus `pods.write`, `jobs.write`, `crons.write`, `routes.write` and `volumes.write` for the actual cascade. An app's child set can change before apply. |
| App-wide lifecycle | `apps.write` plus `pods.write` for restart. Start and stop also require `jobs.write` and `crons.write` due to application-wide workload state. |
| App-level pods, jobs, crons, routes and volumes | Matching collection read on list/get and applicable GET subresources. Matching write on CRUD and defined methods/actions only. |
| Pod instance list and logs | `pods.read` |
| Pod scale, start/stop/restart, rollback, metrics push, instance restart/drain and exec | `pods.write` |
| Job run/cancel and cron run/pause/resume/recover | `jobs.write` for job actions, `crons.write` for cron actions. Cron run and recovery also require `jobs.write` because they can start existing jobs. |
| Job runs and logs, cron history/recovery, volume resize | `jobs.read`, `crons.read`, `volumes.write` respectively |
| Cells and connections | Matching collection read on GET/HEAD and write on implemented CRUD. Deferred cell drain and networks remain admin-only. |
| Machines | `machines.read` on list/get; `machines.write` on label, cordon, uncordon and drain. Adding, retiring and force-removing machines remain admin-only. |
| Secrets | `secrets.read` for metadata, `secrets.write` for create/update/delete. No scoped role gets a route that retrieves the value. |
| Registries | `registries.read` for redacted metadata. Registry mutations and credential test/pull remain admin-only. |
| Events | `events.read` on cluster events; local daemon events remain socket-only. |
| Autoscaling and capacity requests | `autoscaling.read` or `autoscaling.write` for the matching policy/read/request acknowledgement operation. Provisioner URLs are validated by the existing delivery guard. |
| Cluster webhooks | `webhooks.read` for committed metadata. Delivery history, mutations and signed test deliveries remain admin-only. The delivery history is read from the local queue by name. Daemon-scope webhook handlers remain socket-only. |
| Blueprint snapshot/plan/apply/history/rollback, role/token management, backup, enrollment, protocol activation, unlisted routes | Admin-only or existing dedicated socket/peer/join handlers. These are aggregate or identity operations. |

For the scoped acceptance, seed the real three-voter cluster with legal app and child resources and exercise viewer, deployer and empty roles through HTTPS. Hold the built-in read and admin controls on the same permitted and refused routes. Test an unknown permission, mutation of a built-in role, unknown nested action, unrecognized method/path, app metadata update, aggregate child modification and `pods.read` refusal on exec. After updating and deleting a custom role, assert immediate behavior on the answering voter and bounded freshness at other endpoints. The policy-unit control evaluates a deliberately mistaken `pods.read` classification independently to verify that the viewer denial assertion would catch it. Test seed variants and actual live CLI/SDK assertions retain their independent results in the record.
