# PYEDGE-004: invalid call arguments raise ValidationError before any request

Python SDK 1.2.2 (admin API v3), `sdk/python/src` of branch `bl/PYEDGE-004`, check committed at `4e25c38d` (the scripted part and the control ran at that commit) and corrected at `9b5a2169` (live part rerun at that commit); this note and the assets are committed on top; no product file changed (`git diff -- sdk daemon aws-handler` is 0 lines after every run). `sdk/python/src` and `daemon/src` are identical to commit `99c364ed` (`git diff 99c364ed HEAD` over both is empty). sha256 over the relative names and bytes of all `*.py` of `sdk/python/src/nabedra_container_apps`: `f4acb60b2e2c568ad213b73fe50c556144be50795b95a3491d0d0285b7f03a63`. Daemon release binary `~/nca123/rel/nca-99c364ed`, sha256 starts `92e7d313cb29297f`, reports version 1.2.2, API 3. Scripted part: Python 3.14.4, OpenSSL 3.5.5. Live part: Python 3.11.18, Docker 29.1.3, WSL Ubuntu.

Rerun: `bash docs/testing/1.2.2-backlog/helpers/PYEDGE-004/run.sh` (about 2 minutes: 10 s of scripted part, 10 s of control, then the cluster). `run-live.sh` is the live part alone. Assets in `assets/PYEDGE-004/`: `check.log` (the run), `table.tsv.gz` (917 rows: kind, parameter, value, method, outcome, path, request id, message), `control/` (`check.log`, `table.tsv.gz`, `mutation.diff`), `live-run1.log` and `live.log` (the two live runs), `cluster-status*.txt`, `cluster-version*.txt`, `environment*.txt`.

## What was fixed before the first run

The expectations are in the docstrings of `helpers/PYEDGE-004/check.py` and `live_check.py`, committed at `4e25c38d` before anything ran. They come from the SPEC and PASS text of the record and from `docs/api/v3.md`, not from the SDK's validators. Reading of the 1.1 names, by the README table: `cron_id` is a job id; `Connection.source` is the id of the app (or job) that declares `connects_to`; a registry login is `PrivateImage(ref, credentials=Login(...))` and there is no `registries.set` (`/v3/registries` is gone); `expected_revision` is `if_version`; the prefix is `/v3`. Two decisions in the table, made before the run: `{"a": None}` is not tried on `machines.label`, because a `None` value deletes a label there (`nca machine label ID K=V|K-`, docs/api/v3.md); and a "path" inside a registry host cannot be told from the repository of an image reference, so the registry-host values are scheme, userinfo and whitespace in an image reference, plus an empty path segment (`ghcr.io//acme/web:3`).

## The value table (917 cases, 243 values, 21 kinds, 81 methods)

Each value was passed through every method of its kind. A case passes when the call raises `ValidationError` (isinstance), does not return, and the endpoint's log stays at 0 requests and 0 connections.

| Kind | Values | Methods (count) | Cases |
|---|---:|---|---:|
| app_id | 10: `a/b`, `..`, `a..b`, `a%41`, `a b`, `Web`, NUL, newline, 64 characters, empty | 15 (`apps.get remove status metrics pods sources history start stop restart logs rollback set_max_runtime metrics_push`, `volumes.list(app_id=)`) | 150 |
| cron_id (job id) | the same 10 | 6 (`jobs.get run remove pause resume`, `jobs.runs.list(job_id)`) | 60 |
| secret name | the same 10 | 4 (`secrets.get set remove`, `Secret(name)` in a deploy) | 40 |
| Connection.source | the same 10 | 2 (`deploy(App(id, connects_to))`, `deploy(Job(id, connects_to))`) | 20 |
| registry host | 12: `https://`, `http://`, `oci://` scheme, `user@`, `user:pw@`, `@` userinfo, space, tab, newline, no-break space, leading space, empty path segment | 3 (`PrivateImage` of an app, of a job, plain image string of an app) | 36 |
| opaque machine id | 16: empty, 256 characters, `a/b`, `%41`, `%2F`, space, `a?b`, `a#b`, NUL, 0x01, newline, DEL, tab, `é`, `ß`, `名前` | 7 | 112 |
| opaque pod id | the same 16 | 2 (`apps.logs(pod_id=)`, `apps.metrics_push(pod_id=)`) | 32 |
| opaque run id | the same 16 | 4 (`jobs.runs.get cancel wait logs`) | 64 |
| opaque token id | the same 16 | 1 (`tokens.revoke`) | 16 |
| opaque volume id | the same 16 | 5 (`volumes.get remove done failed`, `deploy(adopt=)`) | 80 |
| int that is a bool | 12: `True`, `False` for `limit`, `tail`, `attempt`, `revision`, `if_version`, `max_uses` | 13 | 26 |
| limit or max_uses below 1 | 12: 0, -1, -2, -100, -2**31, -2**63 for each | 4 | 24 |
| negative tail | 6: -1, -2, -10, -100, -2**31, -2**63 | 2 | 12 |
| revision or expected_revision below 0 | 12: the same 6 for `revision` and for `if_version` | 6 | 36 |
| timeout | 12: 0, 0.0, -1, -0.5, `True`, `False`, `"5"`, `"5x"`, `"0s"`, `"0ms"`, `"-1s"`, `""` | 4 (`Cluster(timeout=)`, `jobs.runs.wait`, `machines.drain`, `Job(timeout=)`) | 48 |
| expires_in | the same 12 | 2 (`machines.invite`, `tokens.create`) | 24 |
| labels | 12: int, `None`, float, bytes, list, bool and dict values; int and `None` keys; a string; a list; an int | 8 | 95 |
| scope | 9: `root`, `ADMIN`, empty, `join-as-worker`, `join-as-controller`, `write`, `admin `, 1, `None` | 1 (`tokens.create`) | 9 |
| role | 8: `admin`, `Worker`, empty, `controller `, `leader`, `voter`, `None`, 1 | 1 (`machines.invite`) | 8 |
| stream | 7: `stdin`, `STDOUT`, empty, `out`, `both`, `None`, 1 | 1 (`apps.logs`) | 7 |
| group_by | 9: `["bogus"]`, `["APP_ID"]`, `[""]`, `["app"]`, `["app_id","bogus"]`, `["label:"]`, `["machine"]`, `[None]`, `["user"]` | 2 (`usage.query`, `usage.costs`) | 18 |

## Observations

Scripted part, `check.log` (uptime at the start 17:53:00, load average 8.33 7.63 8.65; at the end 17:53:02, 7.98 7.57 8.62; the table took 1.8 s):

1. Every invalid value raised `ValidationError` before any request: 917 of 917 cases. All 917 had no request id (a local refusal), outcome `ValidationError`, and the message names the parameter. The endpoint's log held 0 requests and 0 failed connections after the table, not even the `GET /v3/info` handshake. The same endpoint then logged `GET /v3/info` and `GET /v3/apps/web` for one valid call, so the 0 means 0.
2. The size of the table: 243 values of 21 kinds (the smallest kind has 6, `negative tail`), 81 methods. The record asks for at least 90 values, at least 6 of each kind and 14 methods.
3. A 63-character id passes and arrives as one segment: `GET /v3/apps/<63 a>` for `apps.get`, `/status`, `:stop`, `/v3/jobs/<63 a>` and `/runs`, `/v3/secrets/<63 a>` for a read and a `PUT`, and in the body of a deploy (`resources[0].spec.id`). Also accepted and sent as given: `a`, `0`, `a-b`, a 63-character id with inner hyphens, `web-1`. Each was exactly one request after the handshake.
4. Opaque ids are percent-encoded into one segment: `a:b` as `a%3Ab` for `machines.get`, `jobs.runs.get`, `jobs.runs.cancel` (`/v3/runs/a%3Ab:cancel`), `tokens.revoke`, `volumes.get`, `volumes.done` (`/v3/volumes/a%3Ab:done`), and as `pod_id=a%3Ab` in the query of `apps.logs`; `A.b_c-D:E` as `A.b_c-D%3AE`; a 255-character id unchanged. An opaque id `a/b` is refused with `ValidationError` and 0 requests on all 7 machine, 2 pod, 4 run, 1 token and 5 volume methods; it never reached the endpoint as `a%2Fb`.
5. `GHCR.IO`: accepted, but not lower-cased. `PrivateImage("GHCR.IO/acme/web:3", credentials=Login(...))` of an app and of a job, and the plain string `"GHCR.IO/acme/web:3"`, were all accepted, and the deploy body carried `image.ref` (or `image`) as `GHCR.IO/acme/web:3`, not `ghcr.io/acme/web:3`. The same for `Ghcr.Io:5000/acme/web:Rel-3` (4 of 4 checks of the lower-casing failed; 4 of 4 checks that the call is accepted and sent passed). The expectation was fixed before the run on the record's sentence, read on 1.2.2 as the host of the image reference arriving lower-cased. In the SDK, `PrivateImage.to_dict` returns `ref` as given (`sdk/python/src/nabedra_container_apps/specs.py` line 1405) and `_normalize_image` (line 286, lower-cases the host) is used only for `_canonical` (lines 1408 and 1540: equality), not for the wire. Whether the daemon lower-cases is not observed here.
6. The connection id `api->db/tcp` is not an argument of any 1.2.2 method (the connections collection is gone; `connects_to` takes app ids). It was not observed through a public method. As an auxiliary line that does not count, the private path encoder `_transport.seg` sends it as `/v3/apps/api-%3Edb%2Ftcp`.
7. Probes, not counted: `machines.get(".")` and `machines.get("..")` are accepted (both match `[A-Za-z0-9._:-]`) and reach the endpoint as `/v3/machines/.` and `/v3/machines/..`, a dot segment that a proxy may resolve. The number 5 is accepted as `expires_in` by `machines.invite` and `tokens.create` (the request is sent), while the SPEC says `expires_in` accepts Duration strings only; the SPEC does not list a positive number among the refused values. A bad id in the `connects_to` target of an app: 10 of 10 bad DNS values refused at construction.

Live part, a cluster of 3 controllers (voters `...1`, `...2`, `...4`, quorum true) and one worker, release `nca-99c364ed`, one `Cluster` of the SDK over HTTPS to `172.31.240.12:7400`. Run 1 at 17:53 (load average at the start 14.55 9.41 9.16, at the end 15.79 9.75 9.28), run 2 at 17:55 (load 11.57 9.79 9.33 at the start of the script, 19.00 12.62 10.37 at the end). The load is that of a shared machine; no bound of the record is a time.

8. Run 2: all 10 checks pass. Five requests that only the server rejects raised `ValidationError` with `code` `invalid`, `status` 400 and a non-empty `request_id`: L1 a deploy of an image the fixture registry does not hold (path `resources[0].image`, `image "172.31.240.29:5000/live/p4-no-such-image:1" was not found`); L2 a deploy whose `connects_to` names an app that sleeps at zero pods (the request-woken app itself was accepted first; path `resources[0].connects_to`); L3 a deploy that makes an app request-woken while another app connects to it (path `scale.min`; the app and its client were accepted first); L4 a deploy of an infrastructure job on `capacity.needed` with no `machine_scale` (path `resources[0].on`); L5 `certificates.add(b"not a certificate")` (`file 1 is not a certificate, key or PFX bundle`). The 5 request ids are different (`req_28da...`, `req_839e...`, `req_fe2b...`, `req_94c5...`, `req_2112...`) and so are the messages. For contrast, `apps.get("A/b")` raised `ValidationError` with request id `None` and sent nothing.
9. Run 1 of the live part: L1, L2, L3 and L5 passed and L4 failed (the call returned: the daemon accepted a deploy of a job on `capacity.needed`). That was a mistake of the check, not of the product: I had made an ordinary job, and only an infrastructure job is a responder (`daemon/src/state/responders.rs`, query `WHERE json_extract(declared,'$.infrastructure')=1`; also `docs/testing/1.2.2/daemon/evidence/machine_scale/VMS-001.md` S10). I corrected L4 to `infrastructure=True`, committed that at `9b5a2169`, and ran the live part once more (run 2 above). `live-run1.log` is the first run. The scripted part and the control were not rerun. No other expectation was changed.

## Negative control

`run.sh` copies `sdk/python/src` (`cp -rL`) outside the clone and patches the copy (`mutate.py`; diff in `control/mutation.diff`; copy sha256 `d3767fb7ea26f9f0afaec8b7b088287789c7b2c8af23f93f0c3b52f39106dd5b`): `_check_dns_label` (specs.py) and `check_opaque_id` (_common.py) return their argument unchecked, which removes the local id checks and nothing else. The same check on the copy exited 1 (`control/check.log`): 343 of 917 cases ok, 574 cases not. In those 574 cases (all app, job, secret, Connection.source and opaque-id cases) the call went to the endpoint and returned `NotFoundError` with a server request id: 575 requests logged, the first the handshake, e.g. `GET /v3/apps/a%2Fb`, `GET /v3/apps/a%2Fb/status`. So an id like `a/b` then does arrive as `a%2Fb`. The 343 cases that still pass are the other kinds (registry host, bool, limits, tail, revisions, durations, labels, enums). 7 of 39 checks failed: the table, the 0-request log, the sanity line (its log now starts with `/v3/apps/a%2Fb`), and the 4 `GHCR.IO` lower-casing checks (as on the product). The check that "the endpoint's log holds 0 requests" failed with `575 requests`. `git diff` of the clone after the run: 0 lines.

## Not observed and limits

- The `registries.set` sentences (`GHCR.IO` as `/v2/registries/ghcr.io`) have no 1.2.2 counterpart; the reading used is the host of an image reference. It is observed false for the SDK (item 5). A path inside a registry host is not separate from the repository of a reference, so only an empty path segment was tried; `https://`, `http://`, `oci://`, userinfo and whitespace are refused.
- The connection id `api->db/tcp` (item 6): no public method takes one.
- No accepted value of `timeout` or `expires_in` was sent as a positive duration (`"5s"`, a number), so "`timeout` accepts numeric seconds and Duration strings" is not observed as an acceptance (only the number 5 as `expires_in`, a probe).
- Not tried: ids of webhooks and certificates (not named in the SPEC), `watch(cursor=)`, the enum `state` of `machines.list`, `jobs.runs.list` and `volumes.list`, dates of `usage.*`, and bad values inside the specs other than the ones named. The SDK has no async client.
- Cleanup: every app made in run 2 was removed by the check; in run 1 the ordinary job `p4c` that the daemon accepted stayed until `live clean`. Both clusters were removed (`live clean`, then the work directory); no container, network or volume with prefix `nca-bl-pyedge004` was left.
- A valid value of every method was sent once to a scripted endpoint before the run, to catch a harness fault (a wrong keyword); it found one (a duplicated `image` keyword in a lambda of the table), fixed before the commit at `4e25c38d`.

## Verdict

PASS at the first attempt, no fix needed, with one reading.

- 917 of 917 invalid calls (243 values, 81 methods) raise `ValidationError`, and the endpoint receives 0 requests. The record asks for 90 values through 14 methods.
- A 63-character id arrives as one path segment, and `a/b` as an opaque id is refused.
- 5 requests that only the server refuses raise `ValidationError`, each with a request id.
- The control without the id checks sends 574 of those calls to the endpoint and fails.
- Reading: 1.2 removed `registries.set` and the connections collection, so `GHCR.IO` as a path and the id `api->db/tcp` have nothing to apply to, as already settled for PYCOR-025 and PYCOR-027. The expectation in this note that the SDK itself lowers the host of an image was the tester's, made before the run, and it was not met: the SDK sends the reference as written and the daemon normalizes it (`daemon/src/v2/validate/mod.rs:525`, read in the source and not observed here).
- `expires_in=5` is accepted because 1.2 allows numeric seconds for every duration, as settled for PYCOR-026 and PYCOR-027.
- Beside the record: `.` and `..` are accepted as opaque ids and go into the path as they are.
