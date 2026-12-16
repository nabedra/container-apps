# PYCOR-017 expectations (written and committed before the first run)

Record: "Returned objects carry the answer's values". Product: Python SDK of this branch against API v3.
`table.py` is the attribute-to-wire-field table, written from `docs/api/v2.md` section 9 and 10, `docs/api/v3.md` and the
plans of 1.2.0 (the last column of every row names the passage). It is not read from `status.py`. `walk.py` applies it.

## What counts as an expectation

For every public result class and every public attribute of it (found by introspection, below) the table gives the wire
field and the rule that turns the wire value into the attribute's value. An attribute carries the value when all of these
hold, tested strictly (the exact type, never `==` alone):

- id, text and state strings: the same `str`, so a state string is returned as the wire sent it, listed or not.
- counts, byte counts, millisecond counters: `type(x) is int` and equal, including 2**53 + 1 and 2**62.
- core counts: `type(x) is float` and equal to `float(wire)`, also when the wire carries an integer.
- flags: `type(x) is bool`, the wire's value.
- timestamps: a `datetime` with a UTC offset of zero equal to the epoch plus the wire's integer milliseconds (0 gives
  1970-01-01T00:00:00Z, 1700000000123 gives 2023-11-14T22:13:20.123Z). Null reads `None`. An absent key reads `None`.
- dates: `datetime.date`. Money: `Decimal` with the digits of the wire string. Durations (`AppStatus.max_runtime`): the
  largest exact unit string of the wire's integer milliseconds (`7200000` is `"2h"`, `300000` is `"5m"`, `90061001` is
  `"90061001ms"`), the rule of V2 section 1.
- lists and maps: the same elements in the same order, compared as JSON (so `1`, `1.0` and `True` differ). A list that is
  optional (`Token.workloads`, `Certificate.routes`, `JobRun.attempts`) reads empty when the wire has none or null.
- a nested result object is the class named in the table and is compared the same way.
- no attribute takes a value from another field, a default or an earlier answer: every wire field of the scripted
  answers carries its own sentinel, and the one client object serves all passes.

## Scripted part (the record's second sentence)

`helpers/shared/endpoint.py` (test CA, request log). One answer per call; the class of every call is in `scripted.py`.
Each result class is reached by at least one public call (the calls are listed in `scripted.py`; `Quantity` is reached
inside `ClusterResources`). 10 passes, each with its own sentinels, every field of every class set in every pass:

| Pass | Wire |
|---|---|
| A | distinct sentinels for every field; state strings that no list names (`unlisted.<path>`); timestamps `1700000000123 + 86400123 n`; byte counts and millisecond counters `2**53 + 1 + 2n`; nullable fields set |
| A2 | as A with state strings from the documented lists, and an event whose `cursor` equals its `id` |
| T0 | as A, every timestamp 0 |
| T1 | as A, every timestamp 1700000000123 |
| N | as A, every nullable field and optional list `null` |
| X | as A, every nullable field and optional list absent |
| B1 | as A, every byte count and millisecond counter 2**53 + 1 |
| B2 | as A, every byte count and millisecond counter 2**62 |
| H | as A, every flag inverted, durations 300000 |
| F | as A, every core count an integer, durations 7200000 |

If the SDK refuses a sentinel (it raises instead of returning the object), that is reported as `FAIL ... SDK refused`
with the exception and the field named; the value is not changed and the pass is not repeated with another value. A2 is
not a second chance for A: both always run and both count. Two refusals are expected, not failures: in N and X the
issuance answers of `tokens.create` and `machines.invite` carry no `value`; V2 section 9 says a token's value is non-null
in the issuance answer, so a `TransportError` is the expected outcome there, and no object is judged.

Introspection: the result classes are the dataclasses of `nabedra_container_apps.__all__` defined in `status`, `events`
and `_deployment`, plus the dataclasses in the `__all__` of those three modules. Their public attributes are the
dataclass fields not starting with `_` plus any public non-callable member. Expected to hold: the set of classes equals
the keys of the table's `CLASSES`, and for each class the set of attributes equals the table's attribute names. A class
or attribute without a row fails the check; a row without a class or attribute fails it too.

## Mappings the reading tables lack (named, not counted as passes)

- `CronRun` is `JobRun` (table). The record's `RegistryInfo` has no class on 1.2.2 (registries are gone): left out.
- `Pod.kind` is gone (the record's own note); `Pod.status` and `Machine.status` are `state` (V3 line 83).
- `Machine.status` of the record is `Machine.state`; `Pod.status` is `Pod.state`.
- `Delivery` has no `pod_id` any more (handler deliveries are removed, V3 line 97).
- For `AppStatus`, `VolumeStatus`, `DeploymentStatus`, `SecretInfo` the attribute is `.id` (PC line 127) and the wire
  field stays `app_id`, `volume_id`, `deployment_id`, `name` (V2 section 9, 10.2); the live part shows the real fields.
- The documents name no wire field for `JobRun` (`trigger`, `job_incarnation`, `image`, `event_id`, `scheduled_at`,
  `attempts`, `reason`), `VolumeStatus` (`type`, `app_incarnation`), `Source`, `Log.attempt` and `Event.job_id`/`run_id`:
  the attribute name is taken as the wire name (rows marked NAME in `table.py`). Where a live route shows the daemon
  using another name, that is reported as a finding about the documents, not changed in the table.
- `Event.cursor`: V2 12.1 says `id` equals `cursor`. The scripted answer separates them in pass A (so each attribute can
  be seen to read its own field) and sets them equal in A2.
- `Log.stream`: only `stdout` and `stderr` are used; the documents give no rule for another value.

## Live part (the record's first sentence)

Cluster: `~/nca123/bin/live prepare` and `enroll`, prefix `nca-bl-pycor017`, subnet 172.31.240, binary
`~/nca123/rel/nca-99c364ed`: 3 controllers (m1, m2, m4) and 1 worker (m3). The record says "the 3 machines": the
fixture has 4, and all 4 are compared (every attribute of the 3 is therefore compared too).

Setup: app `web` (6 pods, busybox from the fixture registry, `httpd`), then the extra objects below. Then no deploy for
at least 60 s, with `cluster.status().revision` unchanged and the 6 pods of `web` all `ready`, before the first run.

Routes read in each of 3 runs (the first block is the record's sentence; the second block goes beyond it and is
reported separately):

1. `GET /v3/cluster/status`, `GET /v3/cluster/resources`, `GET /v3/machines` (4 machines), `GET /v3/machines/{id}` for each
   of the 4, `GET /v3/apps/web/pods` (6 pods), `GET /v3/machines/{id}/pods` for each of the 4.
2. `GET /v3/apps/web/status`, `GET /v3/deployments/{id}`, `GET /v3/apps/web/history`, `GET /v3/secrets`,
   `GET /v3/tokens`, `GET /v3/machine-scale`, `GET /v3/runs/{id}` of one finished manual job run,
   `GET /v3/cluster/metrics`.

A triple is: `curl` of the route, the SDK call, `curl` of the route again (same endpoint `m1`, the TLS CA of the cluster,
the admin key in a header file that is never printed). The raw answers are parsed JSON.

Treatment of values that move by themselves (said before the run):

- R1. Take the first triple in which the two raw answers are equal as parsed JSON, trying at most 30 times per route and
  run, 0.2 s apart. Only that triple is compared. Every attribute of every object of the SDK answer is compared with the
  raw answer by the table; nothing is left out of the comparison. A route and run for which no equal triple occurs in
  30 tries is reported as not observed (with the field names that differed), and is not counted as 0 differences.
- R2. V2 section 9 says `Machine.last_seen` is "the time of the answer for the controller itself": the controller that
  answers (m1) writes its own `last_seen` as the time of every answer, so two raw answers of `/v3/machines` and
  `/v3/machines/{m1 id}` can never be equal. For these routes only, the equality of the two raw answers ignores the
  `last_seen` of m1's own record (named in the log), and the SDK's `last_seen` of that record must satisfy
  `raw_before <= sdk <= raw_after` (integer milliseconds). All other attributes of that record, and all of the other
  records, are compared for equality as in R1.
- Wire fields of a raw answer that no row of the table names are listed (the table does not drop them silently); they
  are a finding, not a difference.

Expected: in every observed triple, 0 differences; in 3 runs, 0 differences. `cluster.machines.list()` returns 4
machines, `apps.pods("web")` returns 6 pods, and the pods of `machines.pods` over the 4 machines add up to the same 6.

## Negative control

A copy of `sdk/python/src` (copied with `cp -rL`, patched in the copy only) in which
`ClusterResources._from_wire` reads `allocatable` from the wire object `capacity`. Expected: the scripted part fails
for `ClusterResources.allocatable` (every attribute of the nested `Quantity` that differs between the two sentinels) and
in the live part `cluster.resources()` and every `Machine.resources` differ from the raw answer wherever the machine's
`allocatable` differs from its `capacity`. The real SDK passes the same checks. The same `scripted.py` and `live.py`
run on both, selected by `NCA_SDK_SRC`.

## Not covered, said now

`VolumeStatus` and `Certificate`, `Delivery`, `UsageRow`, `CostRow`, `Source`, `Log`, `Event` and `CheckResult` are
judged in the scripted part only. The record's live sentence has no data for them and the extra routes above are not
meant to be complete.

## Correction after the first scripted run

The first run of `scripted.py` (assets `scripted-first-run.log`) had 4 failures, all `UsageRow.group` and `CostRow.group` in
the passes N and X: the table listed `group` among the nullable kinds, but V2 section 9 shows `group` as an object in
every row (only `day` is `null`). That was an error of the table, not a refusal of a sentinel that the documents allow.
`group` is now a map that is never null (`otmap` left the nullable kinds); nothing else changed, and the scripted part
was run once more with the corrected table. The 4 failures were not caused by an SDK defect and no other expectation was
touched.

## Correction after the first live run

The first live run (assets `live-first-run/`, `live-first-run.log`, and for the control `control/live-first-run*`) observed
48 of 60 route runs with 0 differences in 1,173 attributes, and did not observe 12: `GET /v3/machines` and the three
`GET /v3/machines/{id}` of the machines other than m1, in all 3 runs, because the raw `last_seen` of those machines
moved between the two raw answers in all 30 tries (the control failed on `cluster.resources()` and `Machine.resources`
as expected). The reading in R2 was too narrow. V2 section 9 says `Machine.last_seen` is "the time of the answer for the
controller itself **and for a machine its failure detection holds alive**": for every active machine it is the time of the
answer, not only for the answering controller, so two raw answers of a machine route can never be equal on that field.
This was a fault of the harness's declared treatment (it did not apply a sentence of the document it cites), not an SDK
result. R2 is therefore applied to every machine record whose raw `state` is `active` in both raw answers:

- the equality of the two raw answers ignores `last_seen` of those records (and nothing else);
- the SDK's `last_seen` of each such record must satisfy `raw before <= sdk <= raw after` in integer milliseconds, and
  is then compared to the table as that value; a value outside the bounds is a difference;
- every other attribute of every record is compared for equality with the raw answer, as in R1.

Nothing else changed: the same 3 runs, the same routes, at most 30 tries. The live part was run once more on the same
cluster, on the SDK and on the control copy (`rerun_live.sh`; `--reuse` keeps the setup and the 60 s of quiet, which had
long passed). The scripted part is not affected and was not rerun.
