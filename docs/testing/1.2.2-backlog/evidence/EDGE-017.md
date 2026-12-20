# EDGE-017 Rollback to a missing revision

Result in short: on the 1.2.2 product, in the 50 counted rollback calls on a live cluster of 3 controllers (m1, m2, m4) and a worker (m3), with an app of 3 revisions and 2 running pods, every call named a revision that is not in the app's history or cannot be a revision, each with and without a matching `if_version`. 0, the revision above the newest and 999 were answered `not_found` (SDK `NotFoundError`, HTTP 404, CLI exit 1) and -1 and `x` were answered `invalid` (SDK `ValidationError` with no request sent, HTTP 400, CLI parser exit 2). After every call the history (length 3, same ids, same order), `apps.get` bytes, event count, pods and the stored state of all three controllers were equal to what they were before, and the four machines' Docker event streams held 0 container lifecycle events in the 28 s window. On a cluster of 1 machine `nca app rollback APP 999` exited 1 four times. The control, a build that clamps a revision above the newest to the newest, answers those calls with success and fails the `not_found` and the stored-state checks, but it does not add a revision to the history: the clamped rollback is an `unchanged` answer that records a new deployment id. 188 and 189 lines judged on the product, none failing; 48 failing on the control.

## What was tested

| Item | Value |
|---|---|
| Tree | branch `bl/EDGE-017` on `origin/backlog/1.2.2` (`2d68f36e`). `git diff 2d68f36e HEAD -- daemon sdk aws-handler` is empty, so the product source quoted below is that of `2d68f36e`. Part A run 1 ran with commit `22543332` of the check, every later run with `3c6ea8c5` (the difference is the event read of B2, see below). |
| Product binary | `~/nca123/rel/nca-2d68f36e`, `nca 1.2.2`, release build, sha256 `a7b7366b6a3b7314a9e78794d03f87f3df5cfaabcf2364b5fa4d8259e09d3d5c` (`assets/EDGE-017/*/binary.sha256`). |
| Control binary | `mut-EDGE-017`: debug build of `2d68f36e` plus `helpers/EDGE-017/clamp-to-newest.patch` (7 lines added in `daemon/src/state/deploy.rs`, `rollback_app`), sha256 `755defc8750bb09c91750a341f0fcedeb2639d8f44c29984deed2c062a9e6659`. |
| Cluster A | Docker fixture `nca-bl-edge017`, subnet `172.31.241.0/24` (not among the networks of `docker network ls` before), `live prepare` and `live enroll`: four systemd machine containers, controllers `m1`, `m2`, `m4` and worker `m3`, 2 CPUs and 3 GB each, own inner Docker 26.1.5, a registry and a client container. Host Docker 29.1.3, host Python 3.14.4, kernel 6.18.58.1-microsoft-standard-WSL2. The leader was `m1` in every run; the followers `m2` and `m4`. |
| Cluster L | The same fixture with one machine, `m1` (`up1.sh`, a copy of the one of EDGE-005): one voter, which is the leader. |
| Load (`uptime`) | Part A product run 2: 6.89 at the start (18:43:06), window 5.79 to 7.45 (18:44:09 to 18:44:37), 5.65 at the end. Run 1: 14.17 at the start (18:36:25), window 13.43 to 11.42, 10.58 at the end. Part L product: 3.49 (18:49:16) to 2.69 (18:49:51). Control A: 4.14 to 4.56; control L 3.84 to 2.56. About ten other clusters ran on the host. No bound of the record is a time. |

The expectations were written and committed before the first run (`helpers/EDGE-017/EXPECTATIONS.txt`, commit `22543332`). One addition was made after the first product run (see Reruns); no expectation was changed.

## Reading of the record

The README table rows used are `/v2` to `/v3`, `expected_revision` to `if_version` (`If-Match`), PYEDGE-005 and COR-022 (a rollback takes `if_version`, compared with the app's own `version`, `daemon/src/state/deploy.rs:2018` `check_version`), and COR-026 (a parser error exits 2 with a usage text). What the tables do not cover, named here:

1. "Simulated cluster, 3 voters" and "the fake runtime": run on the live cluster with 3 controllers, as decided for the run (INPROCESS). The "fake runtime records 0 container starts and stops" is read from the Docker event stream of each of the 4 machines (container events of the actions create, start, restart, stop, kill, die, destroy, pause, unpause, oom).
2. "A matching `expected_revision`" is the app's current `version` (`apps.get(APP).version`), read before each call. The table says `if_version` and not which number.
3. A "revision" of an app is an entry of `apps.history`; its id is the cluster revision of the commit. The three revisions of the app are 1, 2, 3 (the cluster was new), so "the revision above the newest" is the newest id plus 1 (4), computed from the history before each call, and 999 is above the newest as well. The record's "history of 3 revisions" was read as 3 history entries, not as the ids 1, 2, 3.
4. "-1 and `x` answered `invalid`": the SDK refuses them itself before any request (`ValidationError`), the API refuses them as `400 invalid` when they are sent raw, and the command line parser refuses them with exit 2. All three are shown; the third is not an API answer. `nca app rollback APP -1` is refused by the parser as "unexpected argument '-1'" (the parser reads it as an option).
5. "Event count": the number of events of `GET /v3/events` (all pages) and its highest id, and the count and highest seq of the stored `event` table of each controller.
6. Nothing in this record is about `usage.query`, `usage.costs`, prices or price sheets: nothing is left out for release 1.2.3.

## Sentences of the criteria

Numbers are from part A product run 2 (`assets/EDGE-017/product-A/`, 189 lines, 0 failing; `summary.txt`), part L (`product-L/`, 19 lines, 0 failing) and the control (`control-A/`, `control-L/`). Run 1 (`product-A-run1/`, 188 lines, 0 failing) gives the same results for every line it has.

1. "an app with a history of 3 revisions" (setup). Observed true. Three deploys (env V a, b, c; scale 2; busybox from the fixture registry) created revisions 1, 2, 3; `apps.history` listed `[3, 2, 1]`, 2 pods `e17-app:0:79` and `e17-app:1:89` were ready on 3 polls in a row, and two snapshots 3 s apart were equal on the three controllers (37 events, cluster revision 3, app version 3).
2. "rollback to 0, -1, `x`, a revision above the newest and 999, each with and without a matching `expected_revision`". Observed. 50 counted calls: the 10 (value, condition) pairs through the SDK at the leader, through raw HTTPS at each of the three controllers (leader `m1`, followers `m2` and `m4`; 30 calls) and through the CLI from the host with a remote context at the leader (10 calls). Without `if_version` and with `if_version` 3 (the app's version).
3. "0, the revision above the newest and 999 answered `not_found`". Observed true: 30 of 30 calls (6 SDK, 18 raw, 6 CLI). SDK: exactly `NotFoundError`, message "not_found: revision 4 of app "e17-app" not found" and the same for 0 and 999 (1 request each). Raw: `404 not_found` through each of the three controllers (a follower forwards the write and gives the same answer). CLI: exit 1, stderr `error: not_found: revision N of app "e17-app" not found (request req_...)`, stdout empty. The source: `rollback_app` checks the version (`deploy.rs:1969`), then looks the revision up and answers `Error::not_found` when the row is absent (`deploy.rs:1974` to `:1977`).
4. "-1 and `x` answered `invalid`". Observed true: 20 of 20 calls. SDK: exactly `ValidationError`, "invalid: revision: must be a nonnegative integer revision", 0 requests sent (counted at the transport; `sdk/python/src/nabedra_container_apps/_apps.py:111`). Raw through each controller: `400 invalid`, "revision: invalid value: integer `-1`, expected u64" and "revision: invalid type: string, expected u64". CLI: exit 2, usage text ("unexpected argument '-1' found" and "invalid value 'x' for '<REVISION>': invalid digit found in string"); the parser is the CLI's `invalid`, no API answer.
5. "history length 3, `apps.get()` and the event count unchanged". Observed true. After each of the 50 calls the snapshot of each of the three controllers equals the one before: history length 3 with the ids `[3, 2, 1]` in that order (bytes of `GET /v3/apps/APP/history` equal), the bytes of `GET /v3/apps/APP` (so the app's version 3) equal, events `[37, 37]` (count, highest id), cluster revision 3, the 2 pods, and the stored state (cluster revision, deployment seq, `app_decl`, `revision_v2`, `resource` and `deployment` rows of the app, count and highest seq of the `event` table) of `m1`, `m2` and `m4`: 50 of 50 snapshot comparisons, and the three controllers agree after each call (50 of 50). Over the whole window the snapshot is equal to the one before the first call (1 more line; 101 E3 lines in all).
6. "no pod restarts" and "the fake runtime records 0 container starts and stops". Observed true. Docker's event stream of each of `m1`, `m2`, `m3`, `m4` held 0 container events at all in the window of the 50 calls (28.03 s, 18:44:09 to 18:44:37; `product-A/docker-events.json`), and the two pods have the same id and fields after it. The reader is not blind: after the window a rollback to revision 1 (B2) replaced the pods and the same read saw `m1` create and start, `m2` kill, stop, die, destroy, create, start and `m3` kill, stop, die, destroy (`product-A/docker-events-b2.json`).
7. "The answer is the same with and without a matching `expected_revision`". Observed true: 25 of 25 pairs (5 values on the SDK, 15 raw at 3 controllers, 5 CLI) give the same exception class or status, code, message (without the request id) or exit status and stderr.
8. "Live cluster of 1 VM: `nca app rollback APP 999` exits non-zero". Observed true. On one machine with an app of 3 revisions (ids 1, 2, 3) and 1 pod: through the machine's socket the command exited 1 after 0.05 s, from the host through a remote context 1 after 0.01 s, and the same two with `--if-version 3`; stderr `error: not_found: revision 999 of app "e17-solo" not found (request req_...)`, stdout empty. Then history `[3, 2, 1]`, app bytes, events `[19, 19]`, the pod and the stored state were equal to the state before, and `m1` held 0 container events in the window (1 s). Beside the record, `nca app rollback e17-solo 0` also exited 1.
9. "Negative control: a build that clamps a too-high revision to the newest commits a revision and fails". Fails as the record says in part, see below: the build fails the check, but the revision count does not change.

## Negative control

`helpers/EDGE-017/clamp-to-newest.patch` (`git apply` clean on `2d68f36e`): in `rollback_app`, after the app is loaded and before the lookup of the revision, `revision` becomes the smaller of the requested one and the newest revision of the app in `revision_v2`. 0 stays 0 and so the lookup still fails for it.

The same `check.py` and `checkl.py` ran once each on it (`control-A/`, `control-L/`), no expectation changed. Result:

- Part A: 189 lines, 48 failing. E1 (answer): 20 failing, which are exactly the 20 calls with the revision above the newest (4) or 999: SDK `ok=True requests=1` where `NotFoundError` was expected, raw `200` where 404 was expected, CLI exit 0 where non-zero was expected; one of the 20 (`raw/m2/VA/M`) got `504 unknown_outcome` instead. The 10 calls with 0 still pass E1 and the 20 calls with -1 and `x` pass E2. E3 (nothing committed): 20 failing: 19 of those calls (all but the `504` one) and the comparison over the whole window; in each of the 19 the difference is in the stored state of `m1`, `m2` and `m4` (flagged `db`) and nowhere in the API snapshot. E4: 8 failing groups, where the two answers differ only by the deployment id (`d-8` against `d-9`), and one group (`raw/m2/VA`) where the call with `if_version` got `504 unknown_outcome` "entry discarded on a leader change" instead of the answer of the call without. E5: 0 failing (no pod was touched). The first failing call is `sdk/m1/VA/N`.
- What the clamped call does: the answer is `200`, action `unchanged`, `revision` 3, and a new deployment id (`d-4`, `d-5`... in part L: "app e17-solo: unchanged (revision 3, deployment d-4)"). The history stays at length 3 with ids `[3, 2, 1]`, the app bytes, the event count and the cluster revision stay the same, because the newest revision is the current declaration and the product treats a rollback to it as a no-op. So the control commits a deployment record and changes stored state, and does not add a revision. The sentence "commits a revision" is observed false for this control.
- Part L: 19 lines, 13 failing: the 4 calls (`999`, with and without `--if-version`, socket and remote) exit 0 with the `unchanged` answer, and the stored state differs after each; the `0` call still exits 1.
- B2 (beside the record) is the same on the control and the product: a rollback to revision 1 adds one revision (history 3 to 4).

## Reruns and the addition made after run 1

Part A of the product ran twice. Run 1 (`product-A-run1/`, commit `22543332`) judged 188 lines, none failing, and read 0 container events on all 4 machines in the window, but nothing in it showed that the event reader sees any container event. `check.py` was changed to read the events of the B2 rollback (post window, a beside-the-record line) and part A of the product was run again from a fresh cluster (`product-A/`, commit `3c6ea8c5`, 189 lines, none failing). The note quotes run 2; run 1 is kept. No other part was run twice. The two pilot runs of the readers (a setup of the app and reads, no rollback call, nothing judged) were made on a cluster that was then removed, and are not kept.

## Not observed, limits

- "Simulated cluster ... 3 voters" is the live cluster with 3 controllers (reading 1); there is no in-process fake runtime and no seeds (the record names none). The order of the 10 pairs is fixed (`EXPECTATIONS.txt`).
- The three transports are separate cases; the SDK was used at the leader only, the CLI from the host at the leader only, and the CLI through a machine's socket only in part L. Followers were tried with raw HTTPS only.
- "Revision above the newest" was 4, which no other app of the cluster used (there was one app). A revision number that belongs to another app, or a revision of a removed and re-created app, was not tried.
- A history longer than 3 and the retention of 100 revisions were not tried; revisions above 999 were not tried.
- A rollback that fails on a conflict with a retained volume or an old (1.1) revision (`deploy.rs:1980` to `:1995`) is not part of the record and was not tried.
- Beside the record (B1), a stale `if_version` with 999 is answered `409 conflict` "stale app version for e17-app" (the version is checked before the revision, `deploy.rs:1969`), and a stale `if_version` with `x` is answered `400 invalid`; both leave the snapshot unchanged. "The same answer with and without a matching version" therefore holds for a matching version only.
- The stored state of the controllers was compared by the selected tables listed in EXPECTATIONS.txt (read with `sqlite3 -readonly`), not by a full backup.
- No Actions run; the evidence is the local run log.

## Observations beside the record

- A SDK call with -1 or `x` sends no request, while the same value sent raw gives `400 invalid` with the serde text "invalid value: integer `-1`, expected u64". Both are `invalid`; the second names `u64` in the message.
- A rollback with a missing revision made through a follower gives the same answer as through the leader (the 20 calls through `m2` and `m4` equal those through `m1`).
- In the control a rollback with `if_version` through `m2` got `504 unknown_outcome` "entry discarded on a leader change" once; the product runs saw no leader change.

## Rerun

    export LIVE_PREFIX=nca-bl-edge017 LIVE_SUBNET_PREFIX=172.31.241 LIVE_CLONE=t8
    bash docs/testing/1.2.2-backlog/helpers/EDGE-017/run.sh A product OUT/product-A     # about 2.5 minutes after the cluster is up
    bash docs/testing/1.2.2-backlog/helpers/EDGE-017/run.sh L product OUT/product-L
    ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-017/clamp-to-newest.patch ~/nca123/rel/mut-EDGE-017 2d68f36e
    bash docs/testing/1.2.2-backlog/helpers/EDGE-017/run.sh A control OUT/control-A     # exits 1
    bash docs/testing/1.2.2-backlog/helpers/EDGE-017/run.sh L control OUT/control-L     # exits 1

`run.sh` brings up its own cluster, removes it afterwards and exits non-zero when a judged line fails.

## Verdict

PASS. On a live cluster of three controllers, in place of the simulated one, an app with a history of 3 revisions and 2 pods: a rollback to 0, to the revision above the newest and to 999 answered `not_found` in 30 of 30 calls (the SDK raised `NotFoundError`, the raw request `404`, the CLI exited 1), and -1 and `x` answered `invalid` in 20 of 20 (the SDK raised `ValidationError` before sending anything, the raw request `400`, the CLI's parser exited 2). The answer was the same with and without a matching `if_version` in 25 of 25 pairs. After each of the 50 calls the history had its 3 entries in order, `apps.get`, the event count, the pods and the stored state of the three controllers were equal, and Docker showed no container start or stop on any machine. On a cluster of one machine `nca app rollback APP 999` exited 1 four times. The control that clamps a revision above the newest answers success for 4 and 999 and fails.

Named: on the control no revision is added to the history, because a rollback to the newest revision is `unchanged`; the control fails on the answer and on the stored deployment record. The record's `expected_revision` is `if_version`, the app's own version, as the row of COR-022 says. Part A ran twice: the first run did not show that the reader of Docker events sees a container event, a rollback after the window was added to show it, and the check ran again from a fresh cluster; both runs are kept.

Seen and not judged: with a stale `if_version` and revision 999 the answer is `409 conflict`, since the version is checked first.
