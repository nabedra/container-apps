# VDEP-005 scoped authorization

Everything below was observed on one build: the Linux x86-64 release binary `nca 1.2.0`, SHA-256 `1170c46df4c6724979154f4522f9a6384de7c53dc5f516784ac677060cb84153` (installed on all four machines, recorded in [candidate.sha256](assets/VDEP-005/candidate.sha256)), built from `2e95890a`. The Python SDK was the source tree at the same commit (`sdk/python/src`), not the wheel. The fixture is the WSL Docker one: three voting controllers m1, m2, m4 (m1 was the leader in every seed) and one worker m3, prefix `nca-p005`, subnet `172.31.202`. The shared fixture check in `v3_fixture.start_fixture` asserts the default prefix and subnet, so [run_with_prefix.py](../../helpers/coordination/VDEP-005/run_with_prefix.py) replaces only that assertion and then runs a helper unchanged.

## Route table

[routes.py](../../helpers/coordination/VDEP-005/routes.py) lists every operation of the daemon's v3 router and writes the allowed roles from the "Authorization oracle" table of `LAUNCH.md` (it does not read the daemon's gate). `routes.coverage()` reads `daemon/src/api/v2/mod.rs` (read only) and fails on any method, route or action verb that the table lacks or invents; it reported no difference ([route-table.json](assets/VDEP-005/route-table.json)).

- The router mounts 52 route templates, 76 method-and-route pairs and 16 action verbs (`POST {item}:{verb}`: apps 5, machines 2, volumes 2, jobs 2, tokens, registries, runs, webhooks and local webhooks 1 each). Expanded, that is 83 operations. The table adds `GET /v3/events?scope=daemon` (served only on the Unix socket), giving 84 entries.
- 70 entries are served over TLS to API keys, 13 are Unix-socket-only (`/v3/local/*` and the daemon event stream; every caller, the admin key included, must get 403 over TLS) and one is enrollment (`POST /v3/join`, probed separately).
- Seven operations the router does not mount are probed as well (`POST secrets/{}:rotate`, which `VERBS` names but nothing routes, an unknown verb, an item action without verb, `PUT` and `PATCH` of an app, `DELETE /v3/deploy`, an unknown path). Every caller gets 401, 403, 404 or 405.
- The SDK has a method for 64 of the 70 (none for `info`, `backup`, `restore-authority`, `GET deployments/{}` by id, `events` (it is `Cluster.watch`, a stream) and `tokens/{}:confirm`, which `tokens.create` and `machines.invite` send). The CLI has a command for 59 (none for `info`, `deployments/{}`, `cluster/metrics`, `apps/{}/metrics`, the machine metrics, pods and drain reads, the metrics push, `tokens/{}:confirm` and the two volume answers).

## The 20 seeded runs

[matrix.py](../../helpers/coordination/VDEP-005/matrix.py) ran seeds 3189 to 3208 against the one fixture. The fixture holds an app, an unlisted app, a job with a finished run, a webhook, a price sheet, a secret, a registry login, a retained local volume, a deployment receipt of the permitted app only, a receipt that includes the unlisted app, and one key per role: admin, read, deploy (allowlist: that app and that job), infrastructure, a join-as-worker token and a join-as-controller token, plus a caller with no credential. In each seed every role sends each entry:

| Phase | Requests per seed | Total |
|---|---|---|
| Direct HTTP, 83 entries x 7 callers, each to a randomly chosen voter | 578 | 11,560 |
| Unrouted operations x 7 callers | 49 | 980 |
| `POST /v3/join` with each caller's bearer and `expected_role` unset, worker, controller | 21 | 420 |
| Deploy key: the 73 refusals of `protected.build_cases` | 73 | 1,460 |
| SDK, every method that exists, per role | 250 | 5,000 |
| CLI, every command that exists, per role (a context per role, `--json`) | 230 | 4,600 |

That is 24,020 requests; of the HTTP ones 4,221 went to the leader and 8,319 to a follower (the 12,540 requests of the first two rows). Expected results come from the oracle: a role outside the entry's allowed set must get 403 (401 without a credential), checked as the status over HTTP and as the error code `forbidden` through the SDK and CLI. Refused requests name real fixtures, so a missing gate would have acted. A role inside the set must get the handler's answer: 200 for reads and previews with real targets; for writes it sends the same valid request at an item that does not exist (404, or `removed: false` or an empty change list with 200), or an invalid label or an omitted allowlist (400), so that it passes authorization and changes nothing. Three writes cannot be made without effect (`PUT secrets`, `PUT registries`, `DELETE prices`); admin does those in the controls. The SDK and CLI send no allowed `tokens.create`/`machines.invite` for the same reason.

Results of the second run, [matrix.jsonl.gz](assets/VDEP-005/matrix.jsonl.gz) and the per-route matrix [route-matrix.csv](assets/VDEP-005/route-matrix.csv) (1,212 rows: surface, route, role, expected, observed counts, runs, result):

- All 24,020 results matched the expected status or error code. No HTTP body and no CLI output contained any role's key, the join bearers, the secret value or the registry password (`check_keys` on every one; admin's `backup` and `restore-authority` bodies are the only ones not scanned and are never stored). SDK errors were classified by their code and not scanned.
- Over HTTP the allowed sets that were observed are: read 36 routes (every read except `tokens`, `backup`, `restore-authority`, plus `usage:costs`), deploy 6 (`info`, `apps/{id}`, `apps/{id}/status`, `jobs/{id}`, `deployments/{id}` and `deploy` preview), infrastructure 16 (`info`, `cluster/status`, `cluster/resources`, machine and volume reads, `machines:invite`, `tokens/{id}:confirm`, drain and removal of a machine, `volumes/{id}:done|failed`), join-as-worker and join-as-controller none, the caller with no credential none (401 on 70 routes, 403 on 13 local ones). Every other role and route cell is 403. Admin: 47 routes answer 200, 18 answer 404 for the missing item, 2 answer 400 for the invalid body, 13 local routes answer 403.
- Join roles: a join token's bearer is accepted by the join route only for its own role (400 for the missing certificate request, not 403), refused with 403 for the other role through `expected_role`, and the admin, read, deploy and infrastructure keys get 403; no credential gets 401. Over the SDK and CLI the join tokens never reach the daemon: both clients refuse them (`ValidationError`, `malformed API key`) in all 20 seeds; their server-side behaviour on every route is the 83 HTTP cells each.
- State: durable state (56 tables of `state.db`: the 21 of the earlier digest plus the ones that a deploy, run, volume, token, webhook, usage or machine change touches; the receipt table and five clock tables are handled below) was compared after each phase and each seed. No state table changed in any phase of any seed. Allowed SDK and CLI writes store the receipt of a retried write (`idempotency`); the refused calls of each role are run first and the receipt table is compared before and after them: unchanged for read, deploy and infrastructure in every seed. For the deploy key the table digests were compared after every one of the 1,460 refusals: 403 each time with no state table changed.
- Five usage-meter tables (`usage_days`, `usage_report`, `usage_run`, `usage_meter`, `usage_volume`) are written by the clock, not by a request. [idle-control.log](assets/VDEP-005/idle-control.log) shows an idle fixture with no request changing exactly those four tables at 282, 585 and 877 seconds. They are reported per phase but not compared.
- Two runs. The first ran all 20 seeds with every status matching and reported one state change, in seed 3200, which was a tick of those meters (the helper then compared all tables; [matrix-run1.err](assets/VDEP-005/matrix-run1.err), [matrix-run1-summary.jsonl](assets/VDEP-005/matrix-run1-summary.jsonl)). The helper now reports the clock tables and does not compare them, and compares per table. In the second run (the one kept) the only failure that `matrix.py` printed (`exit 1`) is seed 3201's deploy-refusal chain, where one case ("event trigger preview", refused with 403) saw a meter tick: its changed tables were those five and nothing else, and no state table changed in any phase. That chain still counted the clock tables; I fixed the helper (it now compares only the state tables there too) and did not run the matrix a third time. All other 19 seeds and every other phase of seed 3201 report `state_unchanged` true; the final state equals the state before seed 3189.

## Deploy keys

The 73 refusals per seed (and 20 times over) are the cases of [protected.py](../../helpers/coordination/VDEP-005/protected.py): an unlisted workload, a new app, a new webhook, a price sheet, a secret with a different identity, moved and removed secret bindings and one projected into a new file, routes, a grant, placement, labels, port, health, metrics port, reserved and maximum CPU and memory, scale, stop timeout, maximum runtime, volumes, a schedule, an event trigger, an infrastructure responder, retries, overlap and timeout of a job (each previewed and committed), a mixed allowed and forbidden batch (preview and commit), adopt, reads of an unlisted app and deployment, a live runtime override, stop, removal of the app, a job run, worker and controller invites, a machine label, key minting, confirmation and revocation of a key. Each answered 403, with no credential in the body and no state table changed. The same key was refused every other route of the table over HTTP, the SDK and the CLI.

Allowed behaviour, observed:

- `protected.py` (below) updated the image through the SDK (preview, commit, `wait_ready` ready) and through the CLI on a follower, and read the receipt.
- [controls.py](../../helpers/coordination/VDEP-005/controls.py) updated the image of the allowed app over HTTP through a follower and then through the leader (two new tag names, so two real image changes), each with a preview, the commit with the review token, and `GET deployments/{id}` until `ready`, with the pinned digest in the app history.
- The deployment receipt of the permitted app reads 200 for the deploy key; the one that includes the unlisted app reads 403.
- Reads the deploy key is refused: `apps`, `history`, `pods`, `logs`, `metrics`, `sources` of its own app, `jobs`, `runs`, machine and cluster routes. The oracle says "permitted workload and deployment reads"; I read it as the app, its status, the job and the deployment (what preview, commit and readiness need). The daemon is stricter than a wider reading, never looser.

Recreated and replayed receipts: `protected.py` removed and recreated the app and the deploy key got 403 for its read, preview and commit (state unchanged); `scoped_replay.py` saved a successful deploy request with its idempotency key, replayed it (200, same receipt, stale preview 409), recreated the app (403) and revoked the key (401), each with state unchanged. The old note's rolling replacement by a second build could not be repeated: there is one candidate binary and the 1.1 binary has no v3. I ran the check with `--replace-with` set to the candidate itself, so the fixture was restarted one machine at a time by `live.sh replace-binary` between the two replays. That shows that the saved receipt survives the daemons' restart (200, same receipt id `d-7`, before and after). It cannot show that one build accepts or scopes a receipt saved by another build; that earlier observation was on older builds and is not carried over.

## Existing helpers, rerun once on the candidate

- [protected.py](../../helpers/coordination/VDEP-005/protected.py): exit 0; SDK deploy image control, CLI deploy and CLI scope refusal (exit 1, "scope"), 73 protected operations plus 3 recreated-workload requests, all 403 with the state digest unchanged ([protected.jsonl](assets/VDEP-005/protected.jsonl)). Admin control after recreation: deploy updated.
- [scoped_replay.py](../../helpers/coordination/VDEP-005/scoped_replay.py): exit 0 as described ([scoped-replay.jsonl](assets/VDEP-005/scoped-replay.jsonl)).
- [worker.py](../../helpers/coordination/VDEP-005/worker.py): with the worker's own public CA pinned, the real admin key got 403 `forbidden` for cluster status, token inventory, a deploy preview and token issuance, with state unchanged; `nca --context local status` on the worker succeeded ([worker.jsonl](assets/VDEP-005/worker.jsonl)).
- [roles.py](../../helpers/coordination/VDEP-005/roles.py): exit 0 after all 20 seeds (3189 to 3208), 5,040 responses (6 roles x 42 paths), all matching, and the final durable-state comparison passed ([roles.jsonl.gz](assets/VDEP-005/roles.jsonl.gz)). It took 40 seconds; the earlier stop in seed 14 did not recur and I cannot say why it happened.

## Worker

[worker_routes.py](../../helpers/coordination/VDEP-005/worker_routes.py) sent every entry of the table (83, `join` excluded) with the admin, read, infrastructure and deploy keys to the worker's TLS listener, 332 requests: all 332 answered 403 `forbidden`, the state tables were identical afterwards, and the worker's local socket answered `status` and `local-webhook list` ([worker-routes.jsonl](assets/VDEP-005/worker-routes.jsonl)).

## Successful controls

[controls.py](../../helpers/coordination/VDEP-005/controls.py) ([controls.jsonl](assets/VDEP-005/controls.jsonl)) ran once: 42 recorded steps, none failed. Each write changed the state tables (apart from the checked ones below), each read changed none:

- Admin writes with an effect: `PUT secrets` (HTTP and SDK; an identical value changed nothing), `PUT registries`, a deploy commit of an app, three jobs, a webhook and a price sheet, a changed app through the leader, app stop, start, restart, rollback, set-max-runtime and clearing it, job trigger (two jobs), run cancel, job pause and resume, token create for admin, read, infrastructure and deploy, token revoke, machine invite for a worker and for a controller (both confirmed), machine label and its removal, retained volume disposal (202), and deletion of the webhook, price sheet, a job and a secret. Admin reads that changed nothing: deployment, preview, registry test, webhook test, usage costs, token list, backup (200, not kept), restore authority (200, not kept), metrics push (200).
- Enrollment on this build, from the same fixture: m1, m2 and m4 are active controllers and m3 an active worker (the join tokens were used by `nca join` in `live.sh enroll`).
- Infrastructure key: issued a worker invite (201) and confirmed it (200, active); read cluster status and resources, machines, one machine and volumes (200 each); drained the worker m3 (202, polled to `completed`) and removed it (200, `removed: true`; `machine`, `machine_idle_episode`, `machine_overlay`, `removed_machine` and `event` changed). The worker was removed last, after every other helper had run.

## What was not exercised

- A real enrollment of a new machine with each join token through `POST /v3/join`: the fixture has four fixed machines and the check would need a fifth host with a signed certificate request. I observed that each join role passes its role check and no other, and the two roles' enrollments in the fixture.
- An allowed answer to a volume request (`volumes/{id}:done|failed`): it needs a pending request from a provider handler; allowed callers were exercised only on a request id that does not exist (404). The responder-attempt role is VRUN-004's.
- Admin drain and removal of a worker with effect: the fixture has one worker, and infrastructure removed it. Admin's drain (404 on a missing machine) and removal (`removed: false`) were checked as allowed no-ops. Admin deletion of an app and of a registry login succeeded in the cleanups of the helpers but their state change was not compared.
- A voting controller outside the serving group (a relay) does not exist in this fixture: all three controllers are voters, and "follower" means a voter other than the leader (m1).
- `GET /v3/events` through the SDK (`Cluster.watch` never ends); it was exercised over HTTP and the CLI.
- Admin's successful effective writes through the CLI: the CLI was used with admin for reads and for writes against missing items; the effective admin writes above were made over HTTP and through the SDK.

## Commands

```bash
export NCA_BIN=$HOME/nca120p/bin/nca-1.2.0 LIVE_PREFIX=nca-p005 LIVE_SUBNET_PREFIX=172.31.202 LIVE_WORK=/tmp/nca-p005
bash docs/testing/1.2.0/daemon/helpers/shared/live.sh prepare && bash docs/testing/1.2.0/daemon/helpers/shared/live.sh enroll
suite=docs/testing/1.2.0/daemon
export PYTHONPATH=$PWD/sdk/python/src:$PWD/$suite/helpers/coordination:$PWD/$suite/helpers/coordination/VDEP-005
h=$suite/helpers/coordination/VDEP-005
python3 $h/run_with_prefix.py protected.py
python3 $h/run_with_prefix.py worker.py
python3 $h/run_with_prefix.py scoped_replay.py --patched-sha256 1170c46df4c6724979154f4522f9a6384de7c53dc5f516784ac677060cb84153 --replace-with $NCA_BIN
python3 $h/run_with_prefix.py roles.py
python3 $h/matrix.py --seeds 20 --matrix route-matrix.csv      # 20 seeds, HTTP, SDK, CLI
python3 $h/worker_routes.py
python3 $h/controls.py                                          # last: it removes the worker
python3 $h/routes.py > route-table.json
```
