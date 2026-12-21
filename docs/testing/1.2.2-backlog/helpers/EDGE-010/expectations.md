# EDGE-010 expectations (fixed before the counted run)

Record: "Malformed declaration rejected whole". On 1.2.2, API v3. Second and last attempt: binary `nca-f9505e7c` (sha256 starts `bc55bdb1`), built from
`f9505e7c` of `backlog/1.2.2`; the first attempt ran on `nca-dc345086` (see "Changes of the check for the second attempt" at the end, written before the run).

## How the record is read on 1.2.2

The README table maps: `apps.deploy`, `crons.deploy`, `webhooks.deploy` to `cluster.deploy(...)`; `Cron` to `Job(schedule=...)`; `Connection(a, b)` to
`connects_to` on the source app; `cluster.crons` to `cluster.jobs`. Written down here because the table lacks them:

- "valid 3-app `cluster.deploy` document": a `POST /v3/deploy` body `{"resources": [item, item, item]}` of items `{"kind", "spec"}`. A defect in a
  job (cron) or a webhook has the kind it needs, so such a document has two apps and the defective job or webhook; the document of an app defect has
  three apps. The defect sits at position `(n - 1) % 3`, so every position is covered.
- `nca app deploy -f` is `nca deploy -f FILE` (`nca --help`: "Apply a v3 JSON batch with a resources array"; the table of IDM-201 says "the command is
  `nca deploy -f`"). The file is the body, byte for byte the text posted directly. The CLI runs on a controller (socket), `--json`.
- The SDK: `ValidationError` is read at the transport of the SDK (`Cluster._transport.request("POST", "/v3/deploy", body)`, the call `Cluster.deploy`
  makes after its own validation), so the SDK's local validation cannot refuse it.
- "cron interval" is a job `schedule` of the interval form (`"10x"`, `"-5s"`, `"0s"`); a cron `timeout` is the `timeout` of a job (the handler's is EDGE-306's).
- A "connection" is `connects_to` of an app (`connects_to` entries); there is no connections collection.
- "Simulated cluster, 3 voters": the live cluster of 3 controllers (`m1`, `m2`, `m4`) and a worker `m3`, as decided for the run. "The fake runtime's
  container starts": `start` events of Docker, read on all 4 machines for the whole run (one `docker events` per machine). "The event count": the events of
  `GET /v3/events` after the cursor taken before the case, without `capacity.needed` and `machine.idle` (made by the leader's capacity task alone).
- Nothing in the record is about `usage.query`, `usage.costs`, prices or price sheets.

## The corpus

`corpus.py`: 57 defective documents, classes U 11 (unknown field at the top, in `scale`, in a scale rule, in a route, in a volume, in the image object, in
a secret reference, in a job, in a webhook, in a webhook secret, beside `kind` and `spec`), T 14 (wrong JSON types), N 4 (`connects_to` entries), D 9
(durations, `0s`, `-5s`, `10x` as a schedule interval, an Autoscale cooldown, a stop timeout, `max_runtime`), C 4 (job timeout), S 4 (sizes `8GB2`,
`-1Mi`), P 5 (cpu negative, not a number, not finite, `max_cpu`), K 4 (schedules, `0 0 30 2 *` among them), Z 1, R 1 (`retries` -1). Each case has a twin:
the same document with the defect repaired (or the unknown field left out). The expected path of case `n` is `resources[p].<f>` of the table in `corpus.py`.

## Per case (every case, in order, nothing skipped)

1. A settled dump before (two dumps 3 s apart that are equal, at most 60 s), then the three refusals in turn, each followed by a dump: (a) raw `POST
   /v3/deploy` of the text, (b) `nca --json deploy -f /dev/stdin` on a controller, (c) the SDK transport. The three go to three different controllers
   (rotating with the case number), the dumps are read through `m1`.
2. Each refusal: raw `400` `invalid`; CLI exit 1, empty stdout, error code `invalid`; SDK `ValidationError` with status 400 and code `invalid`. The
   answer names the path: it is `resources[p].<f>` or a path below it (a longer path that starts with it plus `.` or `[`). A path that is missing or is
   an ancestor of that path is not a pass for the sentence "names the offending path". The CLI's message equals the raw message and its path equals the
   raw path (the suffix ` (request ID)` of the CLI is removed).
3. After each refusal, compared with the dump taken before it: no key of the API state differs (apps and jobs with declaration, version, status, pods,
   sources, runs, webhooks, secrets, volumes, `status/revision`), no table of the stored state of the three controllers (as in `lib.py`) and no key of
   `state_meta` of any of them (compared by key, see "Changes of the check", item 4); the cluster
   revision, `apps.list()`, `jobs.list()` (the crons), `webhooks.list()` are equal; no event other than the two background types has an id above the
   cursor taken before the case; no Docker `start` event on any of the 4 machines between the dump before and the last dump after.
4. Then the valid twin is posted once (raw, through a controller): `200`, the revision is the one before plus 1, each of the three resources exists with
   the declared content, and the same twin is not posted twice. The harness then removes the three resources.
5. A case in which the twin is refused is not counted as a valid case ("refused for another reason").

Pass of the record: every case meets 1 to 4 on all three transports, except what the product does differently, which is reported as it is.

## Negative control

A debug build of `f9505e7c` with `ignore-unknown-fields.patch` (every `deny_unknown_fields` of `daemon/src/v2/wire.rs` removed: the declaration types
ignore unknown fields). Cases run: the 11 of class U, the first case of T, of D and of K (14 cases, `check.py --control`). Expected: the first case (an
unknown field at the top of an app) is accepted (raw `200`) and the check fails there; the cases of other classes are still refused. The control must fail
in the way the record names: the first case accepted.

## Changes of the check for the second attempt (written before the run, on `nca-f9505e7c`)

The first attempt ran on `nca-dc345086`. The product changed in #472 (`daemon/src/v2/wire.rs` `parse`, `daemon/src/state/batch.rs` `in_body`,
`daemon/src/api/v2/batch.rs` `deploy`, `daemon/src/cli/mod.rs` `read_spec` and `deploy`): a number out of range in a body that is well-formed JSON
is refused `invalid` at the path of its field, `resources[n].reserved_cpu: number out of range`, through the API and through `nca deploy -f`; text
that is not JSON keeps `invalid JSON: ...` without a path. These are the only changes of the check, each with its reason.

1. No change to an expectation. Case 49 (`reserved_cpu` written as `1e999`, the only way JSON can hold a number that is not finite) was already
   expected to name its path on the two ways that the record names (the raw API and `nca deploy -f`): path `resources[p].reserved_cpu`, the CLI's
   message and path equal to the raw ones. The first attempt saw it fail on both; on `f9505e7c` it is expected to meet the rule on both.
2. The SDK transport is this check's own third way, not one of the record's two. Expectation for case 49, from reading
   `sdk/python/src/nabedra_container_apps/_transport.py` at `f9505e7c` (`_encode_body`, lines 1178 to 1183): the check builds the body with
   `float("inf")` at that field (a Python dict cannot hold `1e999` as text) and `json.dumps(..., allow_nan=False)` raises `ValueError`, which the
   transport turns into `ValidationError("the request body is not valid JSON")` before any request is made: no status (`None`), no path, nothing sent.
   So the SDK invocation of case 49 is expected NOT to meet the rule of item 2 above (status 400 and a named path), for a reason that lies in the
   SDK's own local encoding and not in the daemon. It is reported apart: the 56 other SDK invocations are counted as before, and case 49's says
   "SDK refused locally, nothing sent". The state comparison after it is still made (nothing may change).
3. The wait for the pods of the case before (`quiet`) is part of `check.py` from the start. It was added to the first attempt after three cases failed
   for that reason. No other change to the per-case sequence.
4. `state_meta` by key. What the table holds, from `daemon/src/state/` at `f9505e7c` (`state_meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL)`,
   `state/schema.rs` line 143, written by `db::meta_set` and a few `INSERT`s): activation flags set once (`webhook_protocol`, `cell_drain`,
   `cell_transition_activation`, `job_volume_receipts`, `lifecycle_events`, `machine_idle_episodes`, `machine_suspicion`, `pod_restart_receipts`,
   `route_receipts`, `volume_receipts`, `worker_receipts`, `state_format`), counters that a declaration or a lifecycle command moves
   (`cluster_revision` and `resource_version` in `state/deploy.rs` and `state/db.rs`, `pod_generation/<app>/<pod>`, `pod_retired/<app>/<pod>`,
   workload delete keys, `machine_seq`, `authorization_epoch`, `stop_gate_at`, `scoped_role_*`, `upgrade_ms`), and keys that the daemon moves with
   no request: `event_seq` (every appended event, `db::append_event`, background ones included), `shortage_seq` (a shortage opened by the leader's
   capacity task, `state/shortage.rs`), `event_floor` (the retention trim of events older than 7 days, `state/webhook.rs`; not expected in a run of
   minutes) and `webhook_term` (the dispatch fence, moved when the leader's term changes; not expected without a leader change).
   Dump of the table by key on an idle cluster (4 machines, no write, fresh, 600 s, `idle_meta.py`, `assets/EDGE-010/rerun/idle-meta/`): 18 keys on
   `m1` (`authorization_epoch`, `cell_drain`, `cell_transition_activation`, `event_floor`, `event_seq`, `job_volume_receipts`, `lifecycle_events`,
   `machine_idle_episodes`, `machine_seq`, `machine_suspicion`, `pod_restart_receipts`, `resource_version`, `route_receipts`, `state_format`,
   `volume_receipts`, `webhook_protocol`, `webhook_term`, `worker_receipts`); the only key that changed in 600 s is `event_seq` (8 to 9 on all three
   controllers at +298 s), which is the background-event counter. `cluster_revision` and `shortage_seq` are absent on an idle cluster.
   The check now dumps `state_meta` by key (every key of the three controllers, no key left out, absent shown as `None`) in every dump, and each
   refusal is compared with the dump before it. Rule: any key that differs is named in the record of the invocation (`state_meta_changed`, with
   machine, key, before and after) and is a failure of that invocation, with one exception: `event_seq` and `shortage_seq` may differ when at least
   one event (of any type, read through `GET /v3/events`) has an id above the newest event seen before the settled dump (for the first refusal) or
   at the dump before (for the next two); a change of them with no event at all is a failure. (Foreground events above the cursor fail the
   invocation on their own, as before.) The two settled dumps before a case now also have to be equal in `state_meta`. The first attempt compared the
   table by hash without those two keys, and saw one difference in one invocation with the key unknown.

## Known before the run

Case 49 on the first attempt's binary: `invalid JSON: number out of range` with no path from the daemon, a file refusal without a path from the CLI.
The expectation for it on `f9505e7c` is in item 1 above. Nothing else is known from probing the second attempt's cluster before the run: the idle
diagnosis of item 4 is the only thing that ran, and it wrote nothing to the cluster.
