# PYCMP-001: SDK and daemon API versions must match

Python SDK 1.2.2 (admin API v3), `sdk/python/src` of branch `bl/PYCMP-001` at commit `bc0f96910b0dbc9806c49bcf28670169a46fc207` (helpers and this note are committed on top; no product file changed; `git diff 99c364ed HEAD -- sdk/python/src daemon/src` is empty, so quoted source is that of `99c364ed`). Daemon binary for the live part: `~/nca123/rel/nca-99c364ed`, sha256 `92e7d313cb29297f...`. sha256 over the relative names and bytes of all `*.py` of `sdk/python/src/nabedra_container_apps` (sorted, name line then file bytes): `208033a9b0678bed5ac349fe387fb6e04e7331c01c97bf40d3d59ad924636727`. Python 3.14.4, WSL Ubuntu.

Rerun: `LIVE_PREFIX=nca-bl-pycmp001 LIVE_SUBNET_PREFIX=172.31.237 LIVE_CLONE=t4 bash docs/testing/1.2.2-backlog/helpers/PYCMP-001/run.sh` (steps `scripted`, `control`, `live`, `clean`; about 10 minutes, most of it the live cluster).

## Mapping of the record to the 1.2.2 contract (fixed before the first run)

The record was written for SDK 1.1.0 and admin API `/v2`. The reading table of the backlog README gives `/v2` as `/v3` and `docs/api/v2.md` as `docs/api/v3.md`; it changes no number. What the contract says now:

- [v3.md, Transport](../../../api/v3.md): "Send `X-NCA-API-Version: 3`. Check `GET /v3/info` for `api_version` and the expected `cluster_id` before using a context." "Requests for the old admin prefix or another explicit API version fail with `410 incompatible_api`." The handshake rules of [v2.md section 2](../../../api/v2.md) stay ("Keep the previous transport rules"): the first network operation is `GET /info` with the bearer, no machine listing; `api_version` is compared; a 404 on `/info` is `UnavailableError(code="incompatible_api")`; the result is cached and the client is unusable afterwards; the error table gives `410 incompatible_api` as `UnavailableError`.
- The SDK is 1.2.2: its API major version is the integer 3 (`API_VERSION`), its own major version is 1.

The 7 cases, as run (the SDK is at 1.2.2, so each daemon version of the record keeps its relation to the SDK: same major with equal, higher patch, higher minor; an older generation; an older and two newer majors):

| Record | Today | Daemon answers | Must |
|---|---|---|---|
| S1 `1.1.0` | `1.2.2` | `/v3/info`: daemon_version `1.2.2`, api_version 3 | first call succeeds |
| S2 `1.1.7` (patch above the SDK's) | `1.2.7` | `1.2.7`, api_version 3 | succeeds ("whatever the minor and patch") |
| S3 `1.4.0` (minor above) | `1.4.0` | `1.4.0`, api_version 3 | succeeds |
| F4 `1.0.0`, every `/v1` route `410 incompatible_api`, `/v2` 404 | same daemon, plus `/v3/info` 404 (a `1.0.0` daemon does not serve `/v3`) | no version | `UnavailableError`, `incompatible_api`, names SDK version and the version to use |
| F5 `0.9.0` | `0.9.0` | api_version 2 | `UnavailableError`, names both versions |
| F6 `2.0.0` | `2.0.0` | api_version 4 | `UnavailableError`, names both versions |
| F7 `3.1.0` | `3.1.0` | api_version 5 | `UnavailableError`, names both versions |

The record lists daemon versions only. For F5 to F7 the answer must also carry an API version; the one fixed here is a number other than 3 that goes with a daemon of that generation (older, newer, newer). Nothing else of a case changes. Three reading probes, not among the 7 and not part of the count, separate what the SDK compares; each must raise like F5 to F7 because the record says the call raises "when they differ, in either direction": P1 daemon `2.0.0` with api_version 3, P2 daemon `0.9.0` with api_version 3 (the daemon's major differs, the API integer does not), P3 daemon `1.2.2` with api_version 4 (the API integer differs, the daemon's major does not).

The record's 410 sentence is run as four cases: L0 the handshake `GET /v3/info` answered `410 incompatible_api`; L1 a later read (`apps.list`), L2 a later write (`secrets.set`), L3 a later stream (`watch`), each answered `410 incompatible_api` with the message the daemon sends for a wrong `X-NCA-API-Version` (`daemon/src/api/v2/mod.rs`: "this daemon serves admin API version 3; the request asked for another version").

Not covered by the table: nothing in the record is removed by 1.2. `Cluster` and `UnavailableError` keep their names.

## Expectations (written before the run)

Every case is one fresh scripted endpoint (`helpers/shared/endpoint.py`, test CA) and one fresh `Cluster`, SDK version `1.2.2` read from `nabedra_container_apps.__version__`. "Names X" means the text of the error contains X.

For a success case (S1 to S3):
1. The first call (`status()`) returns. The two requests are exactly `GET /v3/info` and `GET /v3/cluster/status`: no machine listing, nothing else.
2. Every request carries `X-NCA-API-Version: 3` and a bearer.
3. The version the SDK learned (`Transport.server_info["daemon_version"]`) is the one reported.
4. A second call is one request (the handshake is not repeated).

For a refused case (F4 to F7, P1 to P3):
5. The first call raises `UnavailableError`, exactly that class (not a subclass or parent), with `code == "incompatible_api"`.
6. The message names the SDK version `1.2.2`; names the daemon version when the daemon answered one (not F4); names the version to use, meaning the text after the word "use" holds a dotted version number.
7. The log holds exactly `GET /v3/info` after the first call: no request after the compatibility read.
8. A second `status()` raises the same error (same class, code and text), and so do `apps.list`, `machines.list`, `secrets.set` and `watch`: the log still holds exactly 1 request after all of them. Every request has `X-NCA-API-Version: 3`, none is below `/v3/`, none is a machine listing.

For the later-410 cases (L0 to L3):
9. The call raises exactly `UnavailableError` with code `incompatible_api`; its text names the SDK version and the version to use (rule of 6). The 410 call is one request, not retried.
10. The next two calls raise the same error and send no request.

A control must show the check failing: a copy of the SDK whose handshake does not compare (`if False and (...)` on the one `if` that compares `api_version` and the daemon's major version) must make the check fail. Predicted failing cases there: F5, F6, F7, P1, P2, P3 (the call proceeds, no exception). Predicted still passing: S1 to S3, F4 (the 404 rule is another line), L0 to L3.

Live part: the fixture of 4 Docker machines (controllers `m1`, `m2`, `m4`, worker `m3`) on `nca-99c364ed`. For each controller the SDK of this clone makes a fresh `Cluster` and one `status()`:
11. It succeeds, and the SDK's own requests are `GET /v3/info` then `GET /v3/cluster/status` (recorded in the client by wrapping `Transport._call`).
12. The daemon version and api_version it learned equal the `version` and `api_version` of `nca --json version` run on that controller.

A prediction from reading the code before the run, written down so it is not mistaken for a loosened expectation: the message built for a 404 on `/v3/info` (`_transport.py`, `_ensure_handshake`) reads "the daemon at ... does not serve admin API v3. Use a matching 1.2 daemon." and does not contain the SDK version, so expectation 6 is predicted to fail for F4; the message of a daemon-sent `410` has no "use" clause, so expectation 6 and 9 are predicted to fail on the "version to use" part for L0 to L3, unless the SDK adds one. They are kept as written.

## What the SDK compares (read from `_transport.py` at `99c364ed`, after the expectations were fixed)

`_ensure_handshake` (line 1418) runs before the first request of any call: `GET /v3/info`, then compares, in one `if` (lines 1445 to 1450), `api_version` (an integer equal to `API_VERSION` = 3) and, when `daemon_version` has a leading integer, that integer with the SDK's own major version (`_SDK_MAJOR` = 1, line 118). Both must hold, so it checks both. A 404 on `/v3/info` is `incompatible_api` with its own text (line 1436). A `410 incompatible_api` of any later answer is turned into the same error by `_wire_error` (line 1385), and either path calls `_poison`, after which every call raises the same error.

## Observations

One run of `run.sh` (scripted, control, live, clean) on commit `d57c210f` plus a rerun of one part. `uptime` load average (1, 5, 15 minutes): at the start of the work 14.61, 10.60, 10.40; before the run 4.29, 6.90, 8.89; scripted check 3.79, 6.51, 8.69 at start and end; control 3.79 to 3.57; live fixture up at 3.57, finished at 9.13, 7.67, 8.96; rerun of L2 10.97, 8.23, 8.81; at the end of the work see the last line of this note. No time bound is part of this record. Logs: `assets/PYCMP-001/run.log` (the scripted check, 140 expectations), `results.tsv`, `cases.json` (the error text of every case), `requests.jsonl` (every request of every case, no Authorization value), `control/`, `live.log`, `rerun-L2/`.

Scripted, SDK 1.2.2 (the sentences of the record, one by one):

1. First call reads the version of the daemon and sends no machine listing. True. S1, S2, S3: the requests are exactly `GET /v3/info`, `GET /v3/cluster/status` (3 of 3); every request carries `X-NCA-API-Version: 3` and a bearer; a second call is 1 request, the handshake is not repeated (3 of 3).
2. Matching majors proceed whatever the minor and patch. True. Daemon `1.2.2`, `1.2.7`, `1.4.0`, each with api_version 3: the first call returns, and `Transport.server_info["daemon_version"]` is the reported string (3 of 3).
3. A different major, in either direction, raises `UnavailableError`, exact class, code `incompatible_api`. True for F4 (the 1.0.0 daemon: `/v1` 410, `/v2` 404, `/v3/info` 404), F5 (`0.9.0`, api 2), F6 (`2.0.0`, api 4), F7 (`3.1.0`, api 5): 4 of 4, and for the three probes (P1 `2.0.0` with api 3, P2 `0.9.0` with api 3, P3 `1.2.2` with api 4): 3 of 3, so the SDK refuses on the daemon's major alone and on the API integer alone. `type(exc) is UnavailableError` in all 7.
4. The message names the SDK version. False for F4: `incompatible_api: the daemon at https://127.0.0.1:<port> does not serve admin API v3. Use a matching 1.2 daemon.` has no `1.2.2` (as predicted before the run). True for F5, F6, F7, P1, P2, P3 (6 of 6): "... runs nca 2.0.0 with admin API version 4, and this SDK is nabedra-container-apps 1.2.2 (admin API version 3); use the nabedra-container-apps release that matches nca 2.0.0".
5. The message names the daemon version when the daemon answered one. True, 6 of 6 (F5, F6, F7, P1, P2, P3).
6. The message names the version to use. The fixed rule (the text after "use" holds a dotted version number) is met by F4 ("Use a matching 1.2 daemon") and by the six answered cases, where the text is "use the nabedra-container-apps release that matches nca X.Y.Z": a rule that points at the daemon's version, not a number of the SDK release. Read that way, 7 of 7 true; the weaker point is stated here and not hidden.
7. No request after the compatibility read, and the same error from a second call. True, 7 of 7 refused cases: after the first call the log holds exactly `GET /v3/info`; a second `status()` and then `apps.list`, `machines.list`, `secrets.set` and `watch` raise the same class, code and text, and the log still holds 1 request after all five. Every request has `X-NCA-API-Version: 3`, none is outside `/v3/` and none is a machine listing.
8. A `410 incompatible_api` on a later call raises the same error. Raises exactly `UnavailableError`, code `incompatible_api`: true on the handshake (L0), a read (L1), a write (L2, after the rerun below) and a stream (L3), 4 of 4; the 410 call is 1 request (no retry); the next two calls raise the same error and send 0 requests (4 of 4). The text names the SDK version (4 of 4: "(this SDK is nabedra-container-apps 1.2.2 and speaks admin API version 3)"). It does not name a version to use: 0 of 4, because the daemon's text (`daemon/src/api/v2/mod.rs`: "this daemon serves admin API version 3; the request asked for another version") has none and the SDK adds none (`_transport.py` line 1389). Predicted before the run.
9. Result of the check: 140 expectations in the first run, 10 failing. 6 of the 10 belong to L2 and come from the harness (next section); the other 4 are the F4 SDK version and the missing "version to use" of L0, L1, L3. After the rerun of L2 (9 expectations, 1 failing: the version to use), the product fails 5 expectations: F4 names no SDK version; L0, L1, L2, L3 name no version to use.

Rerun of L2 (a harness fault, once, `rerun-L2/run.log`): the check wrote the secret value `b` in `secrets.set("a", "b")`. The SDK masks a secret value in every field of an error, so the `b` inside `incompatible_api` was replaced and the error read `incompati***le_api` (code and `request_id`), the exact-code test failed, and, because the SDK tests the code after masking, the cluster was not made unusable: the next call went out (2 more requests). That is a defect of the value I chose, not of the record. The value is now `pycmp001-scripted-value`, which is no part of any error text; the rerun of L2 alone gave 8 of 9 true. The first-run result stays in `run.log` and `cases.json`. A side finding: a real 1-byte secret value can do the same (see Defects).

Negative control (`control/run.log`): a copy of the SDK in `~/nca123/rel/mut-PYCMP-001/src` with `if (` of the handshake changed to `if False and (` (the diff is in the log; `git diff -- sdk daemon aws-handler` of the clone is 0 lines after the run). The same check: 74 expectations, 22 failing, and the failures are the product's 10 plus 12 new ones: F5, F6, F7, P1, P2, P3 each fail "raises exactly UnavailableError: no exception: the call proceeded" and "no request after the first call but the compatibility read: GET /v3/info GET /v3/cluster/status" (including the `2.0.0` case, F6, that the record names). S1 to S3, F4 and L0 to L3 are as before, as predicted. Exit code 1.

Live, 4 Docker machines `nca-bl-pycmp001` (controllers m1, m2, m4, worker m3; `nca cluster status`: 3 voters, 4 machines), binary `nca-99c364ed`: `nca version` on each controller prints `nca 1.2.2 (admin API v3)` and `nca --json version` gives `{"api_version": 3, "version": "1.2.2"}`. The SDK of this clone, run in the client container with a fresh `Cluster` per controller (`live_check.py`): the first call `status()` succeeds on m1, m2 and m4 (3 of 3); its requests are `GET /v3/info`, `GET /v3/cluster/status` (3 of 3); the learned `daemon_version` is `1.2.2` and `api_version` 3, equal to `nca version` on each (3 of 3).

Cleanup: `live clean`, then 0 containers, 0 networks, 0 volumes with the prefix `nca-bl-pycmp001`; `~/nca123/rel/mut-PYCMP-001` and `~/nca123/live-nca-bl-pycmp001` removed.

## Defects found (no product file changed)

- `sdk/python/src/nabedra_container_apps/_transport.py` line 1436: the 404 answer on `/v3/info` raises a message without the SDK version ("the daemon at ... does not serve admin API v3. Use a matching 1.2 daemon."). The record asks the message to name the SDK version. Reproduction: an endpoint that answers `/v3/info` with 404, `Cluster(...).status()`, read `str(exc)`.
- `_transport.py` line 1385 to 1389 (`_wire_error`): a `410 incompatible_api` is raised with the daemon's text plus "(this SDK is nabedra-container-apps 1.2.2 and speaks admin API version 3)"; nothing tells which version to use. The record asks for it.
- `_transport.py` lines 1374 and 1385 (`mask_error`, `_wire_error`): the error is masked before the code is tested, so a write whose secret value is `b` (1 byte is a valid secret value) gets the code of its 410 mangled to `incompati***le_api` and the SDK does not poison itself; the next call goes out. Seen in the first run (L2). Narrow, but the code test should come before the masking, or the code should not be masked.

## Not observed, and limits

- A real 1.0.0 or 1.1.0 daemon: the cases are scripted answers. The record's own case list was followed (a scripted 1.0.0 daemon); no 1.1.0 or 2.0.0 binary exists.
- The worker (m3) was not contacted: the record says 3 controllers. No live test of a `410` (the real daemon sends it only for a mismatched `X-NCA-API-Version`, which this SDK never sends).
- "The version to use" has no number of the SDK release in any message; sentence 6 is judged by the fixed rule above, which a stricter reader could call false.
- The reading of a case with an API integer other than 3 for F5 to F7 (2, 4, 5) was fixed before the run (see Mapping); P1 to P3 cover the two dimensions on their own.

End of work: load average: 16.13, 9.92, 9.33.

## Second attempt: judgement fixed before the run

Written and committed before the second run. SDK under test: the head of `bl/PYCMP-001` (it holds the fix #329, `a7709fe4`, which changes only `sdk/python/src/nabedra_container_apps/_transport.py` and `errors.py`); daemon `nca-99c364ed` (sha256 starts `92e7d313`) for the live part.

How "a message naming the SDK version, the daemon version when the daemon answered one, and the version to use" is judged on the new texts:

1. The SDK's version: the full string of `nabedra_container_apps.__version__` (`1.2.2`) appears in `str(exc)` as a whole token (not inside `1.2.20` or `11.2.2`).
2. The daemon's version: when the daemon reported one (a `/v3/info` answer with `daemon_version`, which is every case but F4 and L0), that string appears in `str(exc)` as a whole token. For L1, L2, L3 the daemon answered `/v3/info` with `1.2.2` before it answered 410, so the text must name it.
3. The version to use: at least one release (line) number, `X.Y` or `X.Y.Z`, is given as what to run or install. In the text, after URLs are removed, an instruction verb (run, use, install, upgrade, downgrade, update, pin, switch, deploy) is followed, in the same sentence (no full stop between), by such a number that is a whole token. A release line such as `1.2` counts, because an SDK cannot know which releases exist. A number that is only the SDK's or the daemon's own version in a statement ("This SDK is ... 1.2.2") does not count, because no instruction verb comes before it.

Changes of the check against the first attempt, each with its reason:

- The rule for the version to use. The first attempt's rule was "the text after the word `use` holds a dotted version number". The new texts end in "Run an nca 1.2 release on the daemon" (and, when the daemon's line differs or is unknown, ", or use a nabedra-container-apps X.Y release ..."). The old rule would pass only through the optional second clause and not at all for a text without the word "use", though the text names a release to run. Reason: the record asks for the version to use, not for one word.
- The versions are matched as whole tokens (a plain substring test would accept `1.2.2` inside `1.2.20`). Reason: the new rule must not pass on a lookalike.
- L1, L2, L3 also require the daemon's version (see point 2). Reason: the record says "the daemon version when the daemon answered one"; these daemons did answer one.
- The ordinary write case L2 keeps the value `pycmp001-scripted-value`. Two cases are added on purpose, L2b and L2c: `secrets.set("a", "b")` and `secrets.set("a", "api")`, each answered `410 incompatible_api` by a daemon whose text quotes the value (`... The rejected value was "<value>".`) and whose request id contains it (`rq-<value>-z`). Expected: exact `UnavailableError`, `code == "incompatible_api"` as received, the write was sent with the value in its body, a second call (status, apps.list, and a second write) raises the same error and sends 0 requests, the whole text still names the SDK version, the daemon's version and a release to run, and the quote of the value is not in `str`, `repr`, `args`, `message`, `path` or `request_id` of the error (`***` stands for it). Reason: the first attempt met this case by accident (code mangled to `incompati***le_api`, client still usable); the fix must hold on it.
- Output goes to `evidence/assets/PYCMP-001/rerun/`; the first attempt's data stays one level up. The stdout of `live prepare` and `live enroll` is not stored (it may carry keys).

The 7 cases of the record, the three reading probes P1 to P3, L0 to L3, the live part (3 controllers, `nca version` against what the SDK learned) and the negative control (the SDK copy with the one `if` of the handshake made `if False and (`) are unchanged. Predicted for the control: the failures are F5, F6, F7, P1, P2, P3 (no exception, a request after the compatibility read); S1 to S3, F4 and L0 to L3, L2b and L2c still hold.
