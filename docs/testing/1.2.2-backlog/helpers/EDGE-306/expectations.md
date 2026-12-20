# EDGE-306 expectations (fixed before the counted run)

The record names a "table of 14 declarations" and lists 12 (8 rejected, 4 accepted). The 12 are rows 1 to 9 (with row 9 being the record's
"exact type plus covering pattern") and rows 10 to 12. Rows 13 and 14 are added here to make the 1.2.2 reading of two of the record's
sentences visible (see "Reading"). They are named as additions in the note.

## Reading (README table: `Handler(event, ...)` in an app is `Job(on=[...])`; the table covers nothing else of this record)

- A handler is an event job (`Job(on=[...])`) with its own id. "Two handlers of one app" is two entries of one job's `on` list.
- A handler's "PodSpec" is the job's flat pod fields (`image`, `command`, ...). "PodSpec without image" is a job without `image`.
- "App with neither pod_spec nor handlers": an `app` declaration that carries nothing to run, here `{"id": ...}` alone.
- "Handler-only app (no pod_spec) with scale, routes or volumes": an event job with `scale`, `routes` or `volumes`. A job has no such fields
  (`docs/api/v3.md`: `scale`, `routes`, `volumes` "apply to apps"; `plans/1.2.0/jobs.md`: a job "has no listener, probes, metrics port,
  scale, routes or volume mounts").
- "Handlers on an app that also has a pod_spec": an app plus an event job deployed together (row 10). The literal shape, a `handlers` member
  inside an app document, no longer exists: the daemon answers `unsupported field` (`daemon/src/v3.rs` `internal`). Row 14 shows that.
- Not covered by the table, and read from the 1.2 text: `plans/1.2.0/jobs.md` says "Reject ... overlapping patterns within one job". The
  record says an exact type together with a pattern that covers it is accepted. On 1.2 both are entries of one job's `on` list, so the
  1.2 text says rejected (`daemon/src/v3.rs` `validate_patterns`: "overlaps another event pattern"). The expectation of row 9 is
  "rejected", and the record's own word ("accepted") is reported as observed false if that is what happens. Row 13 is the form that stays
  accepted on 1.2: two ordinary event jobs, one with `volume.create` and one with `volume.*` (a rule between jobs exists only for
  infrastructure responders).
- The record says `ValidationError`: on the wire `400` with `error.code` `invalid`; in the SDK `ValidationError`. The SDK can refuse a
  declaration itself, before any request. That is counted as a validation error with nothing sent, and written as such.
- The sentence on a handler that cannot fit in the room every controller has left belongs to the reservation record and is not tested
  here. No sentence of this record is about usage, prices or costs.

## The table

Ids: target `r<N>`, valid second app `s<N>`. Every declaration the run sends carries `labels {"gen": "1"}`; the baseline carries `{"gen": "0"}`
and a baseline job is `on=["volume.resize"]`, so each accepted deploy changes something and a no-op cannot hide a missing commit.

| # | Declaration | Expected |
|---|---|---|
| 1 | job, `on=["volume.create","volume.create"]` | rejected, path `on[1]` |
| 2 | job, `on=["volume.*","volume.*"]` | rejected, path `on[1]` |
| 3 | job, `on=["volume.create"]`, timeout 0 (SDK: `"0s"`) | rejected, path `timeout` |
| 4 | job without `image` | rejected, path `image` |
| 5 | app `{"id": ...}` | rejected, path `image` |
| 6 | job with `scale=2` | rejected, path `scale` |
| 7 | job with `routes` (`https` false) | rejected, path `routes` |
| 8 | job with `volumes` | rejected, path `volumes` |
| 9 | job, `on=["volume.create","volume.*"]` | rejected (1.2 reading), path `on[1]`; the record says accepted |
| 10 | app `r10` and job `r10-h` (`on=["volume.create"]`) | accepted |
| 11 | job, `on=["volume.create","volume.attach","volume.detach"]` | accepted |
| 12 | job, `on=["volume.create"]`, timeout 600000 ms (SDK `"10m"`) | accepted |
| 13 | jobs `r13` (`volume.create`) and `r13-p` (`volume.*`) | accepted (added) |
| 14 | app with a `handlers` member | rejected, path `handlers` (added) |

Each row is run 4 times, each after a fresh baseline deploy of its own ids: layer raw (`POST /v3/deploy` through controller `m2`) or SDK
(`Cluster.deploy` through `m1`; the declaration is built from the same wire document with `Job.from_dict` or `App.from_dict`, rows 3 and 12 with
the constructor and string durations), mode alone (only the row's declarations) or batch (the row's declarations first, then the valid second
app `s<N>` with `gen` 1, in one `deploy`).

## Pass rules per invocation (fixed before the run)

Rejected: the answer is `400`/`invalid` (raw) or `ValidationError` (SDK), and between a settled dump before and a dump after (two dumps taken
3 s apart that are equal) nothing differs: no key of the API state (apps and jobs with declaration, version, incarnation and paused, status,
pods, sources of each app, all runs, webhooks, secrets, volumes, `status/revision`) and no table of the stored state of the 3 controllers
(`state.db` tables compared by hash and row count, with the tables and counters excluded in `lib.py` for the reasons written there). The
version of each of the row's ids and of the second app, and the apps list, are also written out. Where the answer names a path, it is the path
of the table.

Accepted: raw `200` or the SDK returns a `Deployment`; the cluster revision after is the one before plus 1 (one revision for the whole batch);
each declared id exists with the declared content (`on`, `timeout`, `labels.gen` 1) and its version equals the revision after; nothing but
the declared ids and `status/revision` changed in the API state.

Control: the same check on a daemon built from `2d68f36e` with `accept-duplicates.patch` (`validate_patterns` never reports an overlap). The
check must fail at rows 1, 2 and 9 of the raw layer (accepted, where `400` is expected). The SDK layer refuses those three before sending,
so it is expected to stay green on the control, which shows that the daemon rule and the SDK rule are separate guards.
