# PYCOR-006: Local validation agrees with the server

Python SDK 1.2.2 (admin API v3) against daemon 1.2.2. One full run of `helpers/PYCOR-006/check.py` (commit `31896781`, which holds the check and `expectations.md`, written
before the run), and one run of each control. Nothing was repeated.

- SDK under test: `sdk/python/src` of `77423c0a` (the product tree was not touched: `git status` of `sdk daemon aws-handler` after the controls is empty), tree sha256
  `aaf784e811fc4c06c047b43327b4e22705e3259e6f313726efb62fb55e9e310c` (sha256 over the sorted list of `path` and file sha256).
- Daemon: `~/nca123/rel/nca-77423c0a`, sha256 `6f7b6d29ff00892ac7e7287c30cc9c2c3732f240077157e8458936989862dd2b`, `nca 1.2.2`.
- Cluster: the fixture of `~/nca123/bin/live`, prefix `nca-bl-pycor006`, subnet `172.31.241`: 4 Docker machines, controllers `m1` (leader, id `...0001`), `m2`, `m4` (3 voters)
  and worker `m3`. INPROCESS.md decides that an in-process cluster of 3 controllers is replaced by this live cluster: the record's comparison was run on it.
- Python 3.14.4, OpenSSL 3.5.5, Docker 29.1.3, kernel 6.18.58.1-microsoft-standard-WSL2, WSL Ubuntu.
- `uptime` load averages (1, 5, 15 min): start of the run 12.50, 15.50, 12.60; with the cluster up 10.99, 14.54, 12.50; after the main check 10.67, 14.42, 12.47; end of the controls
  10.34, 14.08, 12.40. Nothing here is timed against a bound. The whole check took 5 s (the daemon answered every request in 0.149 s or less).
- Free space of C: read 40.3 to 40.7 GB before the cluster was started, 39.9 GB during the cluster bring-up and 40.2 GB after `live clean` (it moves by about 1 GB with the
  other clusters of the laptop; the brief asks 40 GB, so one reading was 0.1 GB below it).

Rerun: `bash docs/testing/1.2.2-backlog/helpers/PYCOR-006/run.sh` (brings the cluster up, runs the check and the three controls, cleans up). Raw data: `evidence/assets/PYCOR-006/`
(`run.log` and `console.log` of the main check, `corpus.json`, `table.tsv`, `table.json.gz` with every local verdict, daemon answer, audit-hook count and twin, `five-children.json.gz`,
`hook-probe.json`, `control-dns/`, `control-set-order/`, `control-last-first/`, `env.txt`).

## What the record needed, and how its names were read

The record names "an in-process test cluster of 3 controllers, or three Docker machines", a corpus of 60 and a negative control that removes the DNS-label check of `App.id` locally; the
earlier reading of the record that also asked for an audit hook and a "DNS-label-check-off mutant" of the daemon was checked against the record itself: the control is a copy of the SDK, no
Rust build. Reading table of the README, applied before the run (`helpers/PYCOR-006/expectations.md`): `pod_spec.image`, `pod_spec.port` are `image`, `port` (flat fields); the deploy method
is `Cluster.deploy`; `Cron`/`Handler` are `Job(schedule=...)`/`Job(on=[...])`; `Connection` is `connects_to`. v3.md "Validation errors" adds what no table lists: a daemon `path` through
`POST /v3/deploy` is prefixed with the item (`resources[0].`), so "equals the `path` of the daemon's answer" is read as equal after that prefix is removed. No table covers: the 1.1
PriceSheet and registry-bound rules of PYCOR-025 to 027 (no case is about them), "`pod_spec` required unless the app has handlers" (no 1.2 form), and the fact that `Secret` is only a
reference by name in 1.2.2 (its cases are `env` and `Webhook.secret` cases). The wire form of the JSON is sizes in bytes and durations in milliseconds; the corpus is written in it.

Left out because release 1.2.3 replaces prices and usage: the PriceSheet and Price rules (PYCOR-027), and nothing of this record's text is about `usage.query` or `usage.costs`.

## The corpus (`helpers/PYCOR-006/corpus.py`, `assets/corpus.json`)

60 documents. 20 valid, `V01` to `V20`: 16 apps, 3 jobs, 1 webhook, ids `p6-vNN` (a 63-character id and the 1-character id `q` among them), routes with `https` `false` or `"internal"`
only, apps at `scale` 0 or an `Autoscale` with `min` 0; the ones that name a secret use `p6-sec`, created before the run (cluster state is the server's). 40 invalid, `I01` to `I40`: each is
a copy of one valid document with a new id and one edit (40 different rules; the 40 edits are in `corpus.json`). Classes of the 40: App 16, Route 5, Volume 4, Autoscale 4, Job 4, Webhook 3,
Metric 2, Secret 1, Login (private image) 1. The `defect` field of each is the field path expected before the run. One defect each was checked by the twin: the same document without its
edit (new id) was accepted by the SDK in 40 of 40.

## Sentences of the PASS criteria

1. "live cluster (...)": 4 machines, 3 voters, controllers `m1` (leader), `m2`, `m4`. Observed.
2. "Corpus of 60 declarations: 20 valid and 40 each with exactly one defect of a different locally checkable kind across all spec classes": built and asserted: 60 = 20 + 40, 40 distinct rules,
   classes above, twins accepted 40 of 40. Not covered: PriceSheet/Price (left out for 1.2.3), the registry host and 64 KiB password bounds (removed in 1.2.2), `Connection` as a collection (only
   one `connects_to` case, `I14`).
3. "For each, the SDK's local verdict (building the spec and calling its deploy method under an audit hook) is compared with the daemon's answer to the same document sent as raw JSON by a test
   helper that bypasses the SDK": for all 60. Local verdict: `Cls.from_dict(doc)` then `Cluster.deploy(spec)` against the scripted HTTPS endpoint (`shared/endpoint.py`, logs every request), both
   under `sys.addaudithook`. Daemon: `POST /v3/deploy` with `http.client`, the document as raw JSON. In the 40 invalid cases the SDK raised in `from_dict` (40 of 40), so the deploy call was
   never reached for them (there is no spec object to deploy).
   - "the 40 are rejected locally and answered `invalid`": rejected locally `ValidationError` 40/40; answered `400 invalid` by the daemon 40/40 on `m1`, and the same answer (status, code, path,
     message) on all three controllers 40/40, 120/120 answers.
   - "the 20 are accepted locally and, sent with disposable ids that the test removes afterwards, not answered `invalid`": accepted locally 20/20 (the deploy call sent one `POST /v3/deploy`
     to the scripted endpoint in each, and its body equalled `to_dict()` in 20/20); the daemon answered `200` in 20/20 (sent through `m1`, `m2`, `m4` in turn). All 20 were removed after the
     comparison and `apps`, `jobs` and `webhooks` held no corpus id afterwards (`left []`); the secret `p6-sec` was removed too.
   - "each local `path` names the defective field and equals the `path` of the daemon's answer for the same document": equal to the daemon path (after `resources[0].`) 40/40, as strings
     (for example `env["1X"]`, `labels["Bad"]`, `volumes["/data"].type`, `scale.rules[0].target`, `image.credentials.password`, `routes[1]`). The local path is at the field I named before the
     run (`defect`, or under it) in 39/40. The one that is not: `I25`, two volumes with one name. I named `volumes["/cache"].name`; the SDK and the daemon both name `volumes["/data"].name` (the
     second of the two keys in sorted order, daemon text: `volume name "data" is already used by volumes["/cache"]`). Both fields carry the duplicated name; my label picked the other one.
     I did not change the label or rerun: by the expectation as written, E3 is not met for `I25`; `I25` agrees with the daemon.
   - Message form: local `message` starts with `<path>: ` 40/40; daemon `message` starts with `resources[0].<path>: ` 40/40. The reasons differ in words (`I01`: local `must be a lowercase
     DNS label: ...`, daemon `expected a DNS label`); the record asks for the path.
   - Local verdict differs from the daemon verdict in 0 of 60.
4. "A declaration with 5 defects (an invalid `id`, `pod_spec.image`, `pod_spec.port`, `scale` and `routes[0].domain`) raises a `ValidationError` whose path is the first in document order
   (`id`), whose message names that path only and none of the other four": `App.from_dict({"id": "Bad_ID", "image": "UPPER/Repo:1", "port": 70000, "scale": -1, "routes": [{"domain":
   "not a domain", ...}]})`. In 20 fresh interpreters (`PYTHONHASHSEED` 1 to 20, the key order of the document and of the route shuffled with `random.Random(seed)`, 19 distinct key orders among
   the 20): `ValidationError` 20/20, `path` `id` 20/20, message `id: must be a lowercase DNS label: 1-63 characters of a-z, 0-9 and inner '-'` 20/20, and none of the words `image`, `port`, `scale`,
   `routes`, `domain` in it. "identical in 20 repeated runs and whatever the order of the keys": 1 distinct `(class, path, message)` in the 20 children, and 1 in all 120 orders of the 5 keys in
   the parent. "with that defect fixed the next in document order (`pod_spec.image`) is reported": `image` in 20/20. Beyond the record: fixing one at a time the next paths were `port`,
   `routes[0].domain`, `scale`, then accepted, in 20/20 each. The daemon on the same 5-defect document: `400 invalid` at `resources[0].id` (same first path).
5. "The audit hook records 0 `socket.connect` and `socket.getaddrinfo` events during local validation": 0 and 0 in the windows of the 40 invalid cases (all `socket.*` events together: 0), 0
   requests logged by the scripted endpoint in those 40; 0 and 0 in the `from_dict` windows of the 20 valid cases; 0 and 0 in the 20 children and the 120 parent runs of the 5-defect case.
   Not met, and it is an expectation of mine, not a sentence of the record: I expected at least one `socket.connect` in the deploy window of each valid case as a proof that the hook sees
   connections; it saw 0 in 20 of 20. The cause is in `hook-probe.json`, run afterwards on the scripted endpoint: `Cluster(...)` opens no connection (0 events); the first call opens it (1 `socket.connect`,
   1 `socket.getaddrinfo`, requests `GET /v3/info` and `POST /v3/deploy`); and the 40 twin documents had already used that connection when the valid windows ran. A plain `socket.create_connection` under the
   hook gives 1 and 1. A request on an open connection leaves no connect event: that is why the main check also counts requests at the endpoint (0 in the 40 invalid windows). In the DNS control
   below, the two cases that reached the endpoint show requests 1 and 0 events for exactly this reason.
6. "Negative control: removing the DNS-label check on `App.id` locally makes at least one case disagree with the server": the SDK copy has `id = _check_dns_label(_now(id), "id")` replaced by
   `id = _now(id)` in `_Workload.__init__` (`assets/control-dns/console.log` holds the diff; the base class carries the id of `App` and `Job`). The same check on the same cluster: exit 1,
   2 of 60 cases disagree: `I01` (`P6-I01`) and `I02` (64 characters) are accepted locally (one `POST /v3/deploy` each reached the scripted endpoint) and answered `400 invalid` at `id` by the
   daemon on all three controllers. E1, E3, E4, E5 and E6 are not met on the copy (E6: the first path is `image`, 20/20).
7. "a build that reports the defects in set order or the last defect first fails the repeated-run check": two copies whose `from_dict` of an `App` checks the fields one at a time, in the iteration
   order of `set(data)` (`set-order`) or from the last field in document order to the first (`last-first`) (diffs in the control logs). `set-order`: 5 distinct paths in 20 runs (`id` 6, `image` 3,
   `port` 4, `routes[0].domain` 3, `scale` 4), `id` only 6/20, check exits 1. `last-first`: path `scale` in 20/20, `id` 0/20, check exits 1. Both fail the repeated-run check the real SDK passes.

## What was not observed, or observed false

- E3, `I25` (above): my label of the defective field of a duplicated volume name was the other of two fields that carry it; the local path and the daemon path are equal.
- E5 (secondary expectation of mine): the deploy window of a valid case holds 0 connect events because of keep-alive; see the probe. The record's own sentence (0 events during local validation) is
  observed.
- The valid documents were sent to the daemon as raw JSON only. The SDK's own deploy of them went to the scripted endpoint (body equal to `to_dict()`, 20/20), not to the cluster.
- The 40 invalid documents were rejected in `from_dict`; the deploy call was not made for them.
- One Python (3.14.4). One cluster, one daemon binary. Rules that need cluster state (a missing secret, a `(domain, path)` of another app, quotas) were not exercised, as the record leaves them to the server.
- Prices and usage: left out (release 1.2.3).

## Product defects

None found: no case where the SDK rejects what the daemon accepts, none where the SDK accepts what the daemon answers `invalid` (the 60 documents), and the 5-defect case reports `id` first in all runs.
Only the reasons' wording differs between SDK and daemon (not asked by the record).

## Cleanup

`live clean` run; containers, networks, volumes of the prefix 0, 0, 0; `~/nca123/live-nca-bl-pycor006` removed; the SDK copies in `/tmp` removed; no daemon mutant was built (none is needed by the record).
The key of the cluster was only in memory (Authorization header); no log holds a key. `keyscan.sh HEAD` was run before the push.

## Verdict

PASS. A corpus of 60 declarations, 20 valid and 40 with exactly one defect of 40 kinds, each built through the SDK under an audit hook and sent as raw JSON to a live cluster of three controllers. The 40 were rejected locally in `from_dict` and answered `400 invalid` by the daemon, 120 of 120 through the three controllers. The 20 were accepted locally, each sending one deploy whose body equals `to_dict()`, and accepted by the daemon. The local path equalled the daemon's path, its `resources[0].` in front apart, in 40 of 40, and the two verdicts differed in 0 of 60. The document with 5 defects raised `ValidationError` at `id` in 20 of 20 new interpreters with different hash seeds and key orders, with one message that names none of the other four, and at `image` once the id was fixed. The audit hook recorded 0 `socket.connect` and 0 `socket.getaddrinfo` while the 40 were rejected and in the 5-defect runs. The controls fail: an SDK copy without the name check of the id accepts two declarations that the daemon refuses, one that reports from a set gives 5 different first paths in 20 runs, and one that reports the last defect gives `scale`.

Named: for two volumes with one name the SDK and the daemon both name the first of the two fields, where the tester's own label had the second; they agree with each other. `Cron` and `Handler` are `Job` and a `Connection` is `connects_to`. The price sheet rules are left out, since 1.2.3 removes prices. One expectation of the tester's own, that the hook sees a connection during a valid deploy, was not met because the connection was already open.
