# Ownership

Who may edit what during phase 2 of 1.0.0 (plan: `plans/1.0.0.md`, "Execution"). The plan
wins over this file.

## The rule

An agent edits only its own paths. A change to a shared file (`daemon/Cargo.toml`,
`daemon/src/types.rs`, `daemon/src/error.rs`, `daemon/src/lib.rs`,
`daemon/src/state/schema.rs`) is requested from the integrator (I) in the agent's report,
never made directly. The one exception: an additive change inside a region marked
`// <owner>: extend here` (or `-- <owner>: extend here` in SQL) that names the agent. Add
below the marker, change nothing above it, and say what you added in the report.

Never edit another owner's file to make your code compile. Code against the seams as they
are; if a seam is wrong, report it.

## Paths

| Path | Owner | What |
|---|---|---|
| `daemon/Cargo.toml`, `daemon/Cargo.lock`, `rust-toolchain.toml` | I (shared) | Manifest with exact pins |
| `daemon/src/lib.rs` | I (shared) | `Node`, `NodeConfig`, the three host traits, `local` (`LocalHandle`: A fills its bodies) |
| `daemon/src/types.rs` | I (shared) | Every shared data type; extend regions for A, C, D, F |
| `daemon/src/error.rs` | I (shared) | `Error`, `ErrorCode`, `ErrorBody` |
| `daemon/src/state/schema.rs` | I (shared) | SQL of `raft.db`, `state.db`, `local.db`; extend regions for A, D, F |
| `daemon/src/state/` (rest) | A | `apply`, `StateStore`, `StateReader`, `ClusterSnapshot` |
| `daemon/src/raft/` | A | OpenRaft log store, state machine, network, `RaftHandle` |
| `daemon/src/auth/` | A | Tokens, roles, CA, certificates, data key, gossip key, `PeerTls` |
| `daemon/src/cluster/` | A | init, join (both sides), voter management, backup and restore |
| `Node::start`, `Node::shutdown`, `local::LocalHandle` bodies in `lib.rs` | A | Start order; I does the final wiring |
| `daemon/src/swim/` | B | SWIM core (`Swim::step`) and `SwimHandle` |
| `daemon/src/leader.rs` | C | Leader tasks runner, `LeaderContext`, `ContactTracker`; A and F add their tasks in their extend regions |
| `daemon/src/scheduler/` | C | I/O-free scheduler, `SchedulerTask` |
| `daemon/src/reconciler/` | C | Cluster reconciler, unreachable timers |
| `daemon/src/jobs/` | C | Cron pass, job pass |
| `daemon/src/scaling/` | C | Pod autoscaler, capacity pass |
| `daemon/src/docker.rs` | D | `Docker: ContainerRuntime` over the Docker socket |
| `daemon/src/machine/` | D | View sync and builder, machine reconciler, health checks, status, volumes, logs, exec, metrics |
| `daemon/src/net/` | E | `LinuxNet: HostNet`, overlay, nftables policy, DNS resolver |
| `daemon/src/proxy/` | E | The daemon's side of the ingress: sends it routes, moves a machine from Caddy |
| `daemon/src/ingress/` | E | The ingress process: ports 80 and 443, TLS, HTTP/1.1, HTTP/2, WebSockets |
| `daemon/src/acme/` | E | Automatic certificates: orders, renewals, what is wrong |
| `daemon/src/api/` | F | Admin and peer routers, client, contexts |
| `daemon/src/cli/`, `daemon/src/main.rs` | F | Command tree and commands |
| `daemon/src/events/` | F | `EventLog`, housekeeping task |
| `daemon/src/webhooks/` | F | Signing, delivery task, daemon webhooks |
| `daemon/src/install.rs` | F | systemd install and uninstall |
| `sdk/python/` | G | Python SDK |
| `README.md` | G | |
| `daemon/tests/` (T1–T7, `support/`) | TA | Integration tests and behavioural fakes |
| `scripts/live/`, `sdk/python/tests/` (T8), `.github/workflows/ci.yml` | TB | Live check, SDK end-to-end, CI |
| `docs/guarantees.md`, `plans/` | Lead | Guarantees and the plan |
| `docs/ownership.md` | I | This file |

## Seams in one place

- Propose and learn the outcome: `raft::RaftHandle::propose` (any node; forwards), `propose_as_leader` (leader tasks), `leader`, `leader_watch`, `read_barrier`, `membership`, `add_learner`, `is_caught_up`, `promote`, `remove`.
- Apply and read state: `state::apply(tx, log_idx, &Entry) -> Response`, `state::StateStore`, `state::StateReader` (queries, `snapshot()`, `changes()`), `state::ClusterSnapshot`.
- Leader-only loops: `leader::LeaderTask` registered in `leader::leader_tasks`, run by `leader::run` with a `LeaderContext` per term.
- I/O-free cores: `scheduler::schedule`, `reconciler::reconcile`, `reconciler::Unreachable::due`, `jobs::cron_pass`, `jobs::job_pass`, `scaling::autoscale`, `scaling::capacity_pass`, `swim::Swim::step`, `machine::reconciler::plan`.
- Machine side: `machine::view::{build_delta, ViewCache, sync}`, `machine::status::{StatusSender, ingest}`, `machine::reconciler::{plan, container_spec, run}`.
- Network: `net::{peers_from_view, policy_from_view, routes_from_view}`, `net::dns::{table_from_view, DnsHandle}`, `proxy::render`.
- Auth: `auth::{generate_token, hash_token, verify_bearer, authorize, JoinToken, Ca, PeerTls, DataKey, GossipKey}`.
- Events: `events::{event, EventLog}`; webhooks: `webhooks::{sign, deliver}`.
