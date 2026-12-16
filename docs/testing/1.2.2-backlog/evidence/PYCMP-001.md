# PYCMP-001: SDK and daemon API versions must match

Second attempt. Python SDK 1.2.2 (admin API v3) of branch `bl/PYCMP-001`, which holds the fix `a7709fe4` (merged as #329: the three `incompatible_api` texts, and the codes of the wire contract no longer masked). The run was made at commit `c42f6089`; `sdk/python/src` is the same at every later commit of this branch, and `git diff 99c364ed HEAD -- daemon/src` is empty. sha256 over the relative names and bytes of all `*.py` of `sdk/python/src/nabedra_container_apps` (sorted, name line then file bytes, as computed by `sdk_hash` in `run.sh`): `da1e14765489e54ad5cd96f0b2288b1727a4702813f97f3a77b4b734ea89e012`. Daemon binary of the live part: `~/nca123/rel/nca-99c364ed`, sha256 `92e7d313cb29297ff31ef4b423386cbb0046036c029cef405fe4ca75c5f4f6e9`. Python 3.14.4, OpenSSL 3.5.5, WSL Ubuntu.

Rerun: `LIVE_PREFIX=nca-bl-pycmp001 LIVE_SUBNET_PREFIX=172.31.237 LIVE_CLONE=t4 bash docs/testing/1.2.2-backlog/helpers/PYCMP-001/run.sh` (steps `scripted`, `control`, `live`, `clean`; about 2 minutes on a quiet host). Raw data: `assets/PYCMP-001/rerun/` (`run.log`, `results.tsv`, `cases.json` with the error text of every case, `requests.jsonl` with every request of every case and no Authorization value, `control/`, `live.log`). The stdout of `live prepare` and `live enroll` is not stored. The first attempt's data stays in `assets/PYCMP-001/`.

## Mapping of the record to the 1.2.2 contract (unchanged from the first attempt)

The record was written for SDK 1.1.0 and admin API `/v2`. The reading table of the backlog README gives `/v2` as `/v3` and `docs/api/v2.md` as `docs/api/v3.md`; it changes no number. `v3.md` (Transport): "Send `X-NCA-API-Version: 3`. Check `GET /v3/info` for `api_version` and the expected `cluster_id` before using a context." "Requests for the old admin prefix or another explicit API version fail with `410 incompatible_api`." The handshake rules of `v2.md` section 2 stay: first network operation `GET /info` with the bearer, no machine listing; a 404 on it is `UnavailableError(code="incompatible_api")`; the client is unusable afterwards; `410 incompatible_api` is `UnavailableError`. The SDK is 1.2.2: API major 3 (`API_VERSION`), own major 1.

The 7 cases, as run (each daemon version of the record keeps its relation to the SDK):

| Record | Today | Daemon answers | Must |
|---|---|---|---|
| S1 `1.1.0` | `1.2.2` | `/v3/info`: daemon_version `1.2.2`, api_version 3 | first call succeeds |
| S2 `1.1.7` | `1.2.7` | `1.2.7`, api_version 3 | succeeds |
| S3 `1.4.0` | `1.4.0` | `1.4.0`, api_version 3 | succeeds |
| F4 `1.0.0` (every `/v1` route 410 `incompatible_api`, `/v2` 404) | the same, plus `/v3/info` 404 | no version | `UnavailableError`, `incompatible_api`, names SDK version and a release to run |
| F5 `0.9.0` | `0.9.0` | api_version 2 | `UnavailableError`, names both versions and a release to run |
| F6 `2.0.0` | `2.0.0` | api_version 4 | same |
| F7 `3.1.0` | `3.1.0` | api_version 5 | same |

The record lists daemon versions only; for F5 to F7 the answer also carries an API version other than 3 that goes with a daemon of that generation (2, 4, 5). Three reading probes, not among the 7: P1 daemon `2.0.0` with api_version 3, P2 daemon `0.9.0` with api_version 3, P3 daemon `1.2.2` with api_version 4. The 410 sentence is run as L0 (handshake answered 410), L1 (a read, `apps.list`), L2 (a write, `secrets.set("a", "pycmp001-scripted-value")`), L3 (a stream, `watch`), and the two cases brought back on purpose, L2b (write with value `b`) and L2c (write with value `api`).

## Judgement fixed before the run

Written and committed (commit `c42f6089`) before the run.

How "a message naming the SDK version, the daemon version when the daemon answered one, and the version to use" is judged:

1. The SDK's version: the full string of `nabedra_container_apps.__version__` (`1.2.2`) appears in `str(exc)` as a whole token (not inside `1.2.20` or `11.2.2`).
2. The daemon's version: when the daemon reported one (a `/v3/info` answer with `daemon_version`: every case but F4 and L0), that string appears in `str(exc)` as a whole token. For L1, L2, L3 the daemon had answered `/v3/info` with `1.2.2` before it answered 410, so the text must name it.
3. The version to use: at least one release (line) number, `X.Y` or `X.Y.Z`, is given as what to run or install. In the text, after URLs are removed, an instruction verb (run, use, install, upgrade, downgrade, update, pin, switch, deploy) is followed, in the same sentence (no full stop between), by such a number as a whole token. A release line such as `1.2` counts, because an SDK cannot know which releases exist. A number that is only the SDK's or the daemon's own version in a statement ("This SDK is ... 1.2.2") does not count, because no instruction verb comes before it.

Changes of the check against the first attempt, each with its reason:

- The rule for the version to use. The first attempt's rule was "the text after the word `use` holds a dotted version number". The new texts say "Run an nca 1.2 release on the daemon" and only sometimes add ", or use a nabedra-container-apps X.Y release ...". The old rule would pass only through the optional clause and fail a text that tells which release to run without the word "use". Reason: the record asks for the version to use, not for one word.
- The versions are matched as whole tokens (a substring test would accept `1.2.2` inside `1.2.20`). Reason: the new rule must not pass on a lookalike.
- L1, L2, L3 also require the daemon's version (point 2). Reason: the record says "the daemon version when the daemon answered one"; these daemons did.
- L2 keeps the value `pycmp001-scripted-value`. Two cases are added on purpose, L2b and L2c: `secrets.set("a", "b")` and `secrets.set("a", "api")`, each answered `410 incompatible_api` by a daemon whose text quotes the value (`... The rejected value was "<value>".`; the harness wrote no full stop after the daemon's own sentence) and whose request id contains it (`rq-<value>-z`). Expected: exact `UnavailableError`, `code == "incompatible_api"` as received, the write was sent with the value in its body, a second write, `status()` and `apps.list()` raise the same error and send 0 requests, the text names the SDK version, the daemon's version and a release to run, and the quote of the value is not in `str`, `repr`, `args`, `message`, `path` or `request_id` of the error. Reason: the first attempt met this case by accident; the fix must hold on it.
- Output goes to `assets/PYCMP-001/rerun/`.

The 7 cases, P1 to P3, L0 to L3, the live part and the negative control (the SDK copy with the one `if` of the handshake made `if False and (`) are unchanged. Predicted for the control: failures only in F5, F6, F7, P1, P2, P3; S1 to S3, F4, L0 to L3, L2b, L2c still hold.

## Observations

One run of `run.sh`, no rerun of any part. `uptime` load average (1, 5, 15 min): 9.79, 12.30, 11.36 when the work began (18:04); scripted check 5.88, 9.38, 10.37 at start and end; control 5.88 to 6.37; live fixture up at 6.37, check finished at 9.75, 9.81, 10.44; end of the run 9.58, 9.79, 10.42 (18:08:54). No time bound is part of this record.

Scripted check, SDK 1.2.2: 171 expectations, 171 true, 0 failing. Per case (expectations): S1 5, S2 5, S3 5, F4 12, F5 13, F6 13, F7 13, P1 13, P2 13, P3 13, L0 8, L1 10, L2 10, L3 10, L2b 14, L2c 14.

The sentences of the record, one by one:

1. The first call reads the version of the daemon and sends no machine listing. True. S1, S2, S3: the requests are exactly `GET /v3/info`, `GET /v3/cluster/status` (3 of 3); every request carries `X-NCA-API-Version: 3` and a bearer; a second call is one request, the handshake is not repeated (3 of 3).
2. Matching majors proceed whatever the minor and patch. True. Daemon `1.2.2`, `1.2.7`, `1.4.0`, each with api_version 3: the first call returns, and `Transport.server_info["daemon_version"]` is the reported string (3 of 3).
3. A different major, in either direction, or a 1.0.0 daemon, raises `UnavailableError`, exact class (`type(exc) is UnavailableError`), code `incompatible_api`. True for F4, F5, F6, F7 (4 of 4) and for P1, P2, P3 (3 of 3): the SDK refuses on the daemon's major alone and on the API integer alone.
4. The message names the SDK version. True, `1.2.2` as a whole token in F4, F5, F6, F7, P1, P2, P3 (7 of 7), L0 to L3 (4 of 4), L2b, L2c (2 of 2). Example, F4: `incompatible_api: the daemon at https://127.0.0.1:<port> does not serve admin API v3. This SDK is nabedra-container-apps 1.2.2 with admin API version 3. Run an nca 1.2 release on the daemon, or use the nabedra-container-apps release line of the daemon's version (nca version).`
5. The message names the daemon version when the daemon answered one. True: F5 `0.9.0`, F6 `2.0.0`, F7 `3.1.0`, P1 `2.0.0`, P2 `0.9.0`, P3 `1.2.2` (6 of 6), and L1, L2, L3, L2b, L2c (`1.2.2`, 5 of 5). F4 and L0 got no version from the daemon and the text says none ("... does not serve admin API v3", no "reported" sentence). Example, F6: `... serves admin API version 4. The daemon reported nca 2.0.0. This SDK is nabedra-container-apps 1.2.2 with admin API version 3. Run an nca 1.2 release on the daemon, or use a nabedra-container-apps 2.0 release with this daemon.`
6. The message names the version to use. True by the rule above: every refused case (F4 to F7, P1 to P3, L0 to L3, L2b, L2c: 13 of 13) holds "Run an nca 1.2 release on the daemon"; F5, F6, F7, P1, P2 add "use a nabedra-container-apps 0.9 / 2.0 / 3.1 / 2.0 / 0.9 release", and F4 and L0 add "use the nabedra-container-apps release line of the daemon's version (nca version)". The numbers are release lines, not full releases: the SDK cannot know which releases exist, and the rule accepts a line (see the judgement). A stricter reader who wants an exact release number would call this false.
7. No request after the compatibility read, and the same error from a second call. True, 7 of 7 refused cases (F4 to F7, P1 to P3): after the first call the log holds exactly `GET /v3/info`; a second `status()` and then `apps.list`, `machines.list`, `secrets.set` and `watch` raise the same class, code and text, and the log still holds 1 request after all five. Every request has `X-NCA-API-Version: 3`, none is outside `/v3/`, none is a machine listing.
8. A `410 incompatible_api` answer to a later call raises the same error. True, 4 of 4 (L0 handshake, L1 read, L2 write, L3 stream): exactly `UnavailableError`, code `incompatible_api`, text naming the SDK version, the daemon version (L1 to L3) and `Run an nca 1.2 release on the daemon`; the 410 call is 1 request (no retry); the next two calls raise the same error and send 0 requests (4 of 4). This was false in the first attempt on the version to use (0 of 4).
9. The accidental case, on purpose. True, L2b (value `b`) and L2c (value `api`): the write reached the endpoint with the value in its body (1 write request each); the error is exactly `UnavailableError` with `code` `incompatible_api` unmangled (the first attempt read `incompati***le_api`); a second write, `status()` and `apps.list()` raise the same error and send 0 requests more (the client is unusable); the daemon's quote is hidden: the text reads `... another version The rejected value was "***". The daemon reported nca 1.2.2. This SDK is nabedra-container-apps 1.2.2 with admin API version 3. Run an nca 1.2 release on the daemon.`, and `value was "b"`, `value was "api"` and the request id `rq-<value>-z` occur in none of `str`, `repr`, `args`, `message`, `path`, `request_id` (0 leaking fields in each). Note that the SDK's own words, which contain `b` ("nabedra") and `api`, are intact: only the daemon's text is masked.
10. Live cluster: three Docker machines (controllers m1, m2, m4, worker m3; `nca cluster status`: 3 voters, 4 machines) on `nca-99c364ed`. `nca version` on each controller prints `nca 1.2.2 (admin API v3)`, and `nca --json version` gives `{"api_version": 3, "version": "1.2.2"}`. The SDK of this clone, in the client container, fresh `Cluster` per controller, wrapping `Transport._call`: the first call `status()` succeeds on m1, m2 and m4 (3 of 3); its requests are `GET /v3/info`, `GET /v3/cluster/status` (3 of 3); the learned `daemon_version` is `1.2.2` and `api_version` 3, equal to `nca version` on each (3 of 3).

Negative control (`rerun/control/run.log`): a copy of `sdk/python/src` in `~/nca123/rel/mut-PYCMP-001/src` (`cp -rL`) with the one `if (` of `Transport._ensure_handshake` made `if False and (` (the diff is in the log); no Rust build. The same check: 105 expectations, 93 true, 12 failing, exit code 1. The failures are exactly the predicted ones: F5, F6, F7, P1, P2, P3, each failing "raises exactly UnavailableError: no exception: the call proceeded" and "no request after the first call but the compatibility read: GET /v3/info GET /v3/cluster/status" (the record's 2.0.0 case is F6). S1 to S3, F4, L0 to L3, L2b and L2c are as in the product run (they do not go through the line that was removed). `git diff -- sdk daemon aws-handler` of the clone after the run: 0 lines.

Cleanup: `live clean`, then 0 containers, 0 networks, 0 volumes with the prefix `nca-bl-pycmp001`; `~/nca123/rel/mut-PYCMP-001` and `~/nca123/live-nca-bl-pycmp001` removed.

## Product defects

None found against the record. One cosmetic point, not a failure: for P3 (a `1.2.2` daemon that reports admin API 4) the text says "Run an nca 1.2 release on the daemon" although the daemon is already a 1.2.2; it names the daemon's version just before, so the reader can tell (`_transport.py`, `_incompatible`).

## Not observed, and limits

- A real 1.0.0 or 1.1.0 daemon: the cases are scripted answers; no 2.0.0 binary exists. The record's own case list was followed.
- The worker (m3) was not contacted: the record says 3 controllers. No live `410` (the real daemon sends it only for a mismatched `X-NCA-API-Version`, which this SDK never sends).
- The version to use is a release line (`1.2`, `2.0`), never an exact release such as `1.2.2` for the daemon; judged by the rule above, which the record's words allow but do not state.
- The negative control is the one the record names (no version check). L2b and L2c have no control of their own in this run; the failure they catch (code mangled to `incompati***le_api`, client left usable) is the first attempt's L2 on the SDK before the fix, in `assets/PYCMP-001/cases.json` and `assets/PYCMP-001/rerun-L2/`.
- The reading of an API integer other than 3 for F5 to F7 (2, 4, 5) was fixed in the first attempt; P1 to P3 cover the two dimensions on their own.

## First attempt, on `nca-99c364ed` and the SDK before the fix #329 (history)

SDK tree sha256 `208033a9b0678bed5ac349fe387fb6e04e7331c01c97bf40d3d59ad924636727`. 140 expectations, 10 failing in the first run; after a rerun of L2 (a harness fault: the value `b` was masked inside the code `incompatible_api`), the product failed 5 expectations: the 404 case (F4, a 1.0.0 daemon) named no SDK version ("... does not serve admin API v3. Use a matching 1.2 daemon."), and the `410 incompatible_api` answers of L0, L1, L2, L3 named no version to use. Sentences 1 to 3, 5, 7 and the live part were true; the control (the same `if False and (`) failed 12 more expectations in the same six cases. Side finding: a secret value `b` mangled the code through masking and the client stayed usable. All three are what #329 fixed; the data are in `assets/PYCMP-001/` (outside `rerun/`).

End of work: load average 3.35, 7.57, 9.56 (1, 5, 15 min).

## Verdict

PASS at the second attempt, after one fix (#329).

- A daemon of the same major works whatever its minor and patch (3 of 3). A 1.0.0, 0.9.0, 2.0.0 or 3.1.0 daemon raises `UnavailableError` with code `incompatible_api` after 1 request, and later calls raise it with none. The cases are the record's, moved from SDK 1.1.0 and `/v2` to SDK 1.2.2 and `/v3`.
- All 13 refusals now name the SDK version and a release to use, and the daemon's version when it gave one. "The version to use" is a release line such as 1.2, because an SDK cannot know which releases exist.
- The first attempt missed these names in five texts. It also showed that a secret value such as `b` hid the error code from the SDK. Both are fixed.
- The first call works against all three live controllers, and the version it learns is the one `nca version` prints.
- The control without the check goes on against the 2.0.0 daemon.
