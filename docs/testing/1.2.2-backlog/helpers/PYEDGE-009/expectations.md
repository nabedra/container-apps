# PYEDGE-009: expectations, fixed before the first run

Record: "Missing names raise NotFoundError". Product: daemon `~/nca123/rel/nca-99c364ed` (commit `99c364ed`), Python SDK of this
branch (`sdk/python/src`), admin API v3. Live cluster of 3 controllers (m1 `.11`, m2 `.12`, m4 `.14`) and a worker (m3 `.13`),
subnet 172.31.239. Nothing below is changed after a run; a failed expectation is reported as it is.

## How the record is read (names the reading table of the backlog README gives, and what it lacks)

| The record says | Read on 1.2.2 as | Source |
|---|---|---|
| the 10 collections with `get`: `apps`, `machines`, `secrets`, `registries`, `connections`, `volumes`, `crons`, `crons.runs`, `webhooks`, `prices` | the 10 collections of today's SDK that have `get`: `apps`, `machines`, `secrets`, `certificates`, `volumes`, `jobs`, `jobs.runs`, `webhooks`, `prices`, `machine_scale` | table rows `crons` to `jobs`, `CronRun` to `JobRun`; `registries` and `connections` are removed (`registries` row, `connects_to` row; v3.md "Routes and authorization", last paragraph); `certificates` (1.2.1) and `machine_scale` (1.2.2) are new |
| `volumes.get` of a name | `volumes.get(volume_id)`: volumes are read by ID (`GET /v3/volumes/{id}`) | RES-018 row of "Readings settled later" |
| the 6 app calls | `apps.status`, `pods`, `logs`, `stop`, `history`, `rollback`, and today's others that take an app: `get`, `sources`, `start`, `restart`, `metrics`, `metrics_push`, `set_max_runtime`; `apps.remove` is read with the removals | the record asks for "today's others such as start, restart, metrics push" |
| "the two removals the plan makes idempotent, `apps.remove` and `registries.remove`" | `registries.remove` is gone. The removals that the contract makes idempotent today are listed in X4 | v3.md; v2.md rows kept by v3.md |
| `expected_revision` | `if_version` | table |
| "the revision" | `cluster.status().revision` ("Revision counts committed changes to desired state") | `status.py`, `ClusterStatus` |
| `request_id` | `ContainerAppsError.request_id` (the `X-Request-Id` of the answer, the envelope's `request_id` wins) | `errors.py` |

What the table does not cover and is therefore not invented: nothing else needed; the singleton collections (`prices`,
`machine_scale`) and `jobs.runs` need the "cannot exist" listing below.

## X1 Inventory

By introspection of a `Cluster` the check collects every collection (attribute of `Cluster`, and `jobs.runs`) that has a public
`get`. The set must be exactly the 10 above; `Cluster` has no attribute `registries`, `connections` or `crons`. The check also
collects every public method of `apps` whose first parameter is `app_id` and fails when one is missing from the table of X3.

## X2 The 30 cases of the 10 collections

Clients: `A` on m1, `B` on m2, `C` on m4, all with the admin key (three `Cluster` objects). Every `NotFoundError` below must satisfy
the same six conditions (N1 to N6): N1 `type(e) is NotFoundError` (the exact class); N2 `e.status == 404` and `e.code == "not_found"`;
N3 `e.message` is non-empty, is the `message` of the answer's error envelope, and is not the SDK's own fallback `HTTP 404`;
N4 `e.request_id` is a non-empty string equal to the answer's request ID (envelope field, else `X-Request-Id`); N5 the server
answered exactly once (the SDK did not retry a 404); N6 the call raised, it returned nothing (no `None`, no empty object). N3 and N4
are read from the answer as the SDK received it (`error_from_wire` is wrapped by the check, not by the product).

| Collection | `get` argument | never existed | deleted by `B` just before | exists as another kind |
|---|---|---|---|---|
| `apps` | app ID | unknown DNS label, read on A, B and C | an app deployed through A and removed through B; then read at once on A, C and B (no sleep between) | the ID of each job, webhook and secret, and of each machine, volume, certificate and run that is a valid app ID |
| `jobs` | job ID | same | a job deployed through A and removed through B | same, with the ID of an app, webhook, secret ... |
| `secrets` | name | same | a secret set through A and removed through B | same |
| `webhooks` | ID | same | a webhook deployed through A and removed through B | same |
| `machines` | machine ID | unknown ID | the worker m3, drained and removed through B, last step of the run | the ID of an app, job, webhook, secret, volume, certificate and run |
| `volumes` | volume ID | unknown ID | a retained volume of a removed app, disposed through B (`volumes.remove`) | the ID of an app, job, machine, run, certificate ... |
| `certificates` | 12 lowercase hex characters | unknown ID | a certificate added through A and removed through B | an app whose ID is 12 hex characters, and the 12-hex machine, volume or run IDs if any |
| `jobs.runs` | run ID | unknown ID | CANNOT EXIST: a run is never deleted by itself; v3.md: "The finished runs stay in the history after the removal" of the job. Extra observation: after the job is removed through B the run is still returned by A and C | the ID of an app, job, machine, volume, certificate |
| `prices` | none (one sheet) | no sheet deployed: `prices.get()` on A, B, C | a sheet deployed through A, removed through B, read on A, C, B | CANNOT EXIST: there is no name for another kind to occupy. Extra observation: with a machine scale deployed and no sheet, `prices.get()` is `NotFoundError` |
| `machine_scale` | none (one scale) | none deployed: read on A, B, C | deployed through A, removed through B, read on A, C, B | CANNOT EXIST, as for `prices`. Extra observation: with a price sheet deployed and no machine scale, `machine_scale.get()` is `NotFoundError` |

So 27 of the 30 cases exist and 3 are listed as impossible (`jobs.runs` deleted, `prices` other kind, `machine_scale` other kind).
"Exists as another kind": every identifier of another kind that the target's own argument check accepts is tried against the
target (a matrix); an identifier that the SDK refuses before sending anything (`ValidationError` without a request ID, for example
a name with a colon given to `apps.get`) is listed as "refused locally" and does not count as the case. Each collection must have at
least one such identifier that reaches the server (apps, jobs, secrets, webhooks, machines, volumes, runs from an app of this run;
certificates from the app of 12 hex characters). A case passes when every call of it satisfies N1 to N6.

Case-specific procedure and expectations:
- Before the deletion the resource is read once on A and must exist (the case is meaningful only then). The deletion call must
  return; the three reads follow it at once, in the order A, C, B, each time-stamped.
- `volumes` deleted: `volumes.remove` answers `ConflictError` while the removed app still holds its allocation (PYCMP-005 saw it);
  the call is repeated every 3 s up to 180 s. The disposal is asynchronous (`VolumeStatus.state` becomes `deleting`, the SDK
  docstring says "Cleanup may still be pending"). Expectation: the reads at once after the call raise N1 to N6 OR return the
  volume in state `deleting`; in the second event the reads are repeated every 1 s up to 120 s, on A, C and B, until all three
  raise. The case is "true at once" if the first reads raise, "true after N s" otherwise, and the note says which. Only a case
  that never raises within 120 s is false.
- `machines` deleted: all apps and jobs of the run are removed first; `machines.drain(m3, timeout="2m")` then `machines.remove(m3)`
  through B. If either is refused, the case is "not observed" and the reason is reported.
- `jobs.runs`: the run of a job that ran once (`busybox echo`) and finished (`wait`).

## X3 Calls that name a missing app

Missing app `ghost-<tag>` (a valid ID, never deployed). Calls, each on A: `get`, `status`, `pods`, `history()`, `history(limit=1)`,
`logs()` (not following), `logs(follow=True)`, `logs(pod_id="never", tail=5, stream="stderr")`, `stop`, `start`, `restart`,
`rollback(1)`, `rollback(0, if_version=1)`, `metrics`, `metrics_push("q", 1.0)`, `metrics_push("q", 1.0, pod_id="never")`,
`sources`, `set_max_runtime("1h")`, `set_max_runtime(None)`. Expectation for each: N1 to N6; and the server answered with `404`.
- `logs`: the error is raised by the call `apps.logs(...)` itself, before it returns an iterator, for `follow` false and true (the
  SDK opens the stream in the call: `AppCollection.logs` returns `LogStream(self._transport.stream(...))`). It is raised in less
  than 5 s on the call, and no iteration is made: the check never calls `next` on a result because there is none; a call that
  returns an iterator is a failure. The elapsed time of each call is reported with `uptime`.
- Nothing changes: before the first call and after each call `cluster.status().revision` is read and must be equal to the first
  value; before the first call and after the last call every list is snapshotted (X6) and the two snapshots must be equal. No
  deploy, removal or other write of the run happens inside the window.
- Afterwards the app `ghost-<tag>` is deployed (busybox `httpd`). `apps.status(ghost).stopped` must be `False` (the `stop` of
  the missing app did not leave a flag), `apps.history(ghost)` must hold exactly 1 revision (the `rollback` left none) and
  `apps.metrics(ghost).custom` must be empty (the `metrics_push` left no sample). This is an extra check of "change nothing".

## X4 Removals of a missing name

Removals of today's contract that are idempotent for a name that does not exist (`removed: false`): `apps.remove` (v2.md
section 11.2: "Missing app -> `removed: false`, revision unchanged"), `machines.remove` (v2.md: "Missing -> `removed: false`"),
`secrets.remove` (v2.md), `tokens.revoke` (v2.md: "Idempotent"), `certificates.remove` and `machine_scale.remove` (v3.md:
`{"removed": false}`), and `jobs.remove`, `webhooks.remove`, `prices.remove` (rows kept by v3.md; the SDK docstrings call them
idempotent; the daemon files `decl_cron.rs`, `decl_webhook.rs`, `decl_prices.rs` answer `removed: false`). `registries.remove` is
gone. Not made idempotent by any text: `volumes.remove` (retained disposal) and `jobs.runs.cancel` (v2.md: "Idempotent; a
terminal run is returned unchanged", that is for an existing run). For these two the expectation is `NotFoundError` (N1 to N6),
because no document makes them idempotent and the record says no call returns `None` in place of the error; if one returns
`None`, that is reported as observed, with the note that no document decides it.

For each idempotent removal, with a name that never existed, and (for every removal whose resource the run deleted in X2: apps, jobs, secrets, webhooks, certificates, prices, machine_scale and, as the last step, machines) again
with the name of the resource deleted in X2: the call returns, no error; the result `is None`; `status().revision` before and after
are equal and the lists (X6) before and after are equal. The literal sentence "return `None`" is judged on `is None`. I know from
the source that `AppCollection.remove` ends with `return []` (it returns `list[Change]`), so the prediction is that
`apps.remove` returns `[]` and not `None`; that is reported as observed false for the literal sentence, with the other half
("no error, revision unchanged, lists equal") reported separately. Removals also called with their options: `apps.remove(...,
disconnect=True)`, `machines.remove(..., force=True)`, `certificates.remove(..., force=True)`.

## X5 Negative control

A copy of the SDK (`cp -rL`, outside the clone) in which every answer `404` makes the call return `None`: `Transport.request`
catches `NotFoundError` and returns `None`, and the decoders of an answer (`spec_from_wire` and each `_from_wire` of `status.py`)
return `None` for `None`. The same check, on a fresh cluster of the same shape, must exit non-zero and fail the 404 cases (X2, X3)
with "returned `None`" (or an instance instead of the error) lines for the `get` of the 10 collections and for the
calls that ignore the answer (`stop`, `start`, `set_max_runtime`, `metrics_push`). The idempotent removals and the other
checks are not touched by the mutation and must still pass. The mutant's diff is printed at the top of its log. The
product is unchanged: `git diff` of `sdk daemon` after the run is empty.

## X6 Definitions of "equal"

A snapshot is the list of normalised items of: `apps.list()`, `jobs.list()`, `jobs.runs.list()`, `secrets.list()`,
`webhooks.list()`, `certificates.list()`, `volumes.list()`, `machines.list()`, `tokens.list()`, and `prices.get()` and
`machine_scale.get()` as "absent" or `to_dict()`. An item is normalised to `to_dict()` plus its `version` where it has one, else to
its dataclass fields; a machine is normalised to `id, address, role, ingress, zone, labels, state` (its `last_seen` and measured
resources move on their own). Two snapshots are equal when the normalised values are equal in order. Revisions are compared as
integers.

## X7 Where each sentence of the pass criteria is observed

1. 10 collections x 3 cases, `NotFoundError` with non-empty `request_id`: X2 (27 existing cases and the 3 listed as impossible).
2. 6 (today 19) app calls raise `NotFoundError`, every list equal before and after: X3.
3. `apps.remove` and `registries.remove` return `None`, revision unchanged: X4 (today's removals).
4. Negative control: X5.
5. Evidence: commit hash, case table (`assets/PYEDGE-009/cases.tsv`), run log.

Rerun: `bash docs/testing/1.2.2-backlog/helpers/PYEDGE-009/run.sh` (`LIVE_PREFIX=nca-bl-pyedge009 LIVE_SUBNET_PREFIX=172.31.239
LIVE_CLONE=t12`).

## X8 Part `wf`: a fault of the harness found in the first run, and the one rerun of that part

Written after the first full run and before the rerun. In the first run the identifiers of "a name that never existed" for the
server-issued kinds were `never-<tag>-...` strings: not the shapes the cluster issues (machine: 16 hex characters, volume:
`v-` and 16 hex, run: `r-` and 16 hex, token: 12 hex). The daemon parses a machine ID before it looks the machine up
(`daemon/src/api/v2/machines.rs:25-39`, `machine_id`): a string that is no machine ID is answered `404 not_found`, a
well-formed unknown ID takes the lookup path whose answer is `removed: false` (`machines.rs:660-665`). So the first run's
`machines.remove(...)` of a malformed ID raised `NotFoundError` and was not the case X4 means ("a name that never existed").
The same holds for the unknown IDs of `volumes` and `jobs.runs`, where the first run only exercised the malformed path. Both
sets of results stay in the note; nothing of the first run is replaced.

The part `wf` runs once, on the cluster left after the first run (3 controllers), with these well-formed unknown identifiers:
machine `00000000000000ff`, volume `v-00000000000000ff`, run `r-00000000000000ff`, token `0123456789ab`. Expectations, the same
as before: `machines.get`, `volumes.get`, `jobs.runs.get` on A, B and C raise N1 to N6; `machines.remove` (also `force=True`)
and `tokens.revoke` return `None` with the revision and every list unchanged; `volumes.remove` and `jobs.runs.cancel` raise
N1 to N6 (X4: no text makes them idempotent). Command: `python3 check.py --part wf --out <dir>`.
