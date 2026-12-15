# PYCOR-033: unsupported features raise UnavailableError and are never ignored

Python SDK 1.2.2 (admin API v3), `sdk/python/src` at commit `e06b5dc29383199ba5b794aad096b9990347b913` of branch `bl/PYCOR-033` (helpers and this note committed on top; no product file changed, `git status sdk daemon` empty after the control). sha256 over the relative names and bytes of all `*.py` of `sdk/python/src/nabedra_container_apps`: `c4bcf0665fd072e324b2c7270a4f93d30322e8dab09fc3161a454f05bf906f4e`. Python 3.14.4, OpenSSL 3.5.5, WSL Ubuntu, load average 1.69 2.21 1.30 at the start of the run. Scripted endpoint: `helpers/shared/endpoint.py` (test CA, answers from a script, logs every request; the `GET /v3/info` handshake is left out of every count).

Rerun: `bash docs/testing/1.2.2-backlog/helpers/PYCOR-033/run.sh` (about 25 minutes: 5 attempts with backoff for each of 13 calls, then the same on a patched copy). Logs: `assets/PYCOR-033/run.log`, `cases.tsv` (26 rows), `requests.tsv` (every request: attempt, offset, method, target, `Idempotency-Key`, `If-Match`, body hash), `control/`.

## The 13 calls by their 1.2.2 form

`webhooks.deploy`, `prices.deploy` and `App(scale=Autoscale(...))` are declarations of `cluster.deploy(...)` (reading table). All 13 exist in 1.2.2; none is removed, so no release note retires any part of the record. The record's `/v2` names read as `/v3`.

| # | Record | 1.2.2 call | Request |
|---|---|---|---|
| 1 | `App(scale=Autoscale(...))` | `cluster.deploy(App(..., scale=Autoscale(min=1, max=5)))` | `POST /v3/deploy` |
| 2 | `apps.metrics_push` | `apps.metrics_push("web", "queue_depth", 2.5, pod_id=..., timestamp=...)` | `POST /v3/apps/web/metrics` |
| 3 | `usage.query` | `usage.query(start, end, group_by=("app_id","kind"), labels=..., daily=True)` | `GET /v3/usage` |
| 4 | `usage.costs` | `usage.costs(start, end, group_by=..., labels=..., daily=True, prices=sheet)` | `POST /v3/usage:costs` |
| 5 | `prices.get` | `prices.get()` | `GET /v3/prices` |
| 6 | `prices.deploy` | `cluster.deploy(PriceSheet(...))` | `POST /v3/deploy` |
| 7 | `prices.remove` | `prices.remove(if_version=3)` | `DELETE /v3/prices` |
| 8 | `webhooks.list` | `webhooks.list()` | `GET /v3/webhooks` |
| 9 | `webhooks.get` | `webhooks.get("hook")` | `GET /v3/webhooks/hook` |
| 10 | `webhooks.deploy` | `cluster.deploy(Webhook("hook", url=..., events=[...], secret=Secret(...)))` | `POST /v3/deploy` |
| 11 | `webhooks.remove` | `webhooks.remove("hook", if_version=4)` | `DELETE /v3/webhooks/hook` |
| 12 | `webhooks.test` | `webhooks.test("hook")` | `POST /v3/webhooks/hook:test` |
| 13 | `webhooks.deliveries` | `webhooks.deliveries("hook", limit=7)` | `GET /v3/webhooks/hook/deliveries` |

Expectations come from the record. The record gives no HTTP status for `unavailable`; the script answers `503` with code `unavailable`, a per-call feature message and a per-call request id. The record's retry budget is "no more than 5 attempts" (PYFT-004); the check asserts 1 to 5 and reports the count.

## Observations (real package: `PASS: 0 failures`, exit 0)

1. Each of the 13 calls, with the endpoint answering `503 unavailable` to every request: raised `UnavailableError` with `message` equal to the scripted feature message and `request_id` equal to the scripted id (13 of 13; status 503), made 5 requests (min 5, max 5, gaps by position 0.50-0.59 s, 1.01-1.18 s, 2.01-2.39 s, 4.01-4.76 s), and returned no value (the call raised; no result was assigned).
2. Nothing dropped silently: in the first request of each call every argument is present: metrics body `{name, value 2.5, pod_id, timestamp 1767323045000}` (13 of 13 checked field by field; for example the usage query string carries `start`, `end`, `group_by=app_id,kind`, `label=team=core`, `daily=true`; the costs body carries the labels, `daily`, `group_by` and the price sheet; `If-Match: 3` and `4` on the two removes; `limit=7` on deliveries; the autoscale `min` 1 and `max` 5, the price rules and the webhook url, events and secret reference in the deploy bodies). All 5 attempts of a call are identical in method, target, body and `Idempotency-Key`.
3. No client-side feature switch: for each call, on the same `Cluster` object that had just received 5 `unavailable` answers, the endpoint was switched to a normal answer; the call made 1 request and returned the answer's value (13 of 13): a `Deployment` (`dep-1`, revision 3) for the three deploys, `None` for `metrics_push` and the two removes, 1 `UsageRow` (`pod_ms` 86400000), 1 `CostRow` (total 0.97 EUR), a `PriceSheet` (EUR, used, `cpu_core_hour` 0.04), 1 `Webhook` (`hook`, events `app.*`), a `CheckResult` (`ok` True, message `delivered`), 1 `Delivery` (`dlv-1`, event 7, 2 attempts, delivered). The arguments were present in these requests too.
4. A deploy with an unsupported declaration commits nothing and writes once: for the three deploys (autoscaled app, price sheet, webhook), after the 5 attempts the check waited 1.5 s; the log held 5 requests, all `POST /v3/deploy`, 0 others (no second write, no read of the app). The same call again raised `UnavailableError` (3 of 3), again with 5 requests of its own and a new `Idempotency-Key` (the first attempt of the first call used `31f2cb8a...`, the second call `99678dcb...`).
5. The error carries `message` and `request_id` of the answer: see 1 (13 of 13 on both).

Not observed: a daemon that lacks a feature (the record says none exists in 1.1.0; the clause is shown on the scripted endpoint only, as the record allows). The record does not say which status `unavailable` has on the wire; only 503 was scripted. That the cluster state stays unchanged after a failed deploy is shown only as "no request other than the attempts of that deploy", which is what the record asks for on the scripted endpoint. The backoff numbers are not in the record and were not asserted.

## Negative control

`run.sh` copies `sdk/python/src` with `cp -rL` to a temporary directory and patches `usage.query` there to return `[]` when its request ends in `UnavailableError` (the diff is the first lines of `assets/PYCOR-033/control/run.log`). The same check on the copy: `FAIL: 2 failures`, exit 1: `FAIL 03 usage.query [A]: raised -: None` and `FAIL 03 usage.query [A value]: the call returned [] instead of raising`. The other 12 calls still passed on the copy, so the check fails only on the mutated call. The temporary directory was removed and `git status --porcelain -- sdk/python/src` was empty afterwards.
