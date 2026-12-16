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
