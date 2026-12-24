# PYCOR-006 expectations (written before the first run)

Record: local validation agrees with the server. Binary `~/nca123/rel/nca-77423c0a` (sha256 starts `6f7b6d29`), by path. Branch `bl/PYCOR-006`
from `backlog/1.2.2` at `77423c0a`. Clone `t8`, cluster prefix `nca-bl-pycor006`, subnet `172.31.241`. The SDK under test is `sdk/python/src` of the
clone (or `--sdk DIR`, the copy of a control). Python 3.14 (`/usr/bin/python3`).

## What the record needs, read against the record itself (`show.py PYCOR-006`)

The earlier reading named 3 live controllers or 3 machines, a corpus of 60 (20 valid, 40 with one defect each), a 5-defect case in 20 repeats, an audit hook
and a DNS-label-check-off mutant. The record says all of it except the last: its control is "removing the DNS-label check on `App.id` locally" (a copy of
the SDK, no Rust build), plus "a build that reports the defects in set order or the last defect first fails the repeated-run check". Both are done on
copies of the SDK; the product tree is never patched.

## Reading of names (README table "How a 1.1 record is read on 1.2.2"), and what no table covers

| The record says | Read as | Source |
|---|---|---|
| `pod_spec.image`, `pod_spec.port` | `image`, `port` (flat fields of `App`) | table row 2 |
| the deploy method of the spec (`apps.deploy`, `crons.deploy`, `webhooks.deploy`) | `Cluster.deploy(spec)` | table row 8 |
| `Cron(...)`, `Handler(...)` | `Job(schedule=...)`, `Job(on=[...])` | table rows 4 and 6 |
| `Connection` | `connects_to` of the source app | table row 7 |
| "the daemon answers `invalid`" | `400` with `error.code` `invalid` from `POST /v3/deploy` | v3.md "Validation errors" |
| v2.md section 5 (first failure only) | kept by v3.md ("Keep the previous transport rules") | v3.md |
| daemon `path` | prefixed with the item: `resources[0].<path>` through `POST /v3/deploy`; the local `path` equals the daemon `path` with that prefix removed | v3.md "Validation errors" |
| "a test helper that bypasses the SDK" | `helper.raw_deploy` (standard library `http.client` + the cluster CA), the document as raw JSON in `{"resources":[{"kind":..,"spec":DOC}]}` | this note |
| "an in-process test cluster of 3 controllers, or three Docker machines" | the live fixture: controllers m1, m2, m4 (3 voters) and worker m3; INPROCESS.md decides this | INPROCESS.md |

Not covered by any table: (1) the 1.1 `PriceSheet`/`Price` rules of PYCOR-027 and the registry host and 64 KiB password bounds of PYCOR-025 (the latter removed in
1.2.2, the former about prices): no case of the corpus is about them. The sentence about prices is left out because release 1.2.3 replaces prices; nothing else of
this record is about `usage.query`, `usage.costs`, prices or price sheets. (2) The 1.1 rule "`pod_spec` required unless the app has handlers" has no 1.2 form
(PYCOR-025 reading): no case. (3) `Secret` of the PYCOR-025 record is a reference by name; in 1.2.2 it stands in `env`, `files` and `Webhook.secret`, so its cases are
`env` and `Webhook.secret` cases. (4) The wire form: sizes are integer bytes and durations integer milliseconds in the JSON the daemon reads and `from_dict`
accepts; the corpus is written in that form.

## Corpus (60 documents, `corpus.py`)

- 20 valid documents `V01` to `V20`, one resource each (app 16, job 3, webhook 1; the check asserts the counts), each with a disposable id `p6-vNN`
  (`q` and a 63-character id among them). Every route has `https` `false` or `"internal"` (no certificate request). Apps run at `scale` 0 or as an
  `Autoscale` with `min` 0, so no pod is needed; the one that names a secret refers to the secret `p6-sec`, created before the run (cluster state is the server's).
- 40 invalid documents `I01` to `I40`, each = a copy of one valid document with a new id and exactly one edit (one defect, one rule branch, 40 different kinds across
  App, Route, Volume, Secret, Autoscale/Metric, PrivateImage/Login, Job, Webhook, `connects_to`). Each carries `defect`, the field path the defect is at.
- "exactly one defect" is checked in two ways: (1) the same document without the edit (the twin, new id) is accepted by the SDK; (2) the SDK's own path names the
  edited field.

## What is compared and how

For each of the 60: local verdict (SDK) and daemon answer (raw JSON, same document). Local verdict: in the process of the check, under `sys.addaudithook` (`hook.py`), in two
windows: `Cls.from_dict(doc)` and `cluster.deploy(spec)` on a `Cluster` pointed at the scripted HTTPS endpoint (`shared/endpoint.py`, which logs every request, handshake
included). `ValidationError` in either window = rejected locally; no error in both = accepted locally.

Expected, fixed now:

- E1 (40 invalid) each is rejected locally, `ValidationError`, 40 of 40; each is answered `400 invalid` by the daemon, 40 of 40 (on each of the 3 controllers: 120 of 120).
- E2 (20 valid) each is accepted locally, 20 of 20 (and the deploy call reaches the scripted endpoint with 1 `POST /v3/deploy`); each is not answered `invalid` by the daemon,
  20 of 20 (answer 200 or any other code that is not `invalid`; sent with disposable ids, all removed afterwards: after the cleanup `apps`, `jobs` and `webhooks` hold no `p6` id).
- E3 (path) each of the 40: the local `path` names the defective field (equals `defect`, or is under it: `defect.` or `defect[` prefix) AND equals the daemon `path` after
  removing `resources[0].`, string equality. Message: local `message` starts with `<path>: `, daemon `message` starts with `resources[0].<path>: `. One difference is one failed case; I do not
  normalise anything else.
- E4 (agreement) number of cases where local verdict differs from the daemon verdict: 0 of 60.
- E5 (audit) in the windows of the 40 invalid cases: 0 `socket.connect` and 0 `socket.getaddrinfo` events, and 0 requests logged by the scripted endpoint. For the 20 valid cases
  the deploy window must show at least 1 `socket.connect` (proof that the hook sees a connection), the from_dict window 0.
- E6 (five defects) `App.from_dict({id: "Bad_ID", image: "UPPER/Repo:1", port: 70000, scale: -1, routes: [{domain: "not a domain", ...}]})` raises `ValidationError`
  with `path == "id"`, message starts with `id: `, and the message contains none of `image`, `port`, `scale`, `routes`, `domain` as a word (regex `\b..\b`); in 20 child
  processes (`PYTHONHASHSEED` 1 to 20, key order of the document and of the route shuffled with `random.Random(seed)`) the `(path, message)` pair is identical in all 20;
  and in the parent all 120 orders of the 5 top-level keys give the same pair. With `id` fixed: `path == "image"` in all 20 children. Beyond the record, recorded, not judged: the
  chain with port fixed (`routes[0].domain`), then `scale`, and the daemon's own first path for the same 5-defect document.
- E7 (control, DNS label) SDK copy with the DNS-label check on `App.id` removed (`_Workload.__init__`), the same check against the same cluster: at least 1 of the 60 cases has local
  verdict accepted and daemon verdict `invalid` (expected: `I01`, `I02`), the check exits non-zero.
- E8 (control, set order) SDK copy whose `from_dict` checks the fields one by one in `set` order: E6 fails (not all 20 `(path, message)` pairs identical, or the path is not `id`).
- E9 (control, last first) SDK copy whose `from_dict` checks the fields one by one in reverse document order: E6 fails (path `scale`, not `id`).

Nothing is repeated. One run on the real SDK, one run of each control (E7 against the cluster; E8 and E9 need the repeated-run check only). A part is rerun once only for a fault of the
harness, and the note says so.
