# 1.2.5

`nca setup [token]` starts a cluster with one command, and a token from a platform's website links the cluster to it so that the website can use the `/v3` API. Records: [docs/testing/1.2.5](../../docs/testing/1.2.5/daemon/STATUS.md) (VSET-001, VLINK-001 to 007). Branch `release/1.2.5`, cut from `release/1.2.4` once that has landed. Files are named as on `main` at `0b79fd18`: find each symbol by name.

Left alone by the owner's decision of 2026-12-21: `.github/`, `scripts/ci/`, the AWS installer in `nabedra-infra`, and all evidence. The CI job `install-smoke` runs `nca install` and `nca init`, so it fails from WP1 on until that work is done. That is expected and is not fixed here.

---

## 1. Commands

| Command | Does |
|---|---|
| `nca setup [TOKEN] [--name N] [--advertise HOST:PORT]` plus today's `init` options | Installs the daemon if needed, creates the cluster, links it if there is a token |
| `nca join --peer HOST:PORT --token-stdin` plus today's options | Installs the daemon if needed, joins |
| `nca link list`, `nca link remove ID` | `cluster.links.list()` and `cluster.links.remove(id)` in Python |

`Command::Install` and `Command::Init` are deleted with every message that names them. `install_async` stays as a function. `POST /v3/local/init` keeps its name: it is a route of the local socket, not a command.

`nca setup`, in order:

1. Decode the token. Check the host (the check `nca install` does today).
2. With a token, on a machine in no cluster: one `check` call to the website (section 3). It uses up nothing. A failure ends here, with the machine untouched.
3. If the local socket doesn't answer: `install_async`, then wait for the socket as `cli::install` does.
4. If the machine is in no cluster: `POST /v3/local/init`. `name` is `--name`, else the website's `name`, else the host name. `advertise` is `--advertise`, else the source address of the default route with the port of `listen`; no such address is an error that asks for `--advertise`. Print the admin key once.
5. With a token: `POST /v3/links`, then read `GET /v3/links` until it is `connected`, at most 30 s.

On a machine already in a cluster:

| Given | Result |
|---|---|
| nothing | Exit 0, "this machine is in cluster NAME". The unit is written and started if it was missing |
| a token, on a controller | Steps 1 and 5 |
| a token, on a worker | Refused: run it on a controller |
| any option of step 4 | Refused as `init_refused` does today |

If step 3 or 4 fails on a machine that had no daemon, remove what step 3 made (`uninstall_async(true)`). `nca join` does the same around its own call.

The rule "tokens never go on the command line" in `cli/args.rs` gets this one exception, because the token is worthless once used.

---

## 2. State

```sql
CREATE TABLE IF NOT EXISTS link (
  id TEXT PRIMARY KEY,            -- link_<12 hex>, also the id of its token row
  url TEXT NOT NULL, name TEXT,   -- the website's name for this cluster
  code_hash BLOB NOT NULL,        -- the same token again returns the same link
  code BLOB,                      -- sealed; NULL once connected
  key BLOB NOT NULL,              -- sealed; 32 random bytes made by the cluster
  state TEXT NOT NULL,            -- connecting | connected | failing
  reason TEXT, last_answer_at INTEGER, created_at INTEGER NOT NULL);
```

```rust
Command::PutLink { id, url, name, code_hash, code, key, scope, workloads }
Command::SetLinkState { id, state, reason, last_answer_at, connected: bool } // connected: clears `code`
Command::RemoveLink { id }
```

`POST /v3/links` first looks for `code_hash`. A known one answers with its link and calls nobody, so running `nca setup` again with a token that was already used finishes the work (VLINK-001). For a new one the daemon makes the `check` call itself, and a refusal adds no link.

`PutLink` also writes a `token` row with the same id, the link's scope and workloads, and the hash of random bytes nobody keeps. That row is never a usable key and is left out of `GET /v3/tokens`. It is what makes the scope checks, the workload binding of `deploy` keys and the idempotency receipts work for a link with no new code. `RemoveLink` deletes both rows.

`code` and `key` are sealed with the cluster's data key (`webhooks::local_data_key`). `reset_restored_state` deletes `link`, as it deletes `token`.

`SetLinkState` is proposed when the state or the reason changes, and otherwise at most once a minute for `last_answer_at`.

The state format number stays as 1.2.4 has it: one table is added and nothing is changed. `POST /v3/links` answers `503 unavailable` while an update is running, so no older daemon ever sees the new commands. WP1 checks that a 1.2.4 daemon opens a state with this table. If it does, the release lists `1.2.4` in `updates_from`; if not, it lists none, and that goes in the PR.

---

## 3. The call

The token is `ncal_` plus base64url of `{"url", "code", "scope", "workloads"?}`, encoded as `JoinToken` is. `url` is the full `https://` address of the website's one route.

```http
POST <url>
Authorization: Bearer <key>          (43 characters of base64url; absent in a check call)
Content-Type: application/json

{ "check": true, "code": "…" }                                              step 2 of setup

{ "code": "…",                                                              until connected
  "cluster_id": "3f0c7a52-…", "version": "1.2.5", "wait": 30000,
  "running": ["01J…"],
  "answers": [ { "id": "01J…", "status": 200, "headers": {"content-type": "application/json"}, "body": "…" } ] }
```

```json
{ "name": "acme-prod", "now": 1797840000000,
  "requests": [ { "id": "01J…", "before": 1797840300000, "method": "POST", "path": "/v3/deploy",
                  "headers": {}, "body": {"resources": []} } ] }
```

- `now` and `before` are the website's clock. A request may start for `before - now` ms, counted on the cluster's monotonic clock from the arrival of the answer.
- `running` lists the requests the cluster still works on. The website gives again every request that has no answer and isn't in `running`. Two calls can cross, so the loop ignores a request it already runs and repeats the answer of one it has finished. That is the only redelivery rule: there are no leases and no timers.
- An answer counts as delivered when its call gets `200`.
- `wait` is how long the website may hold the call. A website may ignore it. A call that only brings answers sends `0`.
- Any status but `200` is a failure. `401` means the key or the code was refused. `413` means the answers were too large: the largest one is replaced by the "ask for less" error and the call is sent again.

---

## 4. The loop: `daemon/src/link/mod.rs`

`LinkTask` is a `LeaderTask` like `UsageDeliveryTask` (`usage/deliver.rs`): only the leader calls the website, and the loop dies with the term. For each row of `link` it keeps in memory the running requests, the finished answers and the requests already answered in this term.

- **At most two calls at once per link**: one that waits, and one that brings answers as soon as they are ready.
- **After an empty answer** the next waiting call starts 2 s after the last one started, or at once if the website held it longer than that. After an answer with requests it starts at once.
- **After a failure** the pause is 1, 2, 4, 8, 16, then 25 s. Connecting may take 5 s, a whole call 40 s.
- **Up to 32 requests run at once** per link. The rest wait, and their `before` is checked when they start.
- **A tick every 200 ms** drops the links whose row is gone, with their calls and requests.

Calls use the target policy, the trust roots and the connector of `webhooks::post_signed`, in a new `webhooks::post_json` that also returns the body (at most 8 MiB). Redirects are not followed.

To carry out a request:

1. `ctx.raft.read_barrier()`. If it fails, answer `503 unavailable`. A leader that was cut off therefore does and tells nothing.
2. Refuse `follow` on any path with `400 invalid`.
3. Build the `http::Request`. Drop `Authorization`, `Host`, `X-NCA-*` and the relay headers. For a write without an `Idempotency-Key`, set it to `link-<request id>`.
4. Put `LinkCaller(id)` in its extensions and call the admin router the daemon serves, with its outer layers, through `tower::ServiceExt::oneshot` (`tower` 0.5 is already in `Cargo.lock` through axum; it becomes a direct dependency with the `util` feature). The API server puts that router in a `OnceLock` that `LeaderContext` reads.
5. Read at most 4 MiB of the answer. A longer one becomes `413` with "the answer is larger than 4 MiB: ask for less, for example with `tail` or `limit`".

---

## 5. Authority: `api/v2/mod.rs`

`authenticate` looks for `LinkCaller` first. With it, the bearer is ignored and the caller is `Principal::Token { id: link id, role }` from the link's token row; everything after that is today's code. Before the scope gate, a link gets `403` for:

| Route | |
|---|---|
| `Gate::Local`, `Gate::Join` | already refused without a local socket |
| `GET /v3/backup`, `GET /v3/restore-authority` | |
| `POST /v3/tokens`, `DELETE /v3/tokens/{id}` | `:confirm` stays: it finishes a worker invite |
| `POST /v3/machines:invite` with role `controller` | in `may_invite` |
| `POST /v3/links`, `DELETE /v3/links/{id}` | |

`audit::actor` prints `link/<id>` for an id that starts with `link_`. New audit actions: `link.added`, `link.removed`.

| New route | Gate |
|---|---|
| `POST /v3/links` `{"token"}` | Admin |
| `GET /v3/links` | Read |
| `DELETE /v3/links/{id}` | Admin |

---

## 6. From start to end

The owner makes a token on the website and runs `nca setup <token>`. The CLI asks the website whether the token is good and what the cluster is called, installs the daemon, creates the cluster and adds the link. The leader's first call carries the code and the new key; the website ties that key to the cluster ID and answers `200`; the cluster forgets the code. From then on the leader asks every 2 s. When someone deploys on the website, the next answer holds a `POST /v3/deploy`. The cluster runs it as the link, and the following call brings the result back.

---

## 7. Work packages

One PR each into `release/1.2.5`, in this order. Models and rules as in [AGENTS.md](../../AGENTS.md).

| | Work | Files | Records |
|---|---|---|---|
| WP1 | `nca setup`, `nca join` installs, old commands gone | `cli/args.rs`, `cli/mod.rs`, `main.rs`, `install.rs`, `api/v2/local.rs`, messages that name the old commands, `daemon/tests/` that run them, `scripts/live/` | VSET-001 |
| WP2 | State, routes, authority, audit | `state/links.rs`, `state/schema.rs`, `types.rs`, `api/v2/links.rs`, `api/v2/mod.rs`, `api/v2/scope.rs`, `api/audit.rs`, `cluster/mod.rs` | VLINK-003, 004 |
| WP3 | The loop, `nca setup TOKEN`, `nca link` | `link/mod.rs`, `leader.rs`, `api/mod.rs`, `webhooks/mod.rs`, `cli/` | VLINK-001, 002, 005, 006, 007 |
| WP4 | Python `cluster.links`, API contract, README, `../nabedra-docs/container-apps` | `sdk/python/src/`, `docs/api/v3.md`, `README.md` | |
| WP5 | Checks, and the 8 older records to check again ([list](../../docs/testing/1.2.5/README.md)) | `docs/testing/1.2.5/daemon/helpers/` | all |

WP1 doesn't need WP2, so the two can run at the same time. The checks share one test website, `helpers/shared/website.py`: one route, both kinds (answers at once, holds the call), and switches for the faults the records name. An older record's check script gets the new command when that record is checked again.

When WP5 is done, the marks and the notes in `docs/product/` change in the same PR: the use case of the link, journey 1 (`nca setup`) and the link in `ARCHITECTURE.md`.

The website's side for nabedra.com is planned in `nabedra-web`.
