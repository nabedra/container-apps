# 1.2.4

Two use cases from [docs/product/USE_CASES.md](../../docs/product/USE_CASES.md), asked for by the owner on 2026-12-21:

- "My app is ready within 1 second of the deploy when a machine has room and already holds the image."
- "NCA updates itself. It checks every day, and my apps and deploys never stop. I can also start an update by hand."

The other partly proven use cases (Let's Encrypt, external disks, machines that come and go) wait for a real AWS account and are not part of this release.

Working branch: `release/1.2.4`, cut from `main` at `e7db1b6f`. The crate and the SDK become 1.2.4. The six records are in [docs/testing/1.2.4](../../docs/testing/1.2.4/daemon/STATUS.md) and were frozen before any product code.

## 1. Ready within 1 second

Record VSTART-001. The time runs from the moment the client sends the deploy until the pod's Ready event arrives at a watch. Ready keeps its meaning: with no health check declared, a TCP connect to the pod's port succeeded.

Before 1.2.4 the median was 1.2 to 1.5 s and 95% of pods were ready within 2.4 to 3.6 s (PERF-011, VPERF-001). The work is to find where that time goes on each step of [what happens when I deploy](../../docs/product/ARCHITECTURE.md) and remove the waiting: timers and polls on the path from the stored deploy to the machine, the container start, the first readiness probe and the report back.

Rules for the change:
- No pod is reported Ready before a connect to its port succeeded.
- Nothing is made faster by doing work ahead for apps that were not deployed (no pool of spare containers).
- Rollouts keep their order: a new pod is ready before an old one stops.

## 2. NCA updates itself

Records VUPD-001 to VUPD-005.

### What the operator learns

Nothing, by default: a cluster checks once a day and moves to a newer release by itself.

| | Python | Command line | API |
|---|---|---|---|
| See the state | `cluster.updates.status()` | `nca update status` | `GET /v3/update` |
| Update now | `cluster.updates.start()` | `nca update` | `POST /v3/update:start` |
| Turn the daily update off, or use a mirror | deploy `Updates(automatic=False, source="https://…")` | `nca deploy` with kind `updates` | the deploy batch |

`start` checks the source first and answers with the status. With nothing newer it changes nothing and says so. Both calls need an admin key.

The status holds: the version the cluster runs, the version it is moving to (if any), the state (`idle`, `updating`, `stopped`), whether the daily update is on, the source, the time and result of the last check, the time of the next one, and one row per machine with its version, its state (`waiting`, `updating`, `updated`, `failed`) and, when it failed, the reason in words.

Events: `update.available`, `update.started`, `update.machine_updated`, `update.machine_failed`, `update.finished`, `update.stopped`.

### A release

A release is a directory at the source with three kinds of file:

- `release.json`: `{"version": "1.2.5", "updates_from": ["1.2.4"], "assets": {"linux-amd64": {"name": "nca-linux-amd64", "sha256": "…", "size": 1}, "linux-arm64": {…}}}`
- `release.json.sig`: an Ed25519 signature of the exact bytes of `release.json`, base64.
- the binaries the assets name.

The default source is `https://github.com/nabedra/container-apps/releases/latest/download`. The public keys a daemon trusts are compiled into it from files in the repository; there can be more than one so a key can be replaced. The trusted keys can't be changed through the API: whoever holds an admin key must not be able to run their own program as root on every machine. `release.yml` writes and signs `release.json`.

A daemon installs a release only when all of this holds: the signature verifies against a compiled-in key, the version is higher than its own, `updates_from` lists the version it runs, and the downloaded binary has the size and SHA-256 the signed file names. Otherwise it keeps its version and the status says why.

### How the cluster moves

1. A controller checks the source once a day (at a time spread over the day per cluster, so that all clusters don't ask at once) or when asked. A newer acceptable release is stored in the cluster state as the target. From then on a daemon accepts peers of the old and of the new version, and of no other.
2. Machines move one controller at a time: the followers first, the leader last, after it hands the lead to a controller that already runs the new version. Workers follow, a few at a time (at most 1 in 20, at least one).
3. A machine downloads and checks the binary, puts it beside the old one, swaps it in with a rename and restarts its daemon. Pods are not touched: they already survive a daemon restart.
4. The next machine starts only when the one before is back: active, on the new version and, for a controller, caught up with the log.
5. A new binary that doesn't come back within 2 minutes is replaced by the old one on that machine, by a guard that doesn't depend on the new binary working; one that keeps exiting is undone sooner. The machine keeps running the old version, the update stops there, and the status names the machine and the reason. The cluster keeps working with both versions. The next daily check, or `start`, tries again.
6. When every machine runs the new version the target is cleared and only that version is accepted again.

A daemon killed at any point of step 3 comes back as an intact old or new binary, never half of one, and the update goes on.

### The rule "no backwards compatibility"

AGENTS.md says: "No backwards compatibility: no migrations, shims or fallbacks for old names or formats." The use case says: "NCA updates itself … my apps and deploys never stop."

Reading chosen: both hold. 1.2.4 gets no code that reads an older format, and nothing has to update *to* 1.2.4 (1.2.3 was never published; 1.2.4 is the first release that can update itself). A release says in `updates_from` which versions can move to it in place. A release that changes a stored or wire format lists none until the owner decides otherwise, and a cluster then stays on its version and says so. What such a release should do instead is a later decision; it stays under "Missing today" in the journeys.

The other reading (every release must be reachable from the one before, with migrations) was not chosen: it reverses a standing rule that only the owner changes.

### What is not in 1.2.4

- Updating the Python SDK on the operator's machine. That is `pip`.
- Going back to an older release once every machine has moved.
- A release that changes a format (see above).
- The release key. The owner creates it before the first published release; until then the repository holds the public half of a key made for this run, and the private half is on the owner's laptop only.
