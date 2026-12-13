# Implementation and release gates

[1.2.2 plan](README.md) · [Admin API v3](../../docs/api/v3.md) · [1.2.1 gates](../1.2.1/implementation.md)

## Release decision

- Branch `release/1.2.2` from `release/1.2.1`. Version `1.2.2` in `daemon/Cargo.toml`, `sdk/python/pyproject.toml`, `_version.py`, `scripts/ci/sdk_package_check.py` and `aws-handler/Dockerfile`.
- Admin API stays v3 and changes incompatibly: `image` may be an object, `/v3/registries` is gone, event payloads gain fields. Same-version rule as 1.2.1.
- No state conversion. Delete the `capacity_request` check in `state/upgrade.rs:122` with its table.
- Line numbers below are from `release/1.2.0` at `cde0ad70`. On `release/1.2.1` find each symbol by name.
- No new crates. ECR signing uses `ring::hmac` and `ring::digest`; HTTP uses the `hyper` and `rustls` clients already in the tree.

---

## 1. Remove 1.0.0 machine autoscaling (first package: the others edit the same files)

| Delete | Where |
|---|---|
| `Command::Capacity`, `CapacityCommand`, `CapacityRequestRow` | `types.rs:483`, `state/capacity.rs` (whole file except `voters`, which moves to `state/shortage.rs`), `state/apply.rs:492` |
| `MachineAutoscaling`, `Kind::Autoscaling`, `Blueprint.autoscaling` | `types.rs:1478,1498,1532,2052-2079`; `state/blueprint.rs:34,178-184,327-330,551-566,726,873,1078-1086,1262-1264` |
| Old leader task and its interval | `scaling/capacity.rs` (whole file), `scaling/mod.rs:41-46`, `leader.rs:187`, `NodeConfig.capacity_interval` (`lib.rs:288,396`) |
| Policy half of idle episodes | `state/idle_episodes.rs`: `IdleObservation`, `IdleInputs`, `due`, `qualified`, `idle_inputs`, `sync_policy`, `delete_policy`, `candidate`, `observe`, and the policy insert in `activate`. `machine.idle` is then emitted only at `state/shortage.rs:536`. |
| Snapshot and read plumbing | `ClusterSnapshot.machine_autoscaling` (`state/mod.rs:931`, `state/read.rs:241`), `StateReader::capacity_requests` (`read.rs:1940`), `fulfil_by_token` call (`state/machines.rs:207`), `capacity_required` de-dup (`state/apply.rs:437-462`, `state/alloc.rs:490`), forward refusal (`raft/mod.rs:2086-2095`) |
| Tables | `capacity_request`, `capacity_required`, `machine_idle_policy` in `state/schema.rs` |
| Event names | `capacity.required`, `capacity.requested`, `capacity.available`, `capacity.failed` (`types.rs:2217`) |
| Roles | `Collection::Autoscaling` and the `autoscaling.*` grant (`auth/roles.rs:8,28,62-71`) |
| `legacy-v1` parts | `/v1/autoscaling` routes and handlers in `api/admin.rs:95-98,172,719,1310,1759-1763,1809-1879`, `machine_autoscaling()` in `api/admission.rs:543-581` and its three call sites, `api/role_route.rs:140-146,258-259,276` |

Tests: delete `daemon/tests/review_bbt_wave_c.rs` and the machine-autoscaling tests of `review_gap_sim.rs`; drop the autoscaling cases from `machine_event_multiset.rs`, `resource_event_multiset.rs`, `review_security_matrix.rs` and `review_admission.rs`; rewrite the G18 assertion in `t3_blueprint_and_scheduling.rs:393-400` and `docs/guarantees.md:26` against `capacity.needed`; drop `capacity_interval` from `tests/support/cluster.rs:63`. Fix the stale line `docs/testing/sdk/python/REFERENCE-MANIFEST.md:9`.

---

## 2. `MachineScale`

Wire it as `prices` is wired: `DeclKind::MachineScale` (`"machine_scale"`), `state/decl_machine_scale.rs` beside `decl_prices.rs`, a branch in `decl.rs`, `api/v2/batch.rs:139` and `v3::internal`, `DeploymentKind::MachineScale`, route `GET | DELETE /v3/machine-scale`.

```sql
CREATE TABLE IF NOT EXISTS machine_scale (id INTEGER PRIMARY KEY CHECK (id = 1), min INTEGER NOT NULL, max INTEGER NOT NULL);
```

```json
{"kind": "machine_scale", "spec": {"min": 2, "max": 20}}
GET /v3/machine-scale -> {"min": 2, "max": 20, "workers": 3, "joining": 1, "version": 4}
```

```rust
// state/shortage.rs
pub struct MachineBounds { pub min: u64, pub max: u64 }       // None when no machine_scale row
const FLOOR_KEY: &str = "\u{0}min";                           // shortage.zone_key of the floor episode
fn staying(snap: &ClusterSnapshot) -> u64;                    // workers with MachineRecord::eligible()

pub fn shortage_pass(snap, open, pending, joining, bounds: Option<&MachineBounds>, t, now) -> Vec<Command>;
pub fn idle_pass(snap, candidates, episodes, idle_after, min: u64, now) -> Vec<Command>;
```

| Rule | Code |
|---|---|
| Ceiling | `room = max - (worker_count + joining)`. With `room == 0`, a pending episode still opens and closes but gets no `Emit`, `Grow`, `Join` or `Repeat`. |
| Floor up | `below = min - (staying + joining)`. With `below > 0`: open the `FLOOR_KEY` episode, `Emit` at once, `Repeat` every `capacity_repeat`. Close at `below == 0`. The close loop at `shortage.rs:766` must not close it while `below > 0`. |
| Floor down | `spare = staying - min`. Keep only the first `spare` machines of `order` that are in `removable_set`. `order` already puts open episodes first, so the set is stable. |
| Recheck | `shortage::apply` (`shortage.rs:377`) and `idle_episode` (`:498`) repeat the three computations from committed state, so a deposed leader's proposal is a no-op. |
| Drain | `api/v2/machines.rs` drain, after `infrastructure_worker_only`: an infrastructure caller is refused with `conflict` when `staying - 1 < min`. Repeat it in `handlers::check_action` (`state/handlers.rs:119`). |
| Responder | Deploy and `DELETE /v3/machine-scale` are refused when the result has a `provision` responder (`state/responders.rs:23`) and no row. |
| Pending reason | `scheduler::unplaced_reason` room case (`scheduler/mod.rs:800`) appends `; the cluster is at its maximum of {max} machines` when `worker_count + joining >= max`. |

`capacity.needed` gains `reason` (`"pending"` or `"min"`), `room` (integer, `null` without a rule) and `needed` (integer for `"min"`, else `null`). A floor event has `pending_pods: 0`, zero `requested` and `largest_pod`, empty `architectures` and `requires`, `required_zone: null`. `machine.idle` is unchanged.

AWS handler (`aws-handler/aws_handler.py:182-275`): `room = d["room"] - max(0, outstanding - d["joining"])`; `count = d["needed"]` for `"min"`, else as today; then `min(room, count)`. Remove `MIN_MACHINES`, `MAX_MACHINES` and both floor checks in `machine_idle`. `sdk aws.infra()` drops the two parameters.

---

## 3. Sleep and wake

**Validation** (`v2/validate/app.rs:372`, SDK `specs.py:1084`): `min == 0` needs an external total rule or at least one route. The SDK check moves from `Autoscale.__init__` to `App.__init__`, which knows the routes. Graph validation rejects `connects_to` whose target is an app with `min == 0`, a route and no external total rule.

**Commands**

```rust
Command::WakeApp { app: String }                        // proposed by a voter for an ingress machine
Outcome::Wake(WakeResult)
pub enum WakeResult { Started, Running, Stopped, Expired, NotWakeable }
```

`apply`: app missing or `scale` not `Autoscale` with `min == 0` is `NotWakeable`; `stopped` is `Stopped`; expired activation is `Expired`; `replicas > 0` is `Running`; otherwise call `blueprint::scale(app, 1, bounded = true)`, which writes `pod_scale_clock`, and answer `Started`. Add `WakeApp` to the client-refused list at `raft/mod.rs:401`. `state/deploy.rs:1487` `replicas()`: a new app, or a changed template at zero replicas, gets `max(min, 1)` when the app has a route.

**Peer route.** `POST /peer/v1/wake {"app": "web"}` answers the `WakeResult`. A voter serves it only when the caller is an ingress machine in committed state.

**Wake listener** (`daemon/src/machine/wake.rs`, ingress machines only): plain HTTP on `NodeConfig.wake_listen`, default `127.0.0.1:2054`.

```
GET /wake/{upstream_name}
204                                  the route has a ready pod loaded in the proxy
503  Retry-After: 5  "app is starting" | "app is stopped" | "no ready upstream"
```

1. Route already has upstreams in the last loaded set: `204`.
2. One peer call per app at a time; later requests join it. `Stopped`, `Expired`, `NotWakeable`: `503` at once.
3. Wait on a watch channel that `machine/mod.rs` `feed()` updates after each successful `Proxy::load`, until the route has an upstream, for at most 30 seconds.

**Proxy** (`proxy/mod.rs`). `ResolvedRoute` gains `port: u16`, parsed from `Route.target` in `net::routes_from_view` (`net/mod.rs:452`). `route_ports` uses it, so the static `503` branch at `proxy/mod.rs:636` and the `# port` lines go. The per-route handler is unchanged. Add to each server:

```json
"errors": {"routes": [{
  "match": [{"host": ["example.com"], "expression": "{http.error.status_code} == 503"}],
  "handle": [
    {"handler": "reverse_proxy", "upstreams": [{"dial": "127.0.0.1:2054"}],
     "rewrite": {"method": "GET", "uri": "/wake/web-0f3a"},
     "transport": {"protocol": "http", "response_header_timeout": "35s"},
     "handle_response": [{"match": {"status_code": [2]}, "routes": [{"handle": [{"handler": "vars"}]}]}]},
    {"handler": "reverse_proxy", "transport": {"protocol": "http", "dial_timeout": "1s"},
     "dynamic_upstreams": { "...": "as the route's own handler" },
     "load_balancing": {"selection_policy": {"policy": "round_robin"}, "try_duration": "5s", "try_interval": "100ms"}}
  ], "terminal": true}]}
```

and `"apps": {"http": {"metrics": {"per_host": true}}}`. Read from the `caddy:2.10.2` source: a failed A lookup falls back to static upstreams (`reverseproxy.go:497`), no upstream is `503 no upstreams available` (`:524`), a failed lookup is not cached (`upstreams.go:384`), a `GET` rewrite leaves the body for the next handler (`reverseproxy.go:161`). The first step of this package posts this exact shape to `caddy:2.10.2` and confirms a `POST` with a body reaches the pod intact, that a `503` from the listener reaches the client with its header, and that `GET :2019/metrics` exposes `caddy_http_requests_total` and `caddy_http_requests_in_flight` with a `host` label.

**Activity.** Each ingress daemon scrapes `GET http://{caddy_admin}/metrics` every `autoscale_interval`. For each app with a route: `last_request = now` when any `requests_total` series of one of its domains moved (a decrease counts) or any `requests_in_flight` is above zero.

```rust
// types.rs, StatusReport
#[serde(default, skip_serializing_if = "Vec::is_empty")]
pub route_activity: Vec<(String, Millis)>,              // (app, last_request), ingress machines only
```

Voters keep it in `scaling::Metrics` per (machine, app) with the sample time.

**Autoscaler** (`scaling/mod.rs` `decide`). At `current >= 1`, a request-woken app is `awake` unless every eligible ingress machine has a sample at most 60 seconds old and `now - max(last_request, last_change) >= scale_down_cooldown`. At `current == 1` the count becomes 0 only when every rule observable at zero pods recommends 0: the request rule (`awake` votes 1) and external total rules. CPU, memory and mean rules do not vote on that step. At `current == 0` nothing changes: external total rules and `WakeApp` are the only ways up.

---

## 4. Private images

```rust
// v2/wire.rs
pub struct PodSpec { pub image: String, pub image_credentials: Option<ImageCredentials>, /* ... */ }
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub enum ImageCredentials {
    Login  { username: String, password: SecretRef },
    AwsIam { access_key: Option<String>, secret_key: Option<SecretRef>, region: Option<String> },
}
```

Public JSON: `"image": "nginx:1.27"` or `"image": {"ref": "...", "credentials": {"type": "aws_iam", "access_key": "AKIA...", "secret_key": {"secret": "aws-secret-key"}}}`. `v3::internal` (`v3.rs:188`) splits the object into `image` and `image_credentials`, so every string-keyed pin map keeps working; reads join them again. Take `image_credentials` out of the fields `authorize_deploy` strips (`v3.rs:128`). `requires_rollout` ignores it.

```rust
// daemon/src/ecr.rs
pub fn parse_host(host: &str) -> Option<(&str, &str)>;      // ^(\d{12})\.dkr\.ecr\.([a-z0-9-]+)\.amazonaws\.com$
pub struct AwsKeys { pub id: String, pub secret: String, pub token: Option<String> }
pub struct EcrTokens { /* cache: (key id or "role", host) -> (RegistryAuth, expires_at) */ }
impl EcrTokens {
    pub async fn with_keys(&self, host: &str, keys: &AwsKeys, region: Option<&str>) -> Result<RegistryAuth>;
    pub async fn with_role(&self, host: &str, region: Option<&str>) -> Result<RegistryAuth>;   // IMDSv2
}
```

One call: `POST https://api.ecr.{region}.amazonaws.com/`, `X-Amz-Target: AmazonEC2ContainerRegistry_V20150921.GetAuthorizationToken`, `Content-Type: application/x-amz-json-1.1`, body `{}`, SigV4 service `ecr`. `authorizationData[0].authorizationToken` is base64 of `AWS:<password>`; refresh 30 minutes before `expiresAt`. Role keys come from `machine/facts.rs`'s metadata client: `PUT /latest/api/token`, then `/latest/meta-data/iam/security-credentials/{role}`. `NodeConfig.ecr_endpoint` overrides the URL for tests, as `metadata_url` does. The first step checks the request shape against the AWS API reference.

| Site | Change |
|---|---|
| `scheduler/digest.rs` `RuntimeResolver::auth_for` | Takes the workload's `image_credentials`. `Login`: open the current secret value. `AwsIam` with keys: `with_keys`. `AwsIam` without: `with_role`. Used by preview, deploy and controller pre-pull (`machine/reconciler.rs:1657`). |
| `state/secrets.rs` `pin_assignment` (`:757-771`) | Record the credential kind on the allocation. Do not pin a secret version. |
| `state/secrets.rs` `assignment_secrets` (`:849-857`) | `Login`: current value. Keys: `{username: "AWS", password: <token>}` from `with_keys` on the voter. Role: nothing. |
| `machine/secrets.rs` `needs_delivery`, `machine/reconciler.rs:697-735` | Decide from the allocation's credential kind in the view, not from `view.registries`. Role: call `with_role` locally. On a registry auth failure, drop the cached login and ask once more. |
| Secret deletion | Refused while a declaration's `image_credentials` names the secret. |

Remove the registries collection: `api/v2/registries.rs`, `api/registries.rs`, the routes at `api/v2/mod.rs:132-140,252`, `RegistryCmd` (`cli/args.rs:116,547-566`, `cli/mod.rs:2605-2680`), `Kind::Registry`, `Registry`, `RegistryCredentials`, `RegistryLoginRow`, `SecretWrite.registry`, the `nca.registry/` secret prefix (`state/secrets.rs:22-32,506-558`), `Blueprint.registries`, `view.registries` (`machine/view.rs:959`), the unused `StateReader::registry_auth_for_image` (`state/read.rs:1506`), `Collection::Registries`, and in Python `_registries.py`, `RegistryInfo`, `Cluster.registries`.

---

## CLI and Python

- CLI: `nca machine-scale get | remove`. Remove `nca registry`. Declarations go through `nca deploy` as today.
- `specs.py`: `MachineScale(_Resource)`, `PrivateImage`, `Login`; `_Workload.image: str | PrivateImage`; `_check_image` and `_normalize_image` act on `ref`. `aws.py`: `IAM`. `cluster.py`: `_KINDS["machine_scale"]`, identity `(kind, "machine_scale")`. `_machine_scale.py` modeled on `_prices.py`. `status.py`: `MachineScaleStatus`. Export all from `__init__.py`.
- A literal `secret_key` or `password` raises `InvalidError` at path `image.credentials.secret_key` or `.password`: `must be a Secret("name") reference, never the value itself`.

## Documentation

| File | Change |
|---|---|
| `docs/api/v3.md` | `machine_scale` kind and route, `image` object, removed registries, new event fields, wake behavior. |
| `docs/release-1.2.2.md` | What is new, what is removed, new cluster required. |
| `README.md`, `sdk/python/README.md`, `aws-handler/README.md` | One example each; handler variables. |
| `../nabedra-docs/container-apps/machine-autoscaling.mdx`, `scaling.mdx` | Two levels, `MachineScale`, sleep and wake. |
| `.../apps.mdx`, `secrets.mdx`, `security.mdx`, `troubleshooting.mdx`, `reference/*` | `PrivateImage`, removed registries, new messages. |

Leave the docs-site edits uncommitted for review, as before.

## Evidence required to ship

Write these seven records as six-column rows under `docs/testing/1.2.2/` with `check.py` and `RUBRIC-FREEZE.sha256`, and freeze them before any product code.

| Record | Required observation |
|---|---|
| VMS-001 Machine bounds | With `MachineScale(min=2, max=3)`: a floor event with `reason: "min"` and `needed` until two workers stay; no `capacity.needed` at three workers while a pod is pending, and that pod's reason names the maximum; never more idle events than `staying - min`; an infrastructure drain below the floor is `conflict`, an admin drain succeeds; all of it holds across a leader change. Control: without the rule, events flow as in 1.2.1 with `room: null`. |
| VMS-002 AWS handler | Against moto: launches `needed` for a floor event, at most `room` for a pending event, nothing at `room: 0`; terminates on `machine.idle`; a redelivered event launches nothing new. |
| VZERO-001 Wake | App at zero pods on a warm machine: a `GET` and a `POST` with a 1 MiB body are both answered `200` by the pod with the body intact; 20 concurrent requests cause one wake; a stopped app and an expired app answer `503` and start nothing. With a ready pod, the wake listener receives no call, and the route is served while the ingress daemon is stopped. |
| VZERO-002 Sleep | With `scale_down_cooldown` of 30 seconds: the app reaches zero pods within 120 quiet seconds; one request every 10 seconds keeps it at one pod; a request held open keeps it awake; a busy CPU does not. In a simulated cluster, an eligible ingress machine whose activity reports are missing keeps the app awake. |
| VIMG-001 Private pulls | `Login` against a local registry with auth; `IAM` keys and `IAM()` against a fake ECR endpoint and metadata service, on a worker. After `secrets.set` with a new key, the next pull uses it with no deploy. The secret value appears in no API answer, preview, event, log or view. A deploy token changes `ref` and is refused on `credentials`. |
| VDEL-001 Removed surfaces | The symbols, tables, routes, commands and SDK names of sections 1 and 4 are absent; a peer proposal of the old capacity command is refused; `/v3/registries` is `404`. |
| PYV-008 Agreement | Python, CLI `--json` and direct HTTP return equal objects for a deploy with `MachineScale` and `PrivateImage`, for `machine-scale get`, and equal error paths for a literal secret, `min=0` without a route, and a provisioner without a rule. |

Fixed tests, no others: `daemon/tests/v3_machine_scale.rs`, `daemon/tests/v3_wake.rs`, `daemon/tests/v3_private_image.rs`, the edited `aws-handler/tests/test_capacity_and_idle.py`, and `sdk/python/tests/test_release_1_2_2.py`. The named live check is VZERO-001 followed by VZERO-002 on three Docker machines in WSL, one of them an ingress worker.

## Build in order

| Package | Deliverable | Depends on |
|---|---|---|
| P0 Contract | Version bump, the shared types above in `types.rs` and `v2/wire.rs`, the v3 section, the frozen rubric. Orchestrator and integrator. | |
| P1 Removal | Section 1. | P0 |
| P2 Machine scale | Section 2, daemon side. | P1 |
| P3 Sleep and wake | Section 3. Starts with the Caddy shape check. | P1 |
| P4 Private images | Section 4, including the registries removal. Starts with the ECR request check. | P1 |
| P5 Clients | CLI, Python, AWS handler. | P0 |
| P6 Documentation | Every row of the documentation table. | P0 |
| P7 Evidence | The fixed tests, the live check and one evidence note per record. | P2 to P5 |

P2, P3, P4, P5 and P6 run in parallel after P1. Each package is one PR into `release/1.2.2`. Merging to `main`, tagging and publishing need the user's go-ahead.

Execution rules, repeated verbatim in every agent brief: Fable 5.2 decides and orchestrates. Opus 5.5 at high effort implements product code only. Sonnet 5.5 at high effort writes and runs tests in its own clone. Haiku 5.5 waits on CI and commands. One fresh agent per package. At most two fix attempts per rubric record, then report the record as not passing. Done is `cargo fmt --all -- --check` and `cargo test --locked` green once, plus the named live check. Run the suite once and rerun only a test that failed, once. No rubric edit after the freeze. Build in WSL on the Linux filesystem with the shared cargo cache, and check free disk before writing gigabytes.
