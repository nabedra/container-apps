# EDGE-013 Conflicting declarations refused

Observations of the first attempt on binary `nca-2d68f36e`. The expectations were written before the run (`helpers/EDGE-013/EXPECTATIONS.txt`); the text below keeps their wording. In the product run 152 of 159 checks held and 7 did not (6 about the text of the two route-in-one-app refusals, 1 about how one legal app is read back); every one is named below. The control run failed 65 of 159, in the way the record names.

## Binaries and cluster

| Run | Binary | sha256 |
|---|---|---|
| Product | `~/nca123/rel/nca-2d68f36e`, `nca 1.2.2`, release build of commit `2d68f36e`. `git diff 2d68f36e -- daemon sdk aws-handler` of the clone is empty after the runs. | `a7b7366b6a3b7314a9e78794d03f87f3df5cfaabcf2364b5fa4d8259e09d3d5c` |
| Control | `~/nca123/rel/mut-EDGE-013`, debug build of `2d68f36e` plus `helpers/EDGE-013/later-route-wins.patch` (3 hunks in 2 files) | `63aeda1faae1db7b1bfb5b4edf118f92b896ff2424225566ad9be97edb9df6dc` |

Each run: a fresh cluster of the live fixture on the Docker network `nca-bl-edge013-net`, subnet `172.31.237` (free before: no network of that subnet existed), 4 systemd machine containers of the same host, each with its own Docker: controllers `m1` (`.11`, ingress, **the leader**, id `...01`), `m2` (`.12`, ingress, follower), `m4` (`.14`, follower), worker `m3` (`.13`). `GET /v3/cluster/status` read 3 voters (`...01`, `...02`, `...04`) and `quorum_available` true. The proxy of an ingress machine is Caddy 2.10.2 in the container `nca-caddy` of that machine. Host: Docker 29.1.3, Python 3.14.4. Every request is a raw `POST /v3/deploy` over TLS to `https://<controller>:7400` with the admin key and only the cluster CA as trust anchor (the key is never printed or stored).

Load average (`uptime`, start of the machines' bring-up to the end of the check): product run 15.30 at the start of the check to 12.27 at its end (18:36:05 to 18:37:42 by the host clock; the check took 96.6 s); control run 11.93 to 7.32 (18:40:18 to 18:41:59). About ten other clusters shared the host. The load of the host is stored beside every call (`raw.json`, `answers.tsv`).

## Reading of the record

- "Simulated cluster, 3 voters, with a fake ingress proxy" is run on the live cluster (INPROCESS rule), which has the 3 controllers; the proxy is the real Caddy of m1 and m2. Its "loaded config" is the answer of `GET 127.0.0.1:2019/config/` of the Caddy admin address, read inside the machine, compared by sha256 of the bytes together with `caddy_config_last_reload_success_timestamp_seconds` of its `/metrics`. Nothing in the reading tables covers this.
- Reading table: `cpu` is `reserved_cpu`, `memory` is `reserved_memory`, a `PodSpec` is flat in `App`, `cluster.deploy(a, b)` is one `POST /v3/deploy` with 2 resources. The 1.1 path `routes[i].domain` is `resources[n].routes[i].domain` on 1.2.2 (`daemon/src/state/batch.rs:36-44` puts the position of the resource in front); the check judges the path by its end. No table covers that.
- The SDK checks `max_cpu`/`max_memory` itself before it sends (`sdk/python/src/nabedra_container_apps/specs.py:1483` and `:1489`), so the cases are plain dicts sent raw; legal declarations were built with `App.to_dict()`.
- "Through each of the 3 controllers": every conflict case was sent three times, once through each controller, starting with a different one for each case. No seed: the record names no random choice.
- Nothing in this record is about `usage.query`, `usage.costs`, prices or price sheets; nothing was left out for release 1.2.3.

## What was run

Baseline: app `owner` (busybox `httpd -f -p 8080`, scale 1, route `a.test/`, `https=false`) committed through m1, pod ready, `a.test` in the proxy config of m1 and m2, no new event for 30 s, then 3 idle reads of the whole snapshot 4 s apart. Before every call and after every call the check reads, on each of m1, m2 and m4: `GET /v3/cluster/status` (revision, `app_count`, `pod_count`); the lists `/v3/apps`, `/v3/jobs`, `/v3/webhooks`, `/v3/volumes`, `/v3/secrets`, `/v3/certificates`, `/v3/apps/owner/pods`, `/v3/events` (all pages), `/v3/prices` and `/v3/machine-scale` (both 404 `not_found`), compared member by member; the state database of the controller (`sqlite3 -readonly state.db`, tables `resource`, `app_decl`, `deployment`, `revision_v2`, `event`, row count and sha256 of the sorted rows); and on m1 and m2 the proxy config. After a refused call `GET /v3/apps/<id>` of each app of the case is read on all three controllers. Idle drift between the 3 idle reads: none in any list, table or proxy config (the Raft applied index of every controller stayed 56). One snapshot of all of this takes about 0.7 s.

Corpus (8 cases, 24 calls, all apps `scale` 0):

| Case | Declares | Answer, same on m1, m2 and m4 |
|---|---|---|
| C1 | one app, `a1.test/` twice | 400 `invalid`, path `resources[0].routes[1]`, message `route a1.test/ is declared twice in this app` |
| C1b | one app, `"x1.test"` (string form) and `{x1.test, /, https:false}` | 400 `invalid`, path `resources[0].routes[1]`, message `route x1.test/ is declared twice in this app` |
| C2 | one call, apps `c2a` and `c2b`, both `c2.test/` | 409 `conflict`, path `resources[1].routes[0]`, message `route c2.test/ is owned by app "c2a"` |
| C3 | app `c3`, `a.test/` (owned by `owner`) | 409 `conflict`, path `resources[0].routes[0]`, message `route a.test/ is owned by app "owner"` |
| C4 | app `c4`, route `A.test` (`a.test` is owned) | 400 `invalid`, path `resources[0].routes[0].domain`, message `domain "A.test" must be lowercase` |
| C4b | app `c4b`, route `Zz.example` (no lowercase twin) | 400 `invalid`, path `resources[0].routes[0].domain`, message `domain "Zz.example" must be lowercase` |
| C5 | `reserved_cpu` 0.5, `max_cpu` 0.25 | 400 `invalid`, path `resources[0].max_cpu`, message `must be at least cpu (0.5); omit it to make cpu the hard cap` |
| C6 | `reserved_memory` 64Mi, `max_memory` 32Mi | 400 `invalid`, path `resources[0].max_memory`, message `must be at least memory (64Mi); omit it to make memory the hard cap` |

Legal neighbours, then: N1 `n1` with `a.test/api` (through m1), N2 `n2` with `b.test/` (through m2), N3 `n3` with `reserved_cpu` 0.25 and `max_cpu` 0.25 (through m4), N4 `owner` redeployed with the same route and `env V=2` (through m1).

## Sentences of the record

1. A deployment is refused and commits nothing when two routes in one app claim the same domain and path (`invalid`): C1 and C1b, 6 of 6 calls refused 400 `invalid`, the 6 comparisons show no change (below).
2. Across two apps of one `cluster.deploy` call (`conflict`, naming the other app): C2, 3 of 3 calls 409 `conflict`; the message names `c2a`, the app of the batch that owns the pair, and `c2.test/`; the path names the refused entry (`resources[1].routes[0]`, the route of `c2b`).
3. Against a route another app has committed (`conflict`, naming the other app): C3, 3 of 3 calls 409 `conflict`, message names `"owner"` and `a.test/`, path `resources[0].routes[0]`.
4. An app that redeploys its own route is not in conflict: N4, 200 on m1, revision +1 on all three controllers, route `a.test/` still listed for `owner` on all three, `a.test` still in the proxy config of m1 and m2 (config unchanged by the env change).
5. `max_cpu` below `cpu`, `max_memory` below `memory`: C5 and C6, 6 of 6 calls 400 `invalid` at `max_cpu` and `max_memory`.
6. The message names both conflicting entries (for the numeric conflicts, both fields). Observed as follows, judged as fixed before the run (both positions for a route twice in one app; the owner app and the route for a cross-app case; both field names for the numeric cases):
   - C2 and C3: true, 6 of 6 calls (owner app and route in the message, the refused entry in the path).
   - C1 and C1b: observed false, 6 of 6 calls. The message names the route once, says it is declared twice and the path gives the position of the second entry (`routes[1]`); the position of the first (`routes[0]`) is in neither. The domain and path are named.
   - C5 and C6: the message and path name `max_cpu` and `cpu` (C5), `max_memory` and `memory` (C6), the 1.1 spelling of the other field; `reserved_cpu` and `reserved_memory` do not appear in the text, the path is renamed to the 1.2 name only for the field that was refused (`daemon/src/state/batch.rs:36-44`). Counted as naming both fields under the expectation, with the spelling reported.
7. A route domain written with capital letters is refused `invalid` at `routes[i].domain` (`must be lowercase`), whether or not another route owns the lowercase name, never a `conflict`: C4 (twin owned) and C4b (no twin), 6 of 6 calls 400 `invalid`, path ending `routes[0].domain`, message `... must be lowercase`, code never `conflict`.
8. Routes on the same domain with different paths, the same path on different domains, `max_cpu` equal to `cpu` are accepted: N1, N2, N3 each answered 200, revision +1 on all three controllers (before 1, 2, 3 for N1, N2, N3; after the corpus the revision was still 1 as before it), N1 and N2 listed with the declared route on all three controllers. N3 was accepted and listed with `reserved_cpu` 0.25, but its `max_cpu` reads back `null` on all three controllers (a maximum equal to the reservation is stored as the absent one, `docs/api/v3.md`: "Each missing or null maximum uses that resource's reservation"); the check as written expected `0.25` and that one check failed (an expectation about the read-back form, not about acceptance).
9. The ingress proxy's configuration is not changed by a refused deployment: after each of the 24 refused calls the sha256 of the Caddy config and the reload timestamp of m1 and of m2 were equal to those before the call (24 of 24). The instrument sees change: after N1 the config of both ingress machines changed and holds `^/api`; after N2 it changed again and holds `b.test` (seen 0.3 s and 2.4 s after the answer). N3 and N4 changed it on neither machine (8 s after each).

Pass criteria:

- Corpus of at least 6 conflict cases (the three route scopes, the upper case domain, `max_cpu`, `max_memory`) refused with the stated code naming both entries: 8 cases, 24 of 24 calls refused with the stated status and code; the "names both entries" part is true for C2, C3, C4, C4b, C5 and C6 (18 calls) and false for C1 and C1b (6 calls), as in item 6.
- Cluster revision, every list result and the proxy's loaded config unchanged: for each of the 24 calls the comparison on all three controllers found 0 differences (cluster status, 10 lists, 5 stored tables each on m1, m2, m4; proxy config and reload timestamp on m1 and m2); `GET /v3/apps/<id>` of each app of the case was 404 `not_found` on all three controllers in 24 of 24 calls; the three controllers gave the same answer to each case (8 of 8). After the corpus the stored tables, lists and status of m1, m2 and m4 were equal to each other and the revision equalled the one before (1 and 1). All details are in `assets/EDGE-013/product/`.
- 3 legal neighbours accepted: true (N1, N2, N3 and the fourth, N4), with the N3 read-back remark in item 8.
- Negative control: below.

## Observation outside the checks: refused conflicts leave a Raft entry

`check.py` also read the applied Raft index of `state.db` (`applied.log_idx`) and did not judge it. It stood at 56 on all three controllers during the idle reads and at 62 after the corpus. A diagnostic run on a fresh cluster of the same binary (`helpers/EDGE-013/raftindex.py`, output in `assets/EDGE-013/diagnostic/`) sampled it every 5 s while idle (it moved 52, 52, 53, 55 on its own, then stood at 55 for 35 s) and around single calls through m2: each of 3 calls of C3 (409 `conflict`) raised the index on all three controllers by exactly 1 (55 to 56, 57, 58) and the number of rows of the `idempotency` table on m1 by 1 (7 to 10); each of 3 calls of C5 (400 `invalid`) changed neither (58, 10). So a `conflict` refusal, which is decided when the command is applied, is a replicated entry that leaves a stored idempotency record; an `invalid` refusal made before the proposal leaves nothing. The 6 conflict calls of the corpus (C2 and C3) are consistent with the rise from 56 to 62; the index also moves a little on its own. The cluster revision, the app, route, deployment, revision and event tables and the lists did not change. Whether "commits nothing" in the record also covers this entry and the idempotency record is not decided here. The diagnostic was one extra run, made to explain an unexpected number in the first run; its cluster was removed like the others.

## Negative control

`later-route-wins.patch` makes three places accept a duplicate route and keep the later declaration: the duplicate inside one app (`daemon/src/v2/validate/app.rs`, the refusal at 109-114 becomes `routes.retain(...)`), the duplicate inside one batch (`daemon/src/state/deploy.rs:1007-1013`, the later app claims the pair instead of being refused) and the pair owned by a committed app (`deploy.rs:1033-1038`, the owner search never finds an owner). The same `run.sh` and `check.py`, a fresh cluster of the mutant, run once:

- C1, C1b, C2 and C3: 12 of 12 calls were answered 200 (the first of each case through each controller committed, the later ones were no-ops); the revision went from 1 to 5, `app_count` from 1 to 6 (`owner`, `c1`, `c1b`, `c2a`, `c2b`, `c3`).
- C4, C4b, C5 and C6 (not about route uniqueness): 12 of 12 calls still refused as in the product.
- The check exits 1 with 65 of 159 failed: the stated code, path, names, no-change and no-app checks of the 12 route calls, plus `after the corpus the cluster revision equals the one before the corpus` (revision 5 against 1) and the N3 read-back check as in the product. Lines in `assets/EDGE-013/mutant/check.log`, for example `C3 via m1: 200 None path='' msg='' diffs=28` and `FAIL C3 via m1: refused with status 409 and code conflict`.
- The control is a debug build, the product a release build of the same source; the load was 11.9 to 7.3 against 15.3 to 12.3.

The check that fails in the control is the one the product passes (refusal with the stated code and no change of state).

## Shakedown before the counted run

The script was first run against a throwaway cluster to find harness faults; its results are not evidence. It showed that `cpu_usage` and `memory_usage` of pods differ between any two reads (now dropped from the comparisons), that the baseline had been read while the owner's pod events were still arriving (now the idle reads begin after 30 s without a new event), and that the event table holds bytes that are not UTF-8 (the table hashes are now made inside the machine). These three changes and the reason are written at the end of `EXPECTATIONS.txt`; no expectation about the product changed. No part of the counted runs was rerun.

## Not observed or not as asked

- A route twice in one app was refused by the daemon's own validation before any state is read; the record's other scopes need the state, and the answers show the difference in the Raft observation above.
- Only routes of `apps` were tested (jobs have none). `https` was `false` on all routes except the string form of C1b. Wildcards, `https="internal"`, paths that differ only by case, and a swap in one call where the owner app of a pair is changed in the same batch were not tried.
- Only the daemon's answers to `POST /v3/deploy` were judged. `dry_run=true`, the CLI (`nca deploy -f`) and the SDK were not used for these cases.
- The proxy config was read on the two ingress machines only (m3 and m4 run no proxy), and as a whole file: it holds more than routes.
- Of the stored state, 5 tables of `state.db` were compared, not every table; the lists compared were those named above, not `machines`, `tokens` or usage (they change without any request).
- No concurrent requests, no deploy racing a refused one.
- The fake proxy of the record is the real Caddy; the "simulated cluster" is the live one.

## Defects found

None that fails a sentence of the record outright. Remarks with file and line (commit `2d68f36e`):

- `daemon/src/v2/validate/app.rs:109-114`: a route declared twice in one app is refused with `route <domain><path> is declared twice in this app` at `routes[<second>]`; the message and path never carry the position of the first entry. The record says the message names both conflicting entries.
- `daemon/src/v2/validate/mod.rs:210` and `:224`: the messages of `max_cpu` and `max_memory` below the reservation name the other field as `cpu` and `memory` (`must be at least cpu (0.5); omit it to make cpu the hard cap`), the 1.1 names; the 1.2.2 fields are `reserved_cpu` and `reserved_memory` (`daemon/src/v3.rs:155-161` renames only the path).
- See the Raft observation above for the 409 refusals (`daemon/src/state/deploy.rs:1003-1039` decide at apply time).

## Rerun

    export LIVE_PREFIX=nca-bl-edge013 LIVE_SUBNET_PREFIX=172.31.237 LIVE_CLONE=t5
    bash docs/testing/1.2.2-backlog/helpers/EDGE-013/run.sh product OUT_DIR     # exits 0 when every check holds
    ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-013/later-route-wins.patch ~/nca123/rel/mut-EDGE-013 2d68f36e
    bash docs/testing/1.2.2-backlog/helpers/EDGE-013/run.sh mutant OUT_DIR2

Files: `helpers/EDGE-013/` (`EXPECTATIONS.txt`, `check.py`, `run.sh`, `later-route-wins.patch`, `raftindex.py`), `evidence/assets/EDGE-013/{product,mutant,diagnostic}/` (`raw.json` with every call, status, body head, load and snapshot values, `check.log`, `answers.tsv`, `env.txt`, `bringup.log`).
