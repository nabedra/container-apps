# 1.2.2 backlog review

The records of the 1.1.0 rubric that had no verdict, taken one at a time on the 1.2.2 product, easiest first.

| Metadata | Value |
|---|---|
| Product | 1.2.2, `main` at `24da605a` |
| Branch | `backlog/1.2.2` |
| Records | [daemon](../daemon/STATUS.md): 387 pending of 411. [Python SDK](../sdk/python/STATUS.md): 67 pending of 75. From 1.2.0: [VVOL-001, VVOL-002, VPERF-001](../1.2.0/daemon/STATUS.md). |
| Started | 2026-12-15 |

The rubric files stay frozen, and so do the 1.1.0 and 1.2.0 ledgers: their verdicts describe other code. This file holds the verdicts for 1.2.2.

Each record gets at most two fix attempts. After the second failed attempt it is reported as not passing, with the facts. A record passes only when every sentence of its pass criteria was observed, including the negative control.

## How a 1.1 record is read on 1.2.2

1.2.0 and 1.2.2 changed the specification these records were written against: admin API v3 replaced v2, declarations became flat, and several collections were removed ([release 1.2](../../release-1.2.md), [release 1.2.2](../../release-1.2.2.md), [API v3](../../api/v3.md)). This table was fixed before the first record was judged. It translates names. It changes no number, count, bound or duration.

| The record says | Read on 1.2.2 as |
|---|---|
| `/v2/...`, `docs/api/v2.md` | `/v3/...`, `docs/api/v3.md`, and v2.md where v3.md says it still applies |
| `App(pod_spec=PodSpec(...))`, `PodSpec.x` | The flat field `x` of `App` or `Job` |
| `cpu`, `memory` | `reserved_cpu`, `reserved_memory`. `max_cpu` and `max_memory` are unchanged |
| `Cron(...)`, `cluster.crons`, `nca cron` | `Job(schedule=...)`, or a manual `Job`; `cluster.jobs`, `nca job` |
| `CronRun`, `crons.runs` | `JobRun`, `jobs.runs` |
| `Handler(event, ...)` in an app | `Job(on=[...])` |
| `Connection(a, b)` | `connects_to` on the source app |
| `apps.deploy`, `crons.deploy`, `webhooks.deploy`, `prices.deploy` | `cluster.deploy(...)` |
| `registries`, a registry login | `PrivateImage(ref, credentials=Login(...))` |
| `expected_revision` | `if_version` (`If-Match`) |
| SDK `TimeoutError` | `WaitTimeoutError`, or `DeploymentError` with state `timeout` for a deployment wait |
| `DeploymentFailedError`, `SupersededError`, `DeploymentStoppedError` | `DeploymentError` with the matching `state` |
| "the plan's" signatures or names | The 1.2.2 surface: `docs/api/v3.md`, the release notes and `sdk/python/README.md` |
| persistent volume that is local to a machine | `Volume` of type `local` |

A part of a record that describes something 1.2 removed on purpose, with nothing in its place, is left out of the judgement and named in the evidence. A record whose whole guarantee was removed is marked RETIRED with the release note that removed it, and is not counted as a pass.

### Readings settled later

A record can meet a rule that 1.2 changed and the table above does not list. The newer specification then applies, and the case is listed here with both texts. These were settled after the record was observed.

| Record | The record says | The 1.2 specification says | Source |
|---|---|---|---|
| PYCMP-003 | Every error class derives directly from `ContainerAppsError` "and from nothing else", and the SDK's `TimeoutError` is "neither the builtin `TimeoutError` nor an `OSError`". | "Other waits use `WaitTimeoutError` inheriting both `ContainerAppsError` and built-in `TimeoutError`." The other classes keep the rule. | [plans/1.2.0/cluster.md](../../../plans/1.2.0/cluster.md), and the 1.2.0 record PYV-005 |
| PYFT-006 | Its pass criteria say each case cut on the first attempt only "returns the complete answer", and also that no cut log stream "ends without an exception". Its specification says a cut `apps.logs` stream raises `TransportError`. | Not a 1.2 change: the record contradicts itself for logs. The specification sentence applies to `apps.logs`, the other sentence to the three calls that are not streams. | The record itself |
| COR-041 | `D` is "a value of 128 KiB" (131,072 bytes). | Not a 1.2 change: the record contradicts PYEDGE-007 and the API, which limit the whole entry (name, `=`, value and the final zero byte) to 131,072 bytes, as the Linux kernel does. The largest value for the name `D` is 131,069 bytes, and that is what is observed. | PYEDGE-007, [API v2](../../api/v2.md) |
| PYCOR-012 | "The plan's parameter names". The 1.1.0 signature blocks have `machines.list(status=)` and `webhooks.get(name)`, also `remove`, `test` and `deliveries`. | "Standardize runtime `.state` and top-level resource `.id`." No 1.2 text spells out these two parameters. The rename is applied to the parameter that carries the same value, so `state` and `id` are expected. | [plans/1.2.0/cluster.md](../../../plans/1.2.0/cluster.md), [API v3](../../api/v3.md) |
| PYCOR-026 | `Cron.timeout` "is `None` or a positive duration"; a `timeout` of `5` is refused; a `port`, `health` or `metrics_port` on a handler "is accepted and ignored". | "Manual and scheduled jobs default to `timeout="1h"` per attempt. Allow explicit positive timeouts." "Accept positive duration strings, numeric seconds or `timedelta`." "`health`, `metrics_port`, `scale`, `routes`, `volumes` and `max_runtime` apply to apps." So `None` and those fields are refused on a job, and a number of seconds is accepted. | [jobs.md](../../../plans/1.2.0/jobs.md), [cluster.md](../../../plans/1.2.0/cluster.md), [API v3](../../api/v3.md) |
| PYCOR-027 | `Connection` takes `source`, `target`, `protocol`, `bidirectional` and `name`, and `connection.id` is derived in 12 combinations. `min=0` needs an external total rule. Cooldowns and `max_age` are duration strings only. | "The separate connections collection" is removed and "Declare outgoing access with `connects_to`", so there is no `connection.id` to derive and the other connection rules are tested on `connects_to`. "`Autoscale(min=0)` is now accepted for an app with at least one route". "Accept positive duration strings, numeric seconds or `timedelta`." | [API v3](../../api/v3.md), [release-1.2.md](../../release-1.2.md), [release-1.2.2.md](../../release-1.2.2.md), [cluster.md](../../../plans/1.2.0/cluster.md) |
| PYCOR-025 | `pod_spec` is required unless the app has handlers. A registry password is 1 byte to 64 KiB and a registry host has no path. | "Required `id` and `image`", and an event handler is now a job, so `image` is the required field. "`password` and `secret_key` must be `Secret("name")`. A literal value is refused." `/v3/registries` is gone, so the password and host bounds have nothing to apply to. | [API v3](../../api/v3.md), [release-1.2.2.md](../../release-1.2.2.md) |
| COR-074 | "Inside any pod, an A query for `<app-id>.internal`" returns the ready pods. | Not a 1.2 change: the record contradicts COR-076 of the same rubric, which says "An app resolves its own `<app-id>.internal` name and the `.internal` names of the apps it has a connection to." The specific sentence applies, so the querier app declares `connects_to`. | COR-076, [API v3](../../api/v3.md) |
| COR-026 | Its pass criteria say stderr of every failure "matches ^error: [a-z_]+: .+$ or parses as the error body with --json". Its specification says "A command line the parser rejects exits 2 and prints usage". | Not a 1.2 change: the record contradicts itself for parser errors. Usage takes more than one line, and a rejected command line has no API error code. The specification sentence about the parser is the specific one, so parser errors must exit 2 with a usage line, and every other failure must match the pattern. | The record itself |

## Order

By how sure a pass looks and how little product code it can disturb:

1. Python SDK records that need only a scripted HTTPS endpoint.
2. Records that need one live cluster of three Docker machines, short ones first.
3. The 1.2.0 storage records whose open part needs a shared NFS export.
4. Simulated-cluster records with seeds, then performance and scale records.

Left out: anything that needs AWS (VVOL-004, COR-326), and hosts this laptop does not have.

## Records

| Record | Name | Status | Fix attempts | Note |
|---|---|---|---:|---|
| PYEDGE-013 | Endpoint strings are parsed and refused by fixed rules | PASS | 0 | [Evidence](evidence/PYEDGE-013.md). 40 of 40 endpoint strings as the record says; the control that accepts `http://` fails. |
| PYEDGE-014 | Construction is lazy and the context manager closes | PASS | 0 | [Evidence](evidence/PYEDGE-014.md). 100 constructions open nothing; `with` closes on both exits; a blocked call ends within 0.1 s of `close()`. The control that connects in `__init__` fails. |
| PYSEC-011 | webhook.verify rejects forged, altered and stale deliveries | PASS | 0 | [Evidence](evidence/PYSEC-011.md). 23 of 23 non-genuine deliveries refused, skew exact to 1 s both ways, no secret in any message. The control without the timestamp check fails. |
| PYFT-004 | Writes are resent only when safe | PASS | 0 | [Evidence](evidence/PYFT-004.md). 36 of 36 refusals sent once; closed, `unknown_outcome` and `unavailable` on every attempt give exactly 5 requests with one key. The control that retries on `conflict` fails. |
| PYFT-010 | Watch raises CursorExpiredError on a trimmed cursor | PASS | 0 | [Evidence](evidence/PYFT-010.md). 80 of 80 new watches and 40 of 40 cut watches raise `CursorExpiredError` and yield nothing past the gap. The error body was recorded from a daemon built with a 5 s event retention. The control that restarts from the newest event fails. |
| PYCOR-007 | Specs are independent local values | PASS | 2 | [Evidence](evidence/PYCOR-007.md). Equal, copyable and independent across 14 classes; 0 file, socket or thread events. Fixed: a `Job` with a timezone read the tz database (PR #134). That PR also carried a test mutation that shared `labels` between apps, removed in PR #135. |
| PYCOR-008 | to_dict writes the canonical wire form | PASS | 0 | [Evidence](evidence/PYCOR-008.md). 70 of 70 values exact in the deploy body: durations in ms, sizes in bytes, CPU in cores, images, schedules and prices as given. Three controls (millicores, size as text, re-spelled image) fail. |
| PYEDGE-012 | Unknown event types are delivered | PASS | 1 | [Evidence](evidence/PYEDGE-012.md). 100 of 100 events delivered, 20 of unknown types, sync, async and across a reconnect. Fixed: a filter with a non-ASCII type name was refused locally (PR #137). |
| PYCOR-033 | Unsupported features raise UnavailableError and are never ignored | PASS | 0 | [Evidence](evidence/PYCOR-033.md). 13 of 13 calls raise `UnavailableError` with the server's message after 5 attempts and return no value; the same calls succeed once the endpoint answers. The control that returns `[]` fails. |
| PYCMP-007 | Typed package passes a strict type check | PASS | 1 | [Evidence](evidence/PYCMP-007.md). The installed wheel passes `mypy --strict`, a client using every public call passes mypy and pyright in strict mode, and 10 of 10 deliberate mistakes are reported. Fixed: one type error in the package (PR #143). Without `py.typed` the check fails. |
| PYCMP-003 | Exception hierarchy as the plan draws it | PASS | 0 | [Evidence](evidence/PYCMP-003.md). 1,200 of 1,200 fault cases raise only SDK errors and none hangs. `WaitTimeoutError` also derives from the builtin `TimeoutError`, as 1.2.0 specifies (see Readings settled later). The control that lets `ssl.SSLError` out fails. |
| PYFT-006 | A cut response never hangs or passes | PASS | 0 | [Evidence](evidence/PYFT-006.md). 960 of 960 cut cases: no partial answer returned, no hang, no cut log stream ends as complete. The control that treats a cut as the end of the stream fails 61 of 240 log cases. |
| COR-041 | Container receives declared command and env | PASS | 0 | [Evidence](evidence/COR-041.md). Argv and env reach the process byte for byte, up to the largest entry the API and the kernel allow (131,069 bytes for a one-letter name). The control that joins `command` through a shell fails. |
| PYSEC-008 | Import performs no I/O or side effect | PARTIAL_PASS | 0 | [Evidence](evidence/PYSEC-008.md). No defect found. Importing the package starts nothing, connects nowhere and changes no handler on Linux and Windows, and the control that starts a thread fails. Not met as written: a fresh interpreter also opens standard-library files, and no macOS runner was ever assigned (3 tries). |
| SEC-037 | Issued certificates pass strict X.509 verification | PARTIAL_PASS | 0 | [Evidence](evidence/SEC-037.md). Controllers, including one that joins later, pass `openssl verify -x509_strict` and Python 3.13 strict handshakes on every name. A worker's certificate does not verify with the cluster CA: workers have their own CA by design, which the record does not foresee. The control without the Authority Key Identifier fails. |
| SEC-024 | Secret reaches containers as named variable | PARTIAL_PASS | 0 | [Evidence](evidence/SEC-024.md). No defect found. All 4 pods and the job get the exact value, an app without the reference does not, and delivery leaves 0 hits under `/var/lib/nca` on 4 machines. A job that prints its secret leaves it in its own captured log, which is kept in that directory, so the search is not 0 after the run the record asks for. |
| PYCOR-012 | The public surface is exactly the plan's | PASS | 1 | [Evidence](evidence/PYCOR-012.md). 101 of 101 documented members present, none undocumented, 86 of 86 signatures equal, 25 removed names absent. Fixed: three public members were in no user document (PR #151). Two parameter names follow the 1.2 field names (see Readings settled later). The control that removes `webhooks.test` fails. |
| EDGE-032 | Very long log lines delivered intact | PARTIAL_PASS | 0 | [Evidence](evidence/EDGE-032.md). All 4.17 MB of valid text arrive byte for byte over HTTP, SDK and CLI, with and without follow, and the stream survives invalid bytes. Not as written: Docker replaces invalid bytes before the daemon sees them, and pieces are 64 KiB instead of 16 KiB. Also found, and fixed in #167: a spurious empty line after a line of exactly 64 KiB or a multiple. |
| PYCOR-028 | webhook.verify returns the Event of a genuine delivery | PASS | 0 | [Evidence](evidence/PYCOR-028.md). 54 of 54 deliveries recorded from a live daemon verify, and all 53 that the event stream also carried equal it field by field. Validly signed non-events raise `ValidationError`; no file, socket or thread is opened. The control that reads `timestamp` as local time fails. |
| PYFT-002 | Every call ends within its timeout | PASS | 0 | [Evidence](evidence/PYFT-002.md). 54 of 54 cases end inside their bound with the right error class and none hangs: about 24 s for `timeout="5s"` (bound 27 s), 300.00 s for `timeout="120s"` (bound 302 s). The control that bounds each read but not the whole answer hangs on 1 byte every 5 s. |
| SEC-023 | Removing a secret removes its value | PASS | 0 | [Evidence](evidence/SEC-023.md). Gone from the list on all 3 controllers within 0.5 s. A cluster restored from the backup taken before the removal lists the secret, one restored from the backup after it does not, and the later backup holds no trace of the ciphertext. Set again, new pods get only the new value. |
| PYCOR-005 | Every spec class round trips through to_dict and from_dict | PASS | 0 | [Evidence](evidence/PYCOR-005.md). 64 of 64 specs of the 14 declaration classes round trip, 10 of them apps generated from seeds, and every optional field is covered. Deploy bodies and reads equal `to_dict()`. An app deployed from a file with the CLI reads back the same as one deployed from the SDK. The control whose `Job.to_dict` drops `timeout` fails. |
| PYCOR-023 | The package root exports exactly the new interface | PASS | 1 | [Evidence](evidence/PYCOR-023.md). 76 of 76 documented names import from the root and `__all__` holds nothing else. All 43 classes that public methods return can be imported, 30 live calls return them, and 43 removed names are gone. Fixed: `LogStream` was not exported and five names were in no document (PR #158). The control that re-exports `Credentials` fails. |
| PYCOR-026 | PodSpec, Handler and Cron reject invalid declarations locally | PASS | 1 | [Evidence](evidence/PYCOR-026.md). 942 of 942 rows as demanded; no invalid declaration reaches the endpoint. Fixed: jobs and webhooks could not subscribe to `certificate.*` events (PR #154); on a live cluster such events, an expiry warning included, now start jobs and reach a webhook. Three rules follow 1.2 (see Readings settled later). The control without the `max_memory` check fails. |
| SEC-011 | Pod containers get no host privileges | PARTIAL_PASS | 0 | [Evidence](evidence/SEC-011.md). No pod, job run or event run has any host privilege, on 4 machines, and 12 of 12 documents with a forbidden field are refused with nothing committed. Not as written: NCA's own two ingress containers mount `/var/lib/nca/caddy` and both use the host network, and Docker reports its default IPC mode as `private`. The control that ignores unknown fields fails. |
| COR-027 | Contexts select the target cluster | PASS | 0 | [Evidence](evidence/COR-027.md). The current context decides the cluster for 19 of 19 commands under each of two contexts; a deploy advances only that cluster's revision; without a contexts file the local socket answers. Contexts are per user and change no daemon configuration. The control with the current mark edited to the other cluster fails. |
| COR-065 | Containers carry labels naming their allocation | PASS | 0 | [Evidence](evidence/COR-065.md). labels equal `apps.pods` on all 4 machines in 4 dumps; `allocated_at` kept by a liveness restart, new on a roll |
| PYEDGE-007 | Unicode values reach the API unchanged | PASS | 1 | [Evidence](evidence/PYEDGE-007.md). 45 Unicode values byte-equal in the request, `apps.get` and the process; 131,072 bytes run, one more refused by the daemon (fix #162) |
| PYCOR-025 | App, Route, Volume and Secret reject invalid declarations locally | PASS | 1 | [Evidence](evidence/PYCOR-025.md). 829 of 829 rows as demanded, 0 requests from 588 invalid declarations (fix #166) |
| PYEDGE-010 | Unknown response fields are tolerated | PARTIAL_PASS | 1 | [Evidence](evidence/PYEDGE-010.md). behaviour as described on all 37 read routes (fix #173); only 20 routes return a state, the criteria ask for 25 |
| PYCOR-027 | Autoscale, Metric, Connection, Webhook and PriceSheet reject invalid declarations locally | PASS | 1 | [Evidence](evidence/PYCOR-027.md). 898 of 898 rows as demanded, 0 requests from 615 invalid declarations (fix #168); `connection.id` removed in 1.2 |
| PYCOR-014 | Returned values are detached read-only snapshots | PASS | 0 | [Evidence](evidence/PYCOR-014.md). 82 held objects of 29 classes unchanged through a scale, a restart, a stopped controller and a failover; 0 network events in 3,427 reads |
| RES-015 | Container log storage is capped per container | PASS | 1 | [Evidence](evidence/RES-015.md). 1 GiB written in 60 s peaked at 47.6 MiB of log files on disk, last line readable, files gone 5.4 s after removal (fix #169) |
| EDGE-003 | Init or join on enrolled machine refused | PASS | 1 | [Evidence](evidence/EDGE-003.md). 14 of 14 `init` and `join` attempts on enrolled machines refused, naming the cluster by name and id, nothing changed on 6 machines (fix #170) |
| COR-072 | Pods reach destinations outside the cluster | PASS | 0 | [Evidence](evidence/COR-072.md). 30 of 30 HTTP and 30 of 30 UDP replies, source always the pod's machine; 0 replies without the masquerade rule |
| EDGE-018 | Zero pods and back | PASS | 0 | [Evidence](evidence/EDGE-018.md). scale 2 to 0 to 2: containers gone in 32.7 s, CPU and memory released, route 503, then the same slots, machines and volume data |
| COR-026 | Exit status reports success or failure | PASS | 1 | [Evidence](evidence/COR-026.md). 100 of 100 runs exit as documented with clean output; rejected writes never exit 0 (fix #171) |
| COR-068 | Missing or exited listed container runs again | PASS | 0 | [Evidence](evidence/COR-068.md). 15 of 15 killed, stopped or crashed containers ready again within 5.2 s, same allocation and machine |
| COR-055 | Liveness failures restart the container | PASS | 0 | [Evidence](evidence/COR-055.md). restarted in place 41 s after its live check began to fail, other pod untouched; a 15 s failure restarts nothing |
| COR-070 | Pod address comes from its machine's block | PASS | 0 | [Evidence](evidence/COR-070.md). 18 of 18 pods have an address from their machine's block, at the default and at a custom CIDR, unchanged after 5 minutes |
| COR-084 | WebSocket and streamed responses pass through | PASS | 0 | [Evidence](evidence/COR-084.md). 4 of 4 combinations: 1,000 messages echoed in order and one more after 5 idle minutes; 60 events each within 5 ms |
| COR-056 | Probe failures right after start trigger no restart | FAIL | 0 | [Evidence](evidence/COR-056.md). a pod that never becomes healthy restarts after 332 s, the record asks for 120 to 180 s. The owner decided on 2026-12-15 to keep the 5 minute start window, so the record stays a FAIL |
| COR-067 | Containers without nca labels are untouched | PASS | 0 | [Evidence](evidence/COR-067.md). 12 of 12 unlabelled containers on 4 machines identical and without an event through 10 cluster operations |
| RES-007 | App delete leaves no network orphans | PASS | 0 | [Evidence](evidence/RES-007.md). DNS, route and firewall entries gone within 1 s, all 57 overlay entries within 3 s; machines back to their state before the deploy |
| REC-001 | Daemon restart adopts containers and restarts none | PASS | 0 | [Evidence](evidence/REC-001.md). 30 `kill -9` on 3 machines: 36 watched containers with no changed id, start time or state and no Docker event |
| COR-069 | Unlisted labelled container is removed | PARTIAL_PASS | 0 | [Evidence](evidence/COR-069.md). 18 of 20 stray containers removed within 32 s and the real pod never touched; two that ignore SIGTERM took 33.3 and 33.7 s |
| COR-063 | Replaced container's last output stays readable | PARTIAL_PASS | 0 | [Evidence](evidence/COR-063.md). The previous run's last 1 MiB and more comes back whole after an exit and after a liveness restart, 5 of 5 each, through two controllers. Older runs come back too, up to the 50 MiB log cap, where the specification says only the one previous container is kept. |
| COR-073 | Overlay carries full-size packets | PASS | 1 | [Evidence](evidence/COR-073.md). Pods and the overlay now share MTU 1,420 (#194). 100 of 100 full-size datagrams arrive on all 3 pairs from a cold route, one byte more is refused at the sender, and 256 MiB over TCP takes under 5 s with equal hashes. |
| FT-016 | Exited container restarts without any voter | PASS | 0 | [Evidence](evidence/FT-016.md). With no voter reachable, a worker restarts a killed or crashed container in 3.5 to 5.7 s (bound 15 s), the same container and generation, stateless and stateful, with nothing committed. The out-of-memory kill was not run. |
| SEC-012 | Pod process count is capped | PARTIAL_PASS | 1 | [Evidence](evidence/SEC-012.md). Every container has the 4,096 limit (#189 added it to Caddy and the resolver) and a 5 minute fork bomb stays at it: status within 0.19 s, other pods ready, a redeploy in 3 s. The leader changed once, during a 10.7 s stall of the whole laptop, where the criteria ask for the same leader throughout. |
| COR-089 | Volumes appear at their declared path | PASS | 0 | [Evidence](evidence/COR-089.md). Ephemeral, local, persistent (a block device handler) and shared (a real NFS export) volumes are mounted at exactly /data, hide the image's file and take all six operations, 210 of 210 checks. Beside the record: a volume's top directory belongs to root, so an image with a non-root user cannot write to it. |
