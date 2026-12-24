# VING-002: what is observed and what counts

The row is in [ingress.csv](../../rubrics/ingress.csv), the readings in [READINGS.md](../../../READINGS.md).
Run with `scripts/aws/check run VING-002` (`aws.sh`, the timed machine). The product runs all six sentences, then
the control, the release build of 1.2.5 (`5deee38c`), runs (1), (3) and (5). A product cluster must serve through
`nca-ingress@N` with no Caddy, a control cluster through Caddy, or the run stops.

## The set-up

| The row says | Here |
| --- | --- |
| 3 machines, 1 of them ingress | Containers with systemd on one AWS machine, all controllers. `m1` (`nca setup`) is the only ingress |
| The app under load | `web`, 3 replicas, `app.test` (HTTPS, uploaded certificate) and `plain.test` (HTTP only). Its pod ends well: on `SIGTERM` it serves 1 s more and then finishes what it has |
| WebSockets on another app | `ws`, 2 replicas, never rolled out. 10 over `ws://`, 10 over `wss://`, one message a second each, the echo awaited 5 s |
| 500 requests a second on new and on kept connections | 500 on new **and** 500 on 150 kept ones (the stricter reading). A third each HTTP/1.1, HTTP/1.1 over TLS, HTTP/2. One in ten takes 150 ms, so requests are always in flight |

## What a failed request is

Every request is a `POST`, which nobody may send twice on its own. It fails when the answer is not `200` with its
own number within 10 s. One try, with these two exceptions:

| Case | Counted as |
| --- | --- |
| The server's `GOAWAY` (or `REFUSED_STREAM`) says the stream was never processed | Sent once more (READINGS.md). Failed only if the second try fails. Printed as `resent after GOAWAY` |
| The connection was seen closed before a byte of the request was written | Sent on a new connection. The close itself is judged, below |
| `Connection: close` on an answer, or `GOAWAY` without an error, then the close | Announced. Not a cut. Printed as `announced closes` |
| A kept connection closes between two requests with neither | `cut without notice`: fails "0 connections are refused or reset" and the phase |
| A request on a kept connection that had served before meets the close and gets no byte of an answer | `crossed`: a failed request (a `POST` may not be repeated, RFC 9110 9.2.2). Also printed by itself, for a reader who reads it otherwise |

## The sentences

| Line | Sentence | PASS means |
| --- | --- | --- |
| `quiet` | (the harness) | 240 s with nothing changed: no failed request, no cut, all 20 WebSockets open, at least 950 requests a second. Without it no other line counts |
| `(1)` | 60 routes added and removed one at a time | 60 adds seen answering `200` and 60 removes seen answering `404`, each within 60 s, and nothing lost meanwhile |
| `(2)` | 10 rollouts of the app under load | 10 deployments `ready` (240 s each), the load saw 10 new versions answer, nothing lost |
| `(3)` | 10 certificate uploads for its domain | 10 new leaves, each seen in a handshake within 60 s of the upload, nothing lost |
| `(4)` | `systemctl restart nca` 3 times and the daemon stopped for 60 s | On the ingress machine; a new `MainPID` each time; `inactive` for the 60 s; nothing lost |
| `(5)` | The ingress replaced by a build with another version 3 times | On the ingress machine: the other binary, back, the other (and back once more). The serving process runs that file (1.2.6), or `nca-caddy` runs that image (1.2.5) |
| `(1)-(5) ...` | 0 requests fail, 0 connections refused or reset, all 20 WebSockets echo every message | The sums over the five phases, all five run |
| `(6)` | Killed with `SIGKILL` 3 times: a new connection is never refused and gets its answer within 2 s | A new process each time; no connection refused in the phase; no answer on a new connection later than 2 s; none fails unless a kill fell between the opening of its connection and its failure (100 ms of slack on each side); one that never got a connection is never excused. A request or a WebSocket that had to open a connection is on a new one, whichever client it was. What was on the killed process is lost with it and only printed |
| `negative control` | The release build of 1.2.5 fails at least one of (1), (3), (5) | At least one of those lines is `FAIL` while its `quiet` line is `PASS` |

"Nothing lost" in a phase: no failed request, no cut without notice, no WebSocket cut, silent or refused. A phase
that lost nothing but did not do all it should, or ran under 900 requests a second, is `NOT OBSERVED`.

## (5) and (6) on each side

| | 1.2.6 | 1.2.5 |
| --- | --- | --- |
| (5) | The product built as 1.2.7 (`next-version.patch`) is put at `/usr/local/bin/nca` on all three machines and `nca` restarted (machines refuse a peer of another version outside a running update): the daemon's own path to a process of its version (`become_current`). Counts when `/run/nca-ingress.serving` has risen and that process runs that very file | Another version of its ingress is another Caddy: the same binary with `caddy:2.11.3` replaced by `caddy:2.11.2` in its bytes, so the daemon replaces the container as an update with a new image does |
| (6) | `systemctl kill -s KILL nca-ingress@N` of the serving process | `kill -9` of the `caddy` process. Not part of the control; it only shows that the harness sees a refusal |

`helpers/VINGSMOKE-2/` runs a little of everything to show that the harness works. It judges nothing.

## Trial on 1.2.5 (2026-12-24, the timed machine, 17 minutes; not an attempt of the record)

`quiet` PASS: 239,834 requests in 240 s, nothing lost, 4,780 of 4,780 echoes.

| Phase | Failed requests | Cut without notice | WebSocket events | Verdict of the line |
| --- | --- | --- | --- | --- |
| (1) 120 route changes | 93 of 96,001 | 11,251 | 1,121 | FAIL |
| (2) 10 rollouts | 0 of 161,000 | 0 | 0 | PASS |
| (3) 10 certificate uploads | 8 of 43,001 | 940 | 110 | FAIL |
| (4) 3 restarts, 60 s down | 0 of 143,986 | 0 | 0 | PASS |
| (5) Caddy replaced 4 times | 2,885 of 104,012 | 337 | 88 | FAIL |
| (6) Caddy killed 3 times | 5,590 connections refused | 403 | 186 | FAIL |
