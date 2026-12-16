# PYSEC-010: keys of lesser scope cannot do what their scope forbids

Python SDK 1.2.2 (admin API v3), `sdk/python/src` of branch `bl/PYSEC-010`, run from commit `3430cb8249b8d7deeb4b787d8b07966e221659bc` (the helpers, assets and this note are committed on top; no product file changed, `git status --short sdk daemon` printed nothing after the runs). sha256 over the relative names and bytes of all `*.py` of `sdk/python/src/nabedra_container_apps`: `e5917c38d2c9e3fc2ae518650a86f9effea368f5fa07f3a6d56da16eb32787db` (this SDK differs from the tree of `99c364ed` in `_transport.py` and `errors.py` only, which are merged SDK fixes). Daemon: `~/nca123/rel/nca-99c364ed`, sha256 `92e7d313cb29297ff31ef4b423386cbb0046036c029cef405fe4ca75c5f4f6e9`, `nca 1.2.2` on all five machines. Host Python 3.14.4, OpenSSL 3.5.5, Docker 29.1.3, kernel 6.18.58.1-microsoft-standard-WSL2. The SDK runs on the WSL host against m2 (`https://172.31.251.12:7400`).

Rerun: `bash docs/testing/1.2.2-backlog/helpers/PYSEC-010/run.sh product OUT_DIR` (about 7 minutes, builds and removes its own fleet, prefix `nca-bl-pysec010`, subnet `172.31.251`), `run.sh control OUT_DIR` (the record's control, about 3 minutes), `run.sh mutant OUT_DIR` (an extra control, below). Assets in `assets/PYSEC-010/`: `product/` (the recorded run: `run.log`, `matrix.tsv` with one line per call, `audit.tsv`, `join.json`, `snapshots.json.gz`, `summary.json`, `env.txt`), `control/`, `mutant/` and `mutant-sdk.diff`, and the runs that did not count: `aborted-setup/`, `trial/`, `trial-2/` (see Reruns).

Reading table: `apps.deploy`, `crons.deploy`, `webhooks.deploy` and `prices.deploy` are `cluster.deploy(...)`; `crons` and its runs are `jobs`; `volumes.status` is `volumes.get`; the volume answers are `volumes.done` and `volumes.failed`. What the table does not say is in `helpers/PYSEC-010/expectations.md` ("Reading of the record"): `registries.*` and `secrets.rotate` do not exist in 1.2.2 and are not tested; `connections` writes are `deploy(connects_to=...)`; `tokens.create` with join scopes is `machines.invite`. The `deploy` scope of 1.2 is added to the three of the record.

## What was written before the run

`helpers/PYSEC-010/matrix.py` holds the matrix (generated as `expectations-matrix.md`) and `expectations.md` the expectations E1 to E7, committed before the first run (commit `0e513784`). The matrix has 79 rows over 67 SDK methods. A row is: method, path, expected outcome for `read`, `infrastructure`, `deploy` and `admin`, the line of `docs/api/v3.md` (or `v2.md`) that says it, and the gate line of `daemon/src/api/v2/mod.rs` that decides it. Cells: `read` 37 permitted and 42 refused; `infrastructure` 15 and 64; `deploy` 6 and 73; `admin` 77 permitted and 2 not run (drain and removal of a voter). Every refused call names a target that exists (a scope is checked before the body, but a refusal for another reason would prove nothing); every permitted call has valid arguments. The permitted destructive calls come last: removals, then drain and removal of a spare worker (m3 for `infrastructure`, m5 for `admin`), then the volume answers.

Where the record and v3.md differ (six points, quoted in `expectations.md`): the matrix takes v3.md where 1.2 changed it on purpose. Examples: a `read` key may also list and get certificates and read the machine scale (v3.md lines 66, 69, 70), an `infrastructure` key also reads `machines.metrics`, `pods`, `drain_status`, `cluster.status`, `cluster.resources` and `machine_scale.get`, and the record's raw-bearer sentence "unauthenticated or forbidden" is taken in its wider form (v2.md line 163 says 403 only).

## Setup

5 machines from the fixture (`fleet.sh up`): controllers m1, m2, m4 (`voters 3 machines 5 quorum True`), workers m3 and m5. Workloads are pinned to the controllers by a label (`requires`), so both workers are spare and empty. Fixtures: 6 apps (one with 4 shared volumes whose `volume.create` requests stay open: the targets of the volume answers; one local volume retained after its app was removed, the target of `volumes.remove`), 4 jobs, a webhook, a price sheet, `MachineScale(min=0, max=4)`, 3 secrets, 2 certificates, keys `read`, `infrastructure`, `deploy` (workloads `app/web`, `job/job`) and `admin`, a `victim` token, and two join tokens from `machines.invite` (worker and controller). Counting: the SDK process wraps `ssl.SSLSocket.send`, and a send that starts with an HTTP method is one request line written below the SDK (the method of PYSEC-009); the process also counts `socket.connect`, `create_connection` and `getaddrinfo`.

## Observations, recorded run (`assets/PYSEC-010/product/`, exit 0)

`uptime` at the start 19:18:09, load average 35.01 32.08 22.30; at the end 19:25:16, 2.58 12.81 16.99. No bound depends on time. 314 calls, 48 checks, 0 failed (`summary.json`).

1. Refused calls: 179 of 179 were refused as expected (`read` 42, `deploy` 73, `infrastructure` 64). Each raised exactly `ForbiddenError` (`type(e) is ForbiddenError`), `code` `forbidden`, `status` 403, a `request_id` of the form `req_` and 32 hex digits (179 distinct ids), and the SDK wrote exactly 1 request line (the row's method and path), so no retry. Each took at most 0.01 s. Example (`matrix.tsv`): `forbidden: scope read cannot call POST /v3/deploy`.
2. The count works: the first call of each key (a permitted one) wrote `GET /v3/info` and its own request, 2 lines, for all 4 keys; the refused calls after it wrote 1 line each.
3. Permitted calls: 135 of 135 succeeded (`read` 37, `deploy` 6, `infrastructure` 15, `admin` 77). Every method the record names for the `infrastructure` key succeeded: `machines.list` and `get`, `volumes.list` and `get`, `volumes.done` and `failed`, `machines.invite(role="worker")`, `drain` and `remove` of the worker m3. Every one it names as refused was refused: `apps.deploy` (the 9 `cluster.deploy` rows), `secrets.list` and `get`, `machines.invite(role="controller")`, `machines.remove` of a voter. With a `read` key every state-changing method, and `tokens.list`, raised `ForbiddenError`. The effects were real: after the `infrastructure` key m3 was gone from `machines.list()` (4 machines left), volume request a was `available` and request b `failed`; after the `admin` key m5 was gone (3 left), c `available`, d `failed`. `volumes.remove` was refused 0 times with 409.
4. Snapshots: around the refused calls of each of `read`, `deploy` and `infrastructure`, `apps.list()`, `secrets.list()`, `tokens.list()`, `machines.list()` and `status().revision` were byte-identical before and after (5 of 5 for each key; 5 apps, 3 secrets, 11 tokens, 5 machines; revision 4 for `read` and `deploy`, 6 for `infrastructure`). The extras (jobs, volumes, webhooks, certificates, price sheet, machine scale) were identical too, 6 of 6 for each.
5. Join tokens as `api_key` (2 values, `join-as-worker` and `join-as-controller`): `Cluster(endpoint, api_key=value)` raised exactly `ValidationError` from the constructor (`api_key is not a valid nca_v1 key: it must have exactly three parts separated by '.'`); during it the SDK wrote 0 request lines and the process made 0 `connect`, 0 `create_connection`, 0 `getaddrinfo`; the value is in none of the 10 texts checked (`str`, `repr`, `args`, `message`, `path`, the traceback, `__cause__`, `__context__`, and any 16-character window of the payload).
6. Join tokens as a raw bearer (a raw HTTPS client with the cluster's CA): 10 calls for each of the 2 values (`GET` info, status, apps, machines, secrets, tokens; `POST /v3/deploy`, `POST /v3/machines:invite`; `PUT /v3/secrets/...`; `DELETE /v3/apps/...`), 20 of 20 were answered `403 forbidden` with a request id and no echo of the value; 0 were `401 unauthenticated`. The record's "unauthenticated or forbidden" holds. Snapshots around the join phase identical (5 of 5), and both join tokens kept `uses_left` 1 and 1.
7. The daemon's view (supporting, not part of the criteria): `journalctl -u nca` of the 3 controllers, 169 lines `audit action="request.refused"`. None names the admin key. All 149 lines of the three lesser keys carry the request id of a `ForbiddenError` of that key, and the 20 other lines are the join tokens' raw answers (10 of 10 for each). The daemon writes a refusal of one actor and route once a minute, so lines plus `dropped=N` equal the calls: `read` 31 + 11 = 42, `deploy` 64 + 9 = 73, `infrastructure` 54 + 10 = 64.

## Negative control (`assets/PYSEC-010/control/`, exit 1)

Expected before the run: with the admin key in place of the `read` key, the refused calls return without `ForbiddenError` and the snapshots differ. Observed on a second, throw-away fleet (same setup), start 19:29:59 (load 5.37 8.57 14.12), end 19:32:02: `FAILED: 56 expectation(s) not met`. E1 `read`: 0 of 42 refused calls raised `ForbiddenError` (each: `want F got ok`, `no error was raised`); the 5 E3 comparisons (apps, secrets, tokens, machines, revision) all differ, because the admin calls changed the cluster. 7 permitted reads then failed with `NotFoundError` (E2: 30 of 37), because earlier admin calls of the same run had removed their targets (the price sheet, the webhook, the certificate, the machine scale, a machine); that is a consequence of the control and not a finding. So the expectations do fail when the scope does not refuse.

## Extra control: an SDK that maps `forbidden` to another class (`assets/PYSEC-010/mutant/`, exit 1)

Not asked by the record. `mutant.sh make` copies the SDK (`cp -rL`) to `~/nca123/rel/mut-PYSEC-010` and changes `"forbidden": ForbiddenError` to `"forbidden": AuthenticationError` in `errors.py` (`mutant-sdk.diff`), then the `read` column runs with the real `read` key against the same daemon. Expected: the 42 refused rows fail the exact-class check, the permitted rows and the snapshots pass. Observed (start 19:36:02, load 15.09 8.91 12.11, end 19:38:23): `FAILED: 43 expectation(s) not met`: 42 refused rows (`want F got AuthenticationError`, 1 request each, the daemon's message still says `forbidden: scope read cannot call ...`) plus E1 `0 of 42`; the 37 permitted calls passed and the 5 snapshots were identical (the daemon still refused). So the exact-class check sees a wrong class, and the daemon-side refusal alone does not satisfy it. The copy was removed afterwards.

## Reruns

Four fleets were built before the recorded one, and each ended or failed for a fault of my harness and none of the product (details in `expectations.md`, "Corrections"): (1) and (2) ended in setup (`assets/PYSEC-010/aborted-setup/`): the voter count was read as 2 before the third controller was promoted, and the volume handler job was given `requires`, which controller jobs do not accept. (3) `trial/` ran through with 3 failures: the row `deploy[app connects_to]` had a target without a port (so its refusals for the lesser keys proved nothing: invalid arguments), E7b did not account for the join tokens' lines (149 of 169), and the controller drain and remove rows were not ordered with the other drain rows. (4) `trial-2/`: 313 of 314 calls as expected, but one admin cell failed because a later row redeclared `web2` without its port. Each fix was made in the harness, committed, and the run started again from the start. No expectation of the criteria was changed; E7 is supporting. The recorded run is the fifth fleet, from commit `3430cb82`. The control and the mutant ran once each.

## Not covered

- `registries.*` and `secrets.rotate` (removed in 1.2.2: v3.md line 95), `connections` (removed; read as `deploy(connects_to)`).
- The `nca` command line and the unix socket: the record is the SDK.
- The inner bearer of a join token: only the `ncaj_` value was sent.
- `certificates.add` with a password, `apps.rollback` with `if_version`, `Watch` iteration beyond the first event.
- The machine-scale floor (a floor that blocks a drain is `ConflictError`, not `ForbiddenError`).
- The 2 admin cells `machines.drain` and `machines.remove` of a controller (it would remove a voter); those two rows are refused for the 3 lesser keys.
- A custom role (v3.md line 176: refused on every route).
- The daemon's request count: the daemon logs no request line, so the count of 1 per refused call is the SDK-side count of request lines written below the SDK, not a count read by the daemon (item 7 gives only the refusals).
- The control and the mutant ran on one fleet each; a retry on a refused call could only happen if the SDK retried a 403, which the 179 counts of 1 line show it did not.

## Product defects

None found. Observation, not a defect: a join token sent as a raw bearer is answered `403 forbidden`, never `401`, for all 20 calls (v2.md line 163 says 403).

## Result

Every expectation held on the fifth fleet; the four before it ended for faults of the harness.

- 179 of 179 refused calls raised exactly `ForbiddenError` (`forbidden`, 403, a request id) after 1 request; 135 of 135 permitted calls succeeded; 79 rows over 67 methods for 4 scopes.
- The 5 snapshots (apps, secrets, tokens, machines, revision) are identical before and after the refused calls of all 3 lesser keys.
- A join token as `api_key` raises `ValidationError` from the constructor with 0 requests and no echo; as a raw bearer 20 of 20 calls were answered `403 forbidden`.
- The control with the admin key fails 56 expectations (0 of 42 refused); the extra control with a wrong error class fails 43.

## Verdict

PASS. 179 of 179 calls that a `read`, `deploy` or `infrastructure` key may not make raise exactly `ForbiddenError` with a request id, after one request, and leave the cluster unchanged. All 135 permitted calls succeed. A join token is refused as an `api_key` before any request, and as a raw bearer it is refused on 20 of 20 calls. With the admin key in place of the `read` key none of the 42 refusals happens, and the check fails.
