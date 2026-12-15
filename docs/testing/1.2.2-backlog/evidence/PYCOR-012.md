# PYCOR-012: the public surface is exactly the plan's

Python SDK 1.2.2 (admin API v3), `sdk/python/src` of branch `bl/PYCOR-012` with `origin/backlog/1.2.2` merged at `12695f39` (PR #151), merge commit `b96810e7f8491c3957348108df5665da0569eb3c` when the final run was made. The branch adds only helpers and evidence; `git diff -- sdk daemon` is empty after the controls. sha256 over the relative names and bytes of all `*.py` files of `sdk/python/src/nabedra_container_apps`: `2662f321ea3f579361f1abac065a809b6b2a6f6823a0d66290580039adc488a4` (the first run, on `ce23dd08`, had `c4bcf0665fd072e324b2c7270a4f93d30322e8dab09fc3161a454f05bf906f4e`; the difference is the merge, which also touched `specs.py`). Python 3.14.4, WSL Ubuntu, load average 2.48 at the start (no timing is judged). No cluster; the audit part uses the scripted HTTPS endpoint of `helpers/shared/endpoint.py`.

Run: `bash docs/testing/1.2.2-backlog/helpers/PYCOR-012/run.sh`, once on this tree (check, control A, control B). Logs in `evidence/assets/PYCOR-012/`: `run.log`, `expected.resolved.tsv` (the table), `findings.tsv`, `control-a/`, `control-b/`, `control-diff.txt`. The table as written is `helpers/PYCOR-012/expected.txt`. `check.py` ends `PASS: 0 differences`, exit 0.

## The table and how it was read

`expected.txt` has 138 rows from 191 document lines; `check.py` finds every line again by an anchor text before comparing: 191 of 191 found. Rows: 84 methods, 2 properties, 12 attributes, 3 classmethods or static calls, 37 names that must be absent. Of the 86 signatures compared, 74 are from signature blocks (names, order, kinds, defaults) and 12 from call examples or prose (only the keywords and the number of positional arguments the text shows). Annotations are not compared.

"The plan's" is the 1.2.2 surface (backlog README, "How a 1.1 record is read on 1.2.2"). The 1.2.0 plan keeps the 1.1.0 signature blocks for what it does not restate (`docs/api/v3.md:81`), so those blocks are the base of the table, and a later document wins wherever it speaks. Four entries are amended that way, each with the newer lines as source and the 1.1.0 line kept beside it as `superseded` in `expected.resolved.tsv`: `machines.list` filter `state` (`docs/api/v3.md:69`, `plans/1.2.0/cluster.md:127`), `tokens.create` without `max_uses` and `labels` (`plans/1.2.0/cluster.md:128`), and `id` for `webhooks.get/remove/test/deliveries` (`docs/api/v3.md:34`, `plans/1.2.0/cluster.md:127`). `plans/1.2.0/cluster.md:128` speaks of `tokens.create` directly. The other sources name the machine's lifecycle field and the webhook declaration's identifier, not the method parameters; the amendment applies them to the parameter that carries the same value. This was the coordinator's decision.

## First run and how its ten differences were settled

The first run, on `ce23dd08`, ended `FAIL: 10 differences` (0 missing, 3 extra, 7 mismatched).

| # | Difference | Settled by |
|---|---|---|
| 1 | `machines.list` filter `status` (`plans/1.1.0/cluster/machines.md:55`) against `state` (`_machines.py:69`) | table amended: `docs/api/v3.md:69`, `plans/1.2.0/cluster.md:127` |
| 2, 3 | `tokens.create` `max_uses`, `labels` (`plans/1.1.0/cluster/tokens.md:14-15`) absent from `_tokens.py:51-57` | table amended: `plans/1.2.0/cluster.md:128` |
| 4-7 | `webhooks.get/remove/test/deliveries(name)` (`webhooks.md:43,45,46,47`) against `id` (`_webhooks.py:34,38,42,47`) | table amended: `docs/api/v3.md:34`, `plans/1.2.0/cluster.md:127` |
| 8 | `Cluster.resources_from_dict` (`cluster.py:155`) named by no document | documented after the first run found it, by PR #151 (`sdk/python/README.md:123`); this counts as one fix attempt |
| 9 | `Watch.cursor` (`events.py:190`) named by no document | same, PR #151 (`README.md:119`) |
| 10 | `machines.drain_status` (`_machines.py:84`) named by no document | same, PR #151 (`README.md:117`) |

## Observations on the final tree

1. Missing methods: 0 of 101 documented members.
2. Extra public methods: 0, on Cluster, 12 collection classes, `Watch` and `Deployment`.
3. Mismatched parameters: 0 of 86 compared signatures.
4. 25 removed or deferred names: 25 of 25 absent (document lines in `expected.resolved.tsv`, group `named25`), and 12 further removed names absent too. The record's `jobs` is not among them: `plans/1.2.0/jobs.md:43` makes `cluster.jobs` part of the surface. No `create`, `update` or `delete` on 9 declarative collections; 0 of 99 signatures have a parameter `expected_revision`.
5. Audit hook (`socket.*`, `ssl.*`): the objects came from the scripted endpoint (4 requests: `GET /v3/info`, `POST /v3/deploy`, `GET /v3/apps/web/logs`, `GET /v3/events`), which was then stopped (connecting to its port gives `ConnectionRefusedError`). 27 result classes: 23 have no public method; `Deployment` (status, wait_ready), `Watch` (7 members and `cursor`), `LogStream` (5) and `Event.from_env` have. 33 calls, including the 14 declaration classes: `Deployment.status` 12 events and `wait_ready` 15 (allowed; they show the hook sees the SDK's requests), `Watch` 0, every other call 0.
6. Not seen by the hook: `recv` and `send` on an open connection raise no audit event. `LogStream.__next__` returned a `Log` read from the connection opened by `apps.logs()`, with 0 events and no new request. `apps.logs` and `jobs.runs.logs` return a `LogStream` that holds a connection, where `plans/1.1.0/cluster/app.md:91` says `Iterator[Log]`.

## Negative control

The record's control removes `registries.test`; registries are removed on 1.2.2 (`docs/release-1.2.2.md:83-87`), so control A removes `webhooks.test` from a copy made with `cp -rL` (the diff is at the top of `control-a/run.log`). The real package ends `PASS: 0 differences`, exit 0. Control A ends `FAIL: 1 differences`, exit 1: `FINDING 1 [missing method] WebhookCollection.test`. That is the whole difference between the two runs (`control-diff.txt`). So the control turns a pass into a fail.

Control B (five other mutations in one copy) ends `FAIL: 8 differences`, exactly its own and nothing else: `extra public member AppCollection.create` and `create/update/delete cluster.apps.create`; `signature MachineCollection.drain` (default `"10m"` changed to `"5m"`); `signature CertificateCollection.remove` (`force` positional, keyword-only marker removed); `SecretCollection.rotate` present (`present but removed or deferred` and `extra public member`); `socket events` for `LogStream.close` and `LogStream.__exit__` (1 `socket.getaddrinfo` each). `control-diff.txt` lists these 8 as the findings the real run does not have, and none of the real run's findings is gone (the real run has none).

## Not observed or different from the wording

- The record's lists are 1.1 names. `machines.status/resources`, `apps.deploy/deliveries`, `volumes.status/ready/detached/resized/deleted`, `registries`, `images`, `connections`, `crons` and `crons.runs` are absent on 1.2.2 by the documents above (checked absent, not counted as missing). The present members the record does not list are `apps.sources`, `apps.set_max_runtime`, `jobs`, `jobs.runs`, `certificates`, `machine_scale`, `volumes.remove/done`. The record's `jobs` (absent) is the reverse on 1.2.2.
- Public methods are the non-underscore names plus the iteration and context-manager dunders; other dunders (`__eq__`, `__repr__`) were not called. Only 4 result classes and 14 declaration classes have a method to call. `aws.infra` and `webhook.verify` (module functions) are in the table only as the absent `min_machines` and `max_machines`.
- `docs/api/v3.md:237` and `docs/release-1.2.2.md:112` give `DELETE /v3/machine-scale` and the CLI an `If-Match` / `--if-version`; the Python block `plans/1.2.2/README.md:176` is `remove()` and the code (`_machine_scale.py:27`) matches it. Not counted.
- "A feature the plan marks planned is present" is PYCOR-033 and was not checked. One Python version (3.14.4).
