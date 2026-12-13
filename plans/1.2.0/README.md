# Nabedra Container Apps 1.2.0

**Accepted plan for the 1.2.0 candidate.** The 1.1.0 baseline uses [admin API v2](../../docs/api/v2.md) at commit `9b8f5b2`. This release changes public interfaces. See [admin API v3](../../docs/api/v3.md), the [upgrade and release decision](implementation.md) and the [candidate evidence](../../docs/testing/1.2.0/CANDIDATE.md) before publishing.

Teach two workloads first. An `App` keeps replicas running. A `Job` runs a command to completion. Both describe one pod directly and both go through `cluster.deploy`.

```python
from nabedra_container_apps import App, Cluster

with Cluster.from_env() as cluster:
    web = App("web", image="nginx", port=80, routes=["web.example.com"])
    cluster.deploy(web).wait_ready()
```

When the service grows, edit the same declaration.

```python
api = App(
    "api", image="ghcr.io/acme/api:2", scale=3,
    reserved_cpu=0.5, max_cpu=2,
    reserved_memory="512Mi", max_memory="1Gi",
    health="/health", connects_to=["db"],
)
```

**Each replica** reserves half a core and 512 MiB and can use up to two cores and 1 GiB. Three replicas reserve 1.5 cores and 1.5 GiB. A fourth pod during rollout needs its own reservation. Omit a maximum and that resource is capped at its reservation.

The longer names answer two questions at a glance. `reserved_*` tells you how much room the scheduler must find. `max_*` tells you how much the pod may use. All four fields are optional, so the first example stays short.

For a [temporary app](cluster.md#temporary-apps), set `max_runtime="2h"` to stop all replicas after two hours. Change the limit live with `cluster.apps.set_max_runtime("demo", "3h")`. Apps run indefinitely by default. The separate `stop_timeout` controls cleanup once shutdown begins.

## Read the plan

| Question | Contract |
|---|---|
| What do I type and what happens on deploy? | [Cluster, apps, resources and deployment](cluster.md) |
| How do I schedule a command or respond to events? | [Jobs, runs and AWS](jobs.md) |
| Who can talk to whom, and where does data go? | [Networking and storage](networking-and-storage.md) |
| How do we ship and verify this? | [Implementation, migration and release gates](implementation.md) |

## Review of Fable's proposal

| Section | Recommendation for 1.2.0 | Reason |
|---|---|---|
| 1. Hello world | Flatten `App` and accept route strings. Keep `Cluster(endpoint, api_key=...)` and `Cluster.from_env()`. | Choosing an environment is worth one explicit word. Mixing an explicit endpoint with an ambient key makes the target harder to check. |
| 2. Jobs | One declaration and run history. Make infrastructure authority explicit. | A schedule and an event can share execution and logs. A subscription alone must never grant machine credentials. |
| 3. Writes | One heterogeneous, atomic desired-state deploy, including its preview. | A commit can validate the whole graph. Health checks, cloud calls and migrations complete separately. |
| 4. Connections | Source-owned `connects_to` for apps and ordinary jobs. Make removal of incoming grants explicit. | Silent edits to other declarations create drift. Reusing a target name must never revive an old grant. |
| 5. Infrastructure | Ship `aws.infra(...)` as a Python factory returning a normal job. | It should be inspectable, replaceable and testable without AWS code in the daemon. |
| 6. Duplicates | Consolidate reads, invites, secret writes and volume answers. Keep request identity and image digest visibility. | A late answer identified only by volume could complete the next operation. |
| 7. Concurrency | Allow a reviewed preview to be committed with resource-specific checks. | Unrelated changes should pass. Changes to the reviewed inputs should force another look. |
| 8. Contradictions | Reject unused fields, reserve for concurrent event families, give fixed scale one owner. | A queue per family costs real controller capacity. A drain must leave room for the volume work it awaits. |
| 9. Operational surprises | Add workers, explicit local storage, retained-volume operations, slot DNS, bounded runs and one deployment exception. Require explicit adoption across app lifetimes. | Prevent surprising placement, duplicate provisioning and accidental access to someone else's data. |
| 10. Names | Standardize `id`, `state` and durations. Keep names for local volume labels, API keys for authentication and join tokens for enrollment. | Distinct identities need distinct words. A volume name can identify several physical disks. |
| 11. Kubernetes use cases | Prioritize files, preview, scoped CI deploys, label placement and graceful shutdown. Stage the remaining capabilities below. | Each of these works with the existing one-container model. Public transport, remote access and upgrades each need a separate operational contract. |

## Scope beyond 1.2.0

Keep the common examples short. Add an option only when its effect can be explained, enforced and inspected. No generic Kubernetes manifest passthrough. These are follow-up designs, with **no accepted but inactive options** in 1.2.0.

| Next capability | Decision required before shipping |
|---|---|
| Named ports and public TCP/UDP | Name the destination port in grants and probes. Allocate a public listener by address, port and protocol, resolve conflicts and define health checks. A hostname alone cannot distinguish arbitrary raw TCP or UDP services on one listener. |
| Log forwarding | Define authenticated sinks, redaction, bounded local buffering, retry and drop counters. A failing sink must never block a workload. |
| Interactive exec | Design separate authorization, audit records, pod selection, stream flow control and disconnect cleanup. |
| Cloud access for apps | Prefer a scoped workload identity with rotation. Keep the host instance profile isolated. |
| Rolling daemon upgrades | First ship protocol negotiation, compatible log and snapshot readers, a replicated feature gate and a mixed-version recovery rehearsal. A new daemon alone cannot change what 1.1 peers accept. |
| Sidecars, init steps, device allocation and advanced placement | Establish lifecycle, summed reservations, exclusive device ownership and failure semantics before adding syntax. A machine label alone cannot allocate a GPU. |

The reference points are Kubernetes [requests and limits](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/), [CronJob concurrency](https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/) and [stable StatefulSet identity](https://kubernetes.io/docs/concepts/workloads/controllers/statefulset/). NCA keeps explicit caps by default, skips missed scheduled runs and exposes slots without managing database replication. This release covers selected use cases. Full Kubernetes compatibility remains outside its scope.
