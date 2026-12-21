# PYFT-010: watch raises CursorExpiredError on a trimmed cursor

Python SDK 1.2.2 (admin API v3), `sdk/python/src`, parent commit `917c01bd68dabd8c095671a5632ef8a4835e384a` of branch `bl/PYFT-010` (helpers and this note are committed on top; no product file changed). sha256 over the relative names and bytes of the `*.py` files of the package: `b5d23a0006060545312509ed4b9899a9067f77a9f1ad0f8ab25767c2a12a3543`. Python 3.14.4, OpenSSL 3.5.5, WSL Ubuntu. The reading table was used only for `/v2` to `/v3` (the record's `watch` goes to `GET /v3/events`); no number was changed.

Rerun: `bash docs/testing/1.2.2-backlog/helpers/PYFT-010/run.sh` (check on this SDK, then on a patched copy). Logs: `assets/PYFT-010/run.log`, `runs.tsv`, `requests.tsv`, `control/`. The check ran once on the SDK and once on the control after one fix of the check itself (see "The check, first attempt").

## The recording of the daemon

An unmodified daemon cannot be made to trim: `event_retention` is the constant 7 days (`daemon/src/lib.rs`, no setting) and the leader trims on a 60 s tick. So the answer was recorded on a second cluster (`nca-blx`, four machines, own network) running a throwaway release build of `daemon/src` at `917c01bd` with exactly one line changed, `event_retention` 7 days to 5 seconds (binary sha256 `5a30f84712c54a3ac993c5ac3b28e3403ecf28e9a7ffd175b3cc518d4d8cd563`; the change was reverted, never committed, and the cluster and binary are removed). The product binary `~/nca123/rel/nca-a725db55` was not used for the recording. The daemon code that decides the answer (`events/mod.rs`: floor check `cursor + 1 < oldest`, `api/v2/events.rs`: refused before any stream starts) does not depend on the retention value.

After enrolment (events 1 to 8) one housekeeping tick trimmed the whole log: the first page was empty and the floor was 9. `helpers/PYFT-010/record.py` (raw HTTPS, TLS verified against the key's CA) then deployed one app to get real event lines and asked the daemon for cursors 0, 6, 7, 8, 9 (`assets/PYFT-010/daemon-recording.json`):

- cursors 0, 6 and 7: HTTP 410, `content-type: application/json`, body `{"error":{"code":"cursor_expired","message":"cursor 7 is older than the oldest retained event 9; events were trimmed after the retention period: start a new watch without a cursor","request_id":"req_..."}}`. No stream, no `X-NCA-Event-Cursor`.
- cursors 8 and 9: HTTP 200 NDJSON with `X-NCA-Event-Cursor: 8` / `9`; cursor 8 streams event 9 first. So the daemon refuses exactly when `cursor + 1 < oldest`.

Extra, not a criterion: the SDK against that same daemon (`live_watch.py`, `assets/PYFT-010/live-watch.log`): `cluster.watch(cursor=0)` and `cursor=1` both raised `CursorExpiredError` (status 410, not a `NotFoundError`) on the first `next()`, after 10 ms and 3 ms, with the daemon's message.

## The check

`helpers/PYFT-010/check.py` uses `shared/endpoint.py`. It answers `GET /v3/events` from a script with a floor it can raise: a cursor C with `C + 1 < floor` gets status 410 and the recorded body with only the two numbers of the sentence replaced; any other cursor gets an NDJSON stream of three events built on the recorded event line; a request without a cursor gets a from-now stream (header `X-NCA-Event-Cursor` and one newer event). Expectations come from the record, not the SDK code. Baselines (single runs): cursor floor-1 is accepted and yields event `floor`, floor-2 is expired, and a cut with the floor not raised resumes with the last cursor (asked cursors 20 then 23).

Each of the four combinations ran 20 times (`runs.tsv`, `requests.tsv`):

1. New watch, `next()` / `await __anext__()` and again `for` / `async for` (4 x 20 = 80 watches, floors 100 to 347, cursors 0 or floor-2 to floor-8): `cluster.watch()` itself returned without error in 2.7 to 10.2 ms, and the iteration raised `CursorExpiredError` in every one, 3.2 to 11.7 ms after the call of `watch()` (limit 2 s). Each error had status 410, code `cursor_expired`, was not a `NotFoundError`, and its message held the recorded sentence with the cursor asked and the floor. No event was yielded (0 of 80). The endpoint saw exactly one `GET /v3/events?follow=true&cursor=C` per watch (80 of 80) and no later request after 0.15 s.
2. Reconnect, `for` and `async for` (2 x 20): the stream served events C+1..C+3, the floor was raised to 1,000 and above 0.2 s later, and the stream was hung up at 0.5 s without a terminating chunk. Every run yielded exactly C+1, C+2, C+3 (60 events per mode, none past the gap) and then raised `CursorExpiredError` naming C+3 with the recorded sentence (status 410, not `NotFoundError`), 506 to 509 ms after the call. The endpoint saw exactly two requests, cursor C then cursor C+3 (answered 410, sent after the floor was raised), and none after 0.3 s: no restart from the newest event and no resumed stream.
3. One more `next()` after the error yielded nothing and opened no connection in all 120 cases.

## Negative control

`run.sh` copies the package, and in `events.py::_reconnect` makes the `except ContainerAppsError` branch catch `cursor_expired`, set `_last = None` and `continue` (restart from the newest event; the diff is in `control/run.log`; tree sha256 `0e82d5baa348dbb6ae350f1e93bf7765839e4e31269cfd269a123c402f6e4766`). The same `check.py` exited 1 with 200 failures, all in the 40 reconnect runs and none in the new-watch runs: 0 of 40 raised, each run yielded an event past the gap (for example `FAIL reconnect sync for run 1 (cursor 10, floor raised to 1000): yielded [11, 12, 13, 1501], expected [11, 12, 13]` and `cursors asked ['10', '13', None, '1501'], expected ['10', '13']`). The real package exited 0, `PASS: 0 failures`.

## The check, first attempt

The first run of `check.py` failed 60 runs on a rule I had added that the record does not contain: that one more `next()` after the error raise `StopIteration`. In the async mode it raises the same `CursorExpiredError` again (`Watch.__anext__` leaves its completed future in `_pending` when it failed), which does not violate the record (nothing is yielded, no request is made). The check was changed to accept a stop or the same error and to fail on an event or any other error; the SDK was not touched. The log counts them: sync `stop` x60, async `again` x60. The `Watch` docstring says later calls raise `StopAsyncIteration`; that sentence is not true for `async for` after an error. It is a documentation or minor behaviour difference, outside this record.

## Not observed, and limits

- The daemon was recorded on a throwaway build with retention 5 s (not 7 days), and only for a new watch (no stream broken against the real daemon). The reconnect case runs against the script, whose floor rule and body are the recorded ones.
- The break used is a server hang-up without TLS close or final chunk; other breaks (reset, timeout) were not tried.
- The recording has one request id; the scripted answers repeat that body's `request_id`.
- Python 3.14.4 only. The async runs call `cluster.watch()` on the event loop thread (it opens the stream synchronously, 3 to 12 ms here).
