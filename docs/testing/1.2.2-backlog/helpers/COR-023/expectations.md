# COR-023 expectations (written before the counted run)

Binary `nca-2b0f1eaa` (sha256 `98e439d5...`), clone `t5` of `backlog/1.2.2`, `daemon/` and `sdk/` equal to commit `2b0f1eaa`.

## Reading of the record on 1.2.2 (written down before the run)

The reading tables of `README.md` map these names of the record. The third column says where no table covers the case.

| The record says | Read here as | Covered by a table |
|---|---|---|
| `PUT /v2/apps/{app_id}` ("the app deploy route") | `POST /v3/deploy` with `{"resources":[{"kind":"app","spec":DOC}]}` (the only deploy route in `docs/api/v3.md`) | yes: `/v2` to `/v3`, "declaration writes go through the batch" |
| `nca app deploy -f FILE` | `nca deploy -f FILE`, FILE = `{"resources":[{"kind":..., "spec":DOC}]}` (`daemon/src/cli/mod.rs` `deploy`: the object must have `resources` and nothing else) | yes: `apps.deploy` to `cluster.deploy`; the command name is in `v3.md` "Command line" |
| `apps.deploy`, `crons.deploy`, `webhooks.deploy` | `cluster.deploy(App.from_dict(DOC))`, `cluster.deploy(Job.from_dict(DOC))`, `cluster.deploy(Webhook.from_dict(DOC))` | yes |
| `App.to_dict()`, `App.from_dict` | unchanged names (`specs.py`) | yes |
| `nca app get ID --json` | `nca --json app get ID` (`--json` is a global option) | no table; `v3.md` "Command line" |
| cron, `crons` collection | `Job` with `schedule`; read by `GET /v3/jobs/{id}` and `nca --json job get ID` | yes |
| handlers | `Job(on=[...])`, a job of its own with its own id (an app has no `handlers` field) | yes |
| `Connection`, `connections` collection | gone; a connection is `connects_to` of an app or a job (checked inside the app and job documents). There is no read route of a connection to compare | yes (PYCOR-027, PYCOR-037) |
| `pod_spec` and its nested fields | the flat fields of `App` and `Job` | yes |
| "the cluster revision" | `revision` of `GET /v3/cluster/status`, and `revision` of a deploy answer | no table; `Deployment.revision` of `_deployment.py` |
| "action `unchanged`" | `action` of the deploy answer | `Deployment.action` of `_deployment.py` |
| "Simulated cluster of 3 nodes, 10 seeds, and T8 on the live cluster" | the 3 controllers of the live cluster (m1, m2, m4; worker m3), seeds 1 to 10, no separate simulated cluster | the run's rule for in-process records |
| `usage.query`, prices, costs | not in this record | n/a |

Not covered by any table, and decided here before the run:

1. A read of a resource carries read metadata: `version` on every resource, and `paused` and `incarnation` on a job (`v3.md`: "Resource reads include `version`. Job reads additionally include `paused` and `incarnation`. Exclude read metadata from writes."). The record says the read body is "accepted unchanged" by deploy and `from_dict`. Both readings are measured and shown in two columns:
   - **declaration part**: the read document without `version`, `paused` and `incarnation`. This is the document of "one declaration JSON format", and the one the pass criteria are judged on first.
   - **literal**: the read document as the route and `nca ... get --json` print it, with the metadata. It is compared, deployed and read by `from_dict` as printed. The result is reported as observed; the orchestrator decides which reading counts.
2. The three documents of the criteria are A = read-route body (`GET /v3/apps/{id}`), B = the output of `nca --json app get ID`, C = `App.from_dict(A).to_dict()`.
3. "Equal as JSON values": same type at every level; dict key order ignored; list order kept; numbers equal when numerically equal (`1` and `1.0` are equal); a bool never equals a number; strings exactly.
4. "Each of the three documents through `apps.deploy` and `nca app deploy -f`": 3 documents x (`cluster.deploy(Class.from_dict(DOC))`, `nca deploy -f`) = 6 deploys per resource, plus the direct route `POST /v3/deploy` with DOC as the spec (3 more), all judged. Three more with the literal documents (A raw, B through the command, A through `from_dict`) are observed and reported separately.
5. Every deploy of the matrix: HTTP 200, `action == "unchanged"`, `changes == []`, `revision` of the answer equal to the revision before the matrix; after the matrix the `revision` of `GET /v3/cluster/status` read through each of the three controllers equals it, the resource's `version` is unchanged, and the history of an app has the same length.
6. "Field by field with the deployed file": the deployed file is the declaration object's `to_dict()` that `nca deploy -f` sent first. Every leaf of it (dict keys and list indexes, recursively) is looked up in A. Pass when every leaf exists in A with an equal value (rule 3). Fields of A that the file did not have are listed (expected: `version`; for a job `paused`, `incarnation`).
7. "Every field and every nested optional field at a non-default value" is audited by the script against the default object (`App(id, image=...)`, `Job(id, image=...)`, `Webhook(...)`, `Route(domain)`, `Volume(name)`, `Autoscale(max=...)`, `Metric`), and printed. Fields that cannot differ: `id`, `image` (required), the webhook's `url`, `events`, `secret` (required), `retain` of an ephemeral volume (the SDK refuses it, `specs.py` `Volume.__init__`). The `Job` fields that exclude each other (`schedule` and `on`, `retries` and `on`, `infrastructure` and `connects_to`/`requires`) are covered by the union of the scheduled job and the event job.
8. "Secrets appear only as references by name": each secret position (`env`, `files`, `image.credentials.password`, the webhook's `secret`) of A, B and C is exactly `{"secret": NAME}`; the values given to `secrets.set` are random canary strings kept in memory only, and none of them occurs in any request answer, CLI output or log line that the script keeps (count 0).
9. Each seed draws with `random.Random(seed)`: the values of the declarations, which controller does each write and read, the order of the 12 re-deploys per resource. The plan is written to the raw data before it runs.
10. Seeds run one after another on the same cluster (a cluster revision cannot stay unchanged while another seed commits). Each seed removes its resources at its end.
11. Lists that the SDK treats as sets (`App._canonical` sorts `routes`, `Autoscale._canonical` sorts `rules`, the daemon sorts `connects_to` on write): `routes`, `scale.rules` and `connects_to`. The deployed files list them in an order that is not the sorted one, on purpose. In the field-by-field comparison these three lists are matched by element (each deployed element must be in the read list, same length), and whether their order was kept is reported as an observation of its own. Every other list (`command`, `on`, `events`) is compared by index. This was fixed after a two-seed trial of the script (a trial of the harness on a throwaway state of the same cluster, whose results are not used); the trial showed that the read returns these three lists sorted.
12. The two-seed trial also showed that the literal document (with `version`, and `paused` and `incarnation` on a job) is refused by the deploy route and by `from_dict` with `invalid` at that field. That is what the literal columns record; the judged columns use the declaration part (rule 1).

## What each sentence needs to be "observed true"

- Round trip equality (declaration part): for each of the 5 resources of a seed (app `a` with every field, app `b` with an integer `scale` and `port` null, scheduled job `c`, event job `h`, webhook `w`) A (read through each of the 3 controllers, 3 answers), B (through the command on each of the 3 controllers, 3 answers) and C are all equal: 10 seeds x 5 resources, none different.
- Re-deploy: 9 judged deploys per resource per seed, 9 x 5 x 10 = 450 deploys, each `unchanged` with the revision of the answer equal to the one before; none `updated` or `created`.
- Field by field: 0 leaves missing or different.
- Secrets: 0 canary occurrences, every secret position a reference.
- Negative control, written before it ran (the product run had finished with 136 checks, 0 failed): the same command on a fresh cluster whose binary is a debug build of `2b0f1eaa` plus `route-drops-https.patch`. The read of an app then has no `https` in its routes. Expected, for app `a` in each seed: A == B still holds (both are reads); A == C fails (C is read through `from_dict`, which fills `https` with `true`); the field-by-field comparison fails at the two `https` leaves of the routes; the first judged re-deploy of the 9 (any of the three documents, because none of them has `https: false` or `"internal"`) is `updated` with the revision up by one, the later ones are `unchanged` (the stored value is then the default); "revision same", "version same" and "history same" fail for app `a`; the batch of the five C documents is `updated`. The other four resources are unchanged and pass as in the product run. So the run exits 1.
- Negative control (short): `route-drops-https.patch` (the read of an app leaves out `https` of each route) makes the run fail at the equality of A and C and at the re-deploy of A (`updated`, revision up), the other parts as in the product run.
