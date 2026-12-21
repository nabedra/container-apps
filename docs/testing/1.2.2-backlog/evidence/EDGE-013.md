# EDGE-013 Conflicting declarations refused

Second attempt, on binary `nca-dc345086`. The expectations of both attempts are in `helpers/EDGE-013/EXPECTATIONS.txt` (the second attempt's changes of the check are at its end, written before the run). In the product run 159 of 159 checks held; in the control run 64 of 159 failed, in the way the record names. Raw data of this attempt is in `evidence/assets/EDGE-013/rerun/{product,mutant}/`; the first attempt's data stays in `evidence/assets/EDGE-013/{product,mutant,diagnostic}/`.

## First attempt, on `nca-2d68f36e` (history)

152 of 159 expectations held and 7 failed. All 24 refused calls had the stated status, code and unchanged state, the 4 neighbours were accepted, the control failed in the stated way (65 of 159). The 7 failures: 6 in C1 and C1b, where the message `route a1.test/ is declared twice in this app` (path `routes[1]`) carried no position of the first entry; 1 in N3, where the check expected `max_cpu` to read back `0.25` and it read back `null`. The messages of C5 and C6 named the other field `cpu` / `memory` (the 1.1 names), which the first check accepted. The product was then changed (#445: the duplicate route message names both positions; the `max_cpu` and `max_memory` messages name `reserved_cpu` and `reserved_memory`), and the check was changed only as listed in `EXPECTATIONS.txt` (N3 read-back is `null` or `0.25`; C5 and C6 require the 1.2 field names; C1 and C1b read the message alone for both positions).

## Binaries and cluster

| Run | Binary | sha256 |
|---|---|---|
| Product | `~/nca123/rel/nca-dc345086`, `nca 1.2.2`, release build of commit `dc345086`. `git diff dc345086 -- daemon sdk aws-handler` of the clone is empty after the runs. | `473f6b1c51507930ebfe75361f391fdac5d067e9aadc7c7d297a1dfb2525be99` |
| Control | `~/nca123/rel/mut-EDGE-013`, debug build of `dc345086` plus `helpers/EDGE-013/later-route-wins.patch` (3 hunks in 2 files; the hunk in `v2/validate/app.rs` was rewritten for the new duplicate-route code) | `be8e8c5c791adf5d07d100119a5a2ae2e01ea138ade0500396579e823d1ae233` |

Each run: a fresh cluster of the live fixture on subnet `172.31.237` (no network of that subnet and no container with the prefix `nca-bl-edge013` before), 4 systemd machine containers each with its own Docker: controllers `m1` (`.11`, ingress, the leader, id `...01`), `m2` (`.12`, ingress), `m4` (`.14`), worker `m3` (`.13`). `GET /v3/cluster/status` read 3 voters (`...01`, `...02`, `...04`) and `quorum_available` true in both runs. The proxy of an ingress machine is Caddy 2.10.2 in the container `nca-caddy` of that machine. Host: Docker 29.1.3, Python 3.14.4. Every request is a raw `POST /v3/deploy` over TLS to `https://<controller>:7400` with the admin key and the cluster CA as trust anchor (the key is never printed or stored). Clone head: merge of `origin/backlog/1.2.2` (`dc345086`) into `bl/EDGE-013`.

Load average (`uptime`, start and end of the check): product run 10.76 to 11.95 (21:55:00 to 21:56:57 by the host clock; the check took 117 s); control run 21.04 to 35.33 (22:01:50 to 22:04:06). About ten other clusters shared the host; the load of the host is stored beside every call in `raw.json` and `answers.tsv`. No time bound is asserted by this record.

## Reading of the record

- "Simulated cluster, 3 voters, with a fake ingress proxy" is run on the live cluster (INPROCESS rule): 3 controllers, the proxy is the real Caddy of m1 and m2. Its "loaded config" is the answer of `GET 127.0.0.1:2019/config/` of the Caddy admin address, read inside the machine, compared by sha256 of the bytes together with `caddy_config_last_reload_success_timestamp_seconds` of its `/metrics`. Nothing in the reading tables covers this.
- Reading table: `cpu` is `reserved_cpu`, `memory` is `reserved_memory`, a `PodSpec` is flat in `App`, `cluster.deploy(a, b)` is one `POST /v3/deploy` with 2 resources. The 1.1 path `routes[i].domain` is `resources[n].routes[i].domain` on 1.2.2 (the daemon puts the position of the resource in front); the check judges the path by its end. No table covers that.
- The SDK checks `max_cpu`/`max_memory` itself before it sends, so the cases are plain dicts sent raw; legal declarations were built with `App.to_dict()`.
- "Through each of the 3 controllers": each conflict case was sent three times, once through each controller, starting with a different one for each case. No seed: the record names no random choice.
- `docs/api/v3.md`: "Each missing or null maximum uses that resource's reservation", so `max_cpu` equal to `reserved_cpu` is accepted and read back as `null`. The record's sentence is acceptance.
- "The message names both conflicting entries" is judged as fixed before the run: C1 and C1b, the message holds `routes[0]` and `routes[1]`; C2 and C3, the message holds the owner app and the route; C5 and C6, the message and path hold `max_cpu` and `reserved_cpu` (`max_memory` and `reserved_memory`). The daemon puts the path in front of the message (`resources[0].routes[1]: ...`), so `routes[1]` is also in that prefix; `routes[0]` is only in the sentence of the message itself.
- Nothing in this record is about `usage.query`, `usage.costs`, prices or price sheets.

## What was run

Baseline: app `owner` (busybox `httpd -f -p 8080`, scale 1, route `a.test/`, `https=false`) committed through m1, pod ready, `a.test` in the proxy config of m1 and m2, no new event for 30 s, then 3 idle reads of the whole snapshot 4 s apart. Before and after every call the check reads, on each of m1, m2 and m4: `GET /v3/cluster/status` (revision, `app_count`, `pod_count`); the lists `/v3/apps`, `/v3/jobs`, `/v3/webhooks`, `/v3/volumes`, `/v3/secrets`, `/v3/certificates`, `/v3/apps/owner/pods`, `/v3/events` (all pages), `/v3/prices` and `/v3/machine-scale`, compared member by member (the measured `cpu_usage` and `memory_usage` of a pod are dropped); the state database of the controller (`sqlite3 -readonly state.db`, tables `resource`, `app_decl`, `deployment`, `revision_v2`, `event`, row count and sha256 of the sorted rows); and on m1 and m2 the proxy config and its reload timestamp. After a refused call `GET /v3/apps/<id>` of each app of the case is read on all three controllers. Idle drift between the 3 idle reads: none in any list, table or proxy config (the Raft applied index of every controller stayed 53).

Corpus (8 cases, 24 calls, all apps `scale` 0), the answer was the same on m1, m2 and m4 for every case:

| Case | Declares | Answer |
|---|---|---|
| C1 | one app, `a1.test/` twice | 400 `invalid`, path `resources[0].routes[1]`, message `route a1.test/ is declared twice: routes[0] and routes[1]` |
| C1b | one app, `"x1.test"` (string form) and `{x1.test, /, https:false}` | 400 `invalid`, path `resources[0].routes[1]`, message `route x1.test/ is declared twice: routes[0] and routes[1]` |
| C2 | one call, apps `c2a` and `c2b`, both `c2.test/` | 409 `conflict`, path `resources[1].routes[0]`, message `route c2.test/ is owned by app "c2a"` |
| C3 | app `c3`, `a.test/` (owned by `owner`) | 409 `conflict`, path `resources[0].routes[0]`, message `route a.test/ is owned by app "owner"` |
| C4 | app `c4`, route `A.test` (`a.test` is owned) | 400 `invalid`, path `resources[0].routes[0].domain`, message `domain "A.test" must be lowercase` |
| C4b | app `c4b`, route `Zz.example` (no lowercase twin) | 400 `invalid`, path `resources[0].routes[0].domain`, message `domain "Zz.example" must be lowercase` |
| C5 | `reserved_cpu` 0.5, `max_cpu` 0.25 | 400 `invalid`, path `resources[0].max_cpu`, message `must be at least reserved_cpu (0.5); omit it to make reserved_cpu the hard cap` |
| C6 | `reserved_memory` 64Mi, `max_memory` 32Mi | 400 `invalid`, path `resources[0].max_memory`, message `must be at least reserved_memory (64Mi); omit it to make reserved_memory the hard cap` |

Legal neighbours, then: N1 `n1` with `a.test/api` (through m1), N2 `n2` with `b.test/` (through m2), N3 `n3` with `reserved_cpu` 0.25 and `max_cpu` 0.25 (through m4), N4 `owner` redeployed with the same route and `env V=2` (through m1).

## Sentences of the record

Observed true unless stated. Numbers are from `rerun/product/` (`check.log`, `raw.json`, `answers.tsv`).

1. Two routes claiming the same domain and path within one app are refused `invalid` and commit nothing: C1 and C1b, 6 of 6 calls 400 `invalid`, path ending `routes[1]`, 6 of 6 comparisons with 0 differences, `GET /v3/apps/c1` and `/c1b` 404 `not_found` on all three controllers (6 of 6).
2. The same across two apps of one `cluster.deploy` call, `conflict`: C2, 3 of 3 calls 409 `conflict`, path `resources[1].routes[0]` (the entry of the second app of the batch), message names `c2a` and `c2.test/`.
3. Against a route another app has committed, `conflict`, naming the other app: C3, 3 of 3 calls 409 `conflict`, message names `"owner"` and `a.test/`. N4 shows the redeploy of the owner's own route is not a conflict: 200, revision +1 on all three controllers, route `a.test/` listed on all three.
4. `max_cpu` below `cpu` and `max_memory` below `memory` are refused `invalid`: C5 and C6, 6 of 6 calls 400 `invalid` at `max_cpu` and `max_memory`.
5. The message names both conflicting entries (for the numeric conflicts, both fields): C1 and C1b 6 of 6 messages hold `routes[0]` and `routes[1]`; C2 and C3 6 of 6 hold the owner app and the route; C5 and C6 6 of 6 hold `max_cpu` and `reserved_cpu` (`max_memory` and `reserved_memory`). The check "the text names both entries" held in 24 of 24 calls. The first attempt's 6 failures there are fixed in the product.
6. A capitalised route domain is refused `invalid` at `routes[i].domain` with `must be lowercase`, whether or not another route owns the lowercase name, never `conflict`: C4 (twin owned) and C4b (no twin), 6 of 6 calls 400 `invalid`, path ending `routes[0].domain`, code `conflict` in 0 of 6.
7. Routes on the same domain with different paths, the same path on different domains, and `max_cpu` equal to `cpu` are accepted: N1, N2, N3 each answered 200 and the revision rose by exactly 1 on all three controllers (after the corpus 1; after N1 2, N2 3, N3 4, N4 5, each read on m1, m2 and m4); N1 and N2 are listed with the declared route on all three controllers; N3 is listed with `reserved_cpu` 0.25 on all three. N3 `max_cpu` read back as `null` on m1, m2 and m4 (3 of 3), not `0.25`: the documented answer for a maximum equal to the reservation.
8. The ingress proxy's configuration is not changed by a refused deployment: after each of the 24 refused calls the sha256 of the Caddy config and the reload timestamp of m1 and of m2 were equal to those before the call (24 of 24). The instrument sees change: after N1 the config of both ingress machines changed and holds `^/api`, after N2 it changed again and holds `b.test`; N3 and N4 changed it on neither machine (8 s after each), `a.test` still in both after N4.

Pass criteria:

- Corpus of at least 6 conflict cases refused with the stated code naming both entries: 8 cases, 24 of 24 calls with the stated status and code, 24 of 24 with the names, the path suffix and (C2) the position of the refused resource in the path (3 of 3).
- Cluster revision, every list result and the proxy's loaded config unchanged: for each of the 24 calls the comparison on all three controllers found 0 differences (cluster status, 10 lists, 5 stored tables on m1, m2, m4; proxy config and reload timestamp on m1 and m2); the three controllers gave the same answer to each case (8 of 8); after the corpus the stored tables, lists and status of the three controllers were equal and the revision (1) and `app_count` (1) equalled those before the corpus.
- 3 legal neighbours accepted (and the fourth, N4): 4 of 4 answered 200.
- Negative control: below.

## Negative control

`later-route-wins.patch` makes three places accept a duplicate route and keep the later declaration: the duplicate inside one app (`daemon/src/v2/validate/app.rs`, near line 109, the refusal is replaced by dropping the earlier declaration), the duplicate inside one batch (`daemon/src/state/deploy.rs:1004-1013`, the later app claims the pair) and the pair owned by a committed app (`deploy.rs:1033-1038`, the owner search never finds an owner). The same `run.sh` and `check.py` on a fresh cluster of the mutant, run once:

- C1, C1b, C2 and C3: 12 of 12 calls were answered 200 (the first of each case committed, the other two were `unchanged`); the revision went from 1 to 5, `app_count` from 1 to 6 (`owner`, `c1`, `c1b`, `c2a`, `c2b`, `c3`) on all three controllers.
- C4, C4b, C5 and C6 (not about route uniqueness): 12 of 12 calls still refused as in the product.
- The check exits 1 with 64 of 159 failed: for each of the 12 route calls the stated code, path, names, no-change and no-app checks (5 each, 6 for C2 which also has the resource-position check, 63 in all) plus `after the corpus the cluster revision equals the one before the corpus` (5 against 1). The N3 read-back check passes in the control as in the product. Lines in `rerun/mutant/check.log`, for example `FAIL C3 via m1: refused with status 409 and code conflict`.
- The control is a debug build, the product a release build of the same source; the host load was 21 to 35 against 11 to 12.

The check that fails in the control is the one the product passes (refusal with the stated code, names and no change of state).

## Observation outside the checks: refused conflicts and the Raft entry

`check.py` also read the applied Raft index (`applied.log_idx` of `state.db`) and does not judge it. Product run: 53 on all three controllers in the three idle reads, 67 after the corpus. The first attempt's diagnostic (`assets/EDGE-013/diagnostic/`, on `2d68f36e`) found that a `conflict` refusal (decided when the command is applied, `daemon/src/state/deploy.rs:998-1039` at `dc345086`) is a replicated entry that leaves an idempotency record while an `invalid` refusal made before the proposal leaves none, and that the index also moves on its own. This attempt did not repeat the diagnostic and does not attribute the 14 steps of this run. The cluster revision, the app, route, deployment, revision and event tables and all lists did not change. Whether "commits nothing" also covers that entry is not decided here.

## Reruns

None. The product run, the build of the control and the control run each ran once.

## Not observed or not as asked

- A route twice in one app is refused by the daemon's own validation before state is read; the record's other scopes need the state.
- Only routes of `apps` were tested (jobs have none). `https` was `false` on all routes except the string form of C1b. Wildcards, `https="internal"`, paths that differ only by case and a swap in one call where the owner of a pair is changed in the same batch were not tried.
- Only the daemon's answers to `POST /v3/deploy` were judged. `dry_run=true`, the CLI (`nca deploy -f`) and the SDK were not used for these cases.
- The proxy config was read on the two ingress machines only and as a whole file: it holds more than routes.
- Of the stored state, 5 tables of `state.db` were compared, not every table; the lists compared were those named above, not `machines`, `tokens` or usage.
- No concurrent requests, no deploy racing a refused one.
- The "fake proxy" of the record is the real Caddy and the "simulated cluster" is the live one.
- The Raft index and idempotency record of a refused `conflict` (above) was not re-measured on `dc345086`.

## Defects found

None that fails a sentence of the record. The two remarks of the first attempt are closed at `dc345086`: `daemon/src/v2/validate/app.rs:109-120` names both positions of a duplicate route and `daemon/src/v2/validate/mod.rs:202-225` names `reserved_cpu` and `reserved_memory`. Open remark: the `conflict` refusals decide at apply time (`daemon/src/state/deploy.rs:998-1039`) and leave a Raft entry, see above.

## Rerun the check

    export LIVE_PREFIX=nca-bl-edge013 LIVE_SUBNET_PREFIX=172.31.237 LIVE_CLONE=t5
    bash docs/testing/1.2.2-backlog/helpers/EDGE-013/run.sh product OUT_DIR     # NCA_BIN defaults to rel/nca-dc345086; exits 0 when every check holds
    ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-013/later-route-wins.patch ~/nca123/rel/mut-EDGE-013 dc345086
    bash docs/testing/1.2.2-backlog/helpers/EDGE-013/run.sh mutant OUT_DIR2

Files: `helpers/EDGE-013/` (`EXPECTATIONS.txt`, `check.py`, `run.sh`, `later-route-wins.patch`, `raftindex.py`), `evidence/assets/EDGE-013/rerun/{product,mutant}/` (`raw.json` with every call, status, body head, load and snapshot values, `check.log`, `answers.tsv`, `env.txt`, `bringup.log`).

## Verdict

PASS on the second attempt. The first attempt, on `nca-2d68f36e`, held every refusal, code and unchanged state and failed one sentence: for a route declared twice in one app the message named the route once and gave the position of the second entry only (6 of 6 calls). #445 changed the message, and the messages of `max_cpu` and `max_memory` now name `reserved_cpu` and `reserved_memory`.

On `nca-dc345086`, on a live cluster of three voters with its real ingress proxy, in place of the simulated one: 159 of 159 expectations. The 8 conflict cases were refused in 24 of 24 calls through the three controllers with the stated code: `invalid` for the route twice in one app, for a domain with capital letters (`must be lowercase` at `routes[0].domain`, never `conflict`, with and without the lowercase name owned) and for `max_cpu` and `max_memory` below the reservation; `conflict` for the same route in two apps of one call and against a committed route, naming the other app. Every message names both entries: `route a1.test/ is declared twice: routes[0] and routes[1]`, the owner and the route, `max_cpu` and `reserved_cpu`. After each refused call the revision, 10 lists, 5 stored tables and the proxy's loaded configuration on both ingress machines were unchanged, and the proxy's configuration did change after the accepted neighbours. `a.test/api` beside `a.test/`, `b.test/` beside `a.test/`, `max_cpu` equal to the reservation and the owner's redeploy of its own route were accepted. The control where the later route wins accepts the three route cases in 12 of 12 calls and fails 64 expectations.

Changes of the check for the second attempt, written down before the run: both positions must be in the message; the other field is looked for under its 1.2 name; a `max_cpu` equal to the reservation may read back as `null`, which is what `docs/api/v3.md` says and what was seen.

Seen and not judged: a `conflict` refusal is decided when the entry is applied, so it leaves an entry in the log and a stored answer for the key.
