# PYFT-009: expectations, fixed before the first run

Record: a `watch` reconnects after any break with the cursor of the last event it yielded, with no gap and no repeat, within the
budget of v2.md 6.2. Reading: `/v2/events` is `/v3/events` (README table); v3.md keeps the transport rules of v2.md (line 9),
and v2.md 13.1 says the `Watch` "reconnects with `cursor` = the last delivered `id` ... within the 6.2 budget". The tables lack
nothing else for this record. No number is changed.

## What the code does (read from `sdk/python/src/nabedra_container_apps/events.py` and `_transport.py`, before any run)

- `Watch._open` sends `GET /v3/events?follow=true[&types=..]&cursor=<last>` with `retry=False`: one attempt per call of
  `Transport.stream` (the watch's own loop counts the attempts). The stream request says `Connection: close` and its
  connection is never returned to the pool.
- A break (EOF, reset, TLS close without the final chunk, an unfinished line, 45 s without any line) or a clean end of the
  body makes the watch reconnect. A line cut in the middle is never parsed (only a whole line is yielded); the last
  yielded id is the cursor of the next request. An event with `id <= last` is dropped (a second safety, `events.py:347`).
- Budget (`_reconnect`): attempt 1 goes out at once; after the k-th failed attempt the watch waits `0.5 * 2^(k-1)` s
  (0.5, 1, 2, 4; 8 s is the cap) times (1 + U(0, 0.2)); after the 5th failed attempt it raises. So 5 attempts, 4 waits,
  7.5 s to 9.0 s of waits in all, and no further request afterwards. The window is 300 s from the break: a wait that would
  end past the window raises at once; each attempt is bounded by the client `timeout` (default 30 s) and by what is left of the window.
- Budget start: `_attempts` and the window are reset when a stream delivers an event (or stayed open 45 s). A stream
  that opens with HTTP 200 and ends with no event is a failed attempt (the next one waits). I read "A successful reconnect starts
  a new budget" as: a reconnect that yields an event. The other reading (HTTP 200 alone) would let a server that
  answers 200 and hangs up loop with no wait; the SDK's docstring (decisions 34 and 41) and this check use the first reading.
- Error class when the budget ends: `TransportError` for refused, reset or EOF; `UnavailableError` after a `503`.
- Free resend (#354, commit 71a7f8cf): inside one `Transport._call`, a request sent on a reused kept-alive connection that
  dies with 0 bytes of answer is sent once more on another connection, at no cost: it is not an attempt, has no wait and does
  not change the class of the final error. **Does it apply to a watch?** Not to the watch's own streams: they are
  `Connection: close` and never reused. It applies to a reconnect attempt only when the client's pool holds an idle
  kept-alive connection (the first stream of a watch reuses the one the handshake made; a client that also makes other calls
  keeps one) and that connection turns out dead before any answer byte; `_call` runs once per attempt (`attempts=1`), so
  the free resend can happen at most once per attempt. **How I count:** an attempt is one call of `Transport.stream` (the wrapper
  in the check counts them), which is also one group of requests with no wait inside; a free resend adds a request to the
  group and no attempt. A request is a group member when it follows the previous one by less than 0.4 s (the shortest wait is 0.5 s).
  A lone watch (the usual case, and the live runs) never makes a free resend; the scripted case R4 makes one.

## Scripted part (`check.py`, `shared/endpoint.py`, real schedule, no clock patched)

S1. Cut after n events (n = 1, 2, 3), 20 seeds each, as `for` and as `async for`: 120 runs. A seed fixes the first cursor C (1,000
    to 9,000), the log (8 to 16 events, dense ids for even seeds, ids 1 to 3 apart for odd seeds, a keepalive empty line
    between events for seeds divisible by 3) and the way each stream ends: the k-th stream ends as
    `["fin", "reset", "tls", "clean"][(seed + k) % 4]` (TCP FIN without TLS close, TCP RST, TLS close_notify without the final chunk, a
    well-formed end of the body). Expected for every run: the watch yields exactly the ids of the log after C, in order, 0 repeats,
    0 gaps, then the consumer closes it; the requests are `GET /v3/events` with `follow=true` and the cursors
    `C, id(n-th), id(2n-th), ...` (the last id yielded before each cut), `ceil(L/n)` requests in all, the first stream ends at the cut
    and every reconnect follows the cut by less than 0.4 s; every run is over in 3 s. The 20 seeds give the same result in structure: 0 failures.
S2. Cut in the middle of a line, 20 seeds, both modes (40 runs): the first stream carries n complete events (n = 1 to 3 by seed) and then a
    part of the next line at a byte offset chosen by the seed from the whole range (one byte of the line up to the whole JSON without its
    newline; also inside a chunk-size line for seeds divisible by 7), and ends by FIN or RST. The partial line is never yielded. Same expectations as S1;
    the reconnect cursor is the id of the last complete event.
S3. Idle cut (what a proxy does to an idle connection): 6 seeds (3 sync, 3 async): events at 0 s and 0.5 s, a keepalive line at 1.0 s (even seeds), the connection hung up at 1.5 s by FIN (even) or RST (odd).
    Same sequence expectations as S1 with n = 2; the first reconnect follows the first request by 1.5 s plus less than 0.4 s.
S4. Refusing endpoint, real schedule. After the first event the endpoint (a) closes its listener (ECONNREFUSED), (b) accepts and hangs up
    before any answer byte, (c) answers 503 `unavailable`. Expected: the iteration raises `TransportError` for (a), (b) and `UnavailableError` for (c) (the class of v2.md 6.2
    for 503); exactly 5 calls of `Transport.stream` after the break, the first less than 0.4 s after the break, the next ones after
    waits in `[b - 0.02, 1.2 b + 0.25]` for b = 0.5, 1, 2, 4; the raise 7.5 to 9.75 s after the break (limit 12 s); the cursor of all 5 is the last yielded id;
    0 requests in the 1.5 s after the raise; one more `next()` raises `StopIteration`, opens no connection.
R4. As (b) with a dead pooled connection: the client has made another call, the pooled connection is answered with nothing on its next
    request. Expected: 5 attempts by the wrapper, 6 requests to `/v3/events` after the break (the first attempt makes 2 requests less than 0.4 s apart), the same waits
    as above, `TransportError` within 12 s.
S5. A reconnect that succeeds at attempt 3: break after event 1, attempt 1 gets EOF, attempt 2 gets 503, attempt 3 gets a stream with event 2 and 3 and a FIN, then every
    request gets EOF. Expected: 9 stream calls in all (1 + 3 + 5): the 3 reconnect attempts have cursor id(1), the 5 after the second break have
    cursor id(3); the first of the five follows the second break by less than 0.4 s and the next ones by the waits above (the budget
    started again: with the old count only 2 attempts would be left); the iteration yields exactly ids 1, 2, 3 and raises `TransportError`.
S6. A reconnect that opens (HTTP 200) and delivers nothing before it ends: 6 times in a row. Expected (the reading above): 5 reconnect attempts with the schedule of S4, then `TransportError`; the 6th is not made.
S7. The 5 minute window, with `Cluster(timeout="120s")`: after the first event and a break every reconnect request is never answered. Expected: 3 attempts (starts at about 0, 120.5 and 241.5 s), `TransportError` 300 s after the break (299 to 302 s), no 4th.

## Live part (`live.sh`, `live_watch.py`; cluster of 3 controllers m1, m2, m4 and a worker on binary `nca-99c364ed`)

Every watch goes through a byte-for-byte TCP forwarder of the harness (one per controller; the SDK still verifies the controller's own
certificate for the controller's address, because the connection is redirected inside the process by address). The forwarder logs every connection (open, close, bytes, who ended it) and
is what counts reconnections; it cuts only on command (RST, FIN, idle for 8 s).

L0. Driver: apps with `scale=0`, one write a second, cycle create, update, remove (one event each; checked in a first probe of 12 writes, before the run); runs until the raw log holds at least 300
    events after C and 300 s have passed. A write that fails is retried on the next second's turn on another controller; the number of events comes from the raw log, not from the driver.
L1. Run A: the watch on controller m1 (W1), from cursor C = the last id when it starts; the daemon of m1 is restarted at about 70 s (`systemctl restart nca`), 200 s (`systemctl restart nca`) and 250 s (`systemctl kill -s KILL nca`; systemd restarts it after 2 s); the forwarder of m1 resets all
    connections at about 40 s and 120 s (TCP RST) and, in a quiet window of 25 s at about 160 s (the driver writes nothing), cuts a connection that was silent for 8 s (idle cut; the daemon's keepalive is after 15 s, so every connection is cut in the window).
    Reference: a second watch (W2) from C on a controller that is not m1, is not the leader when the run starts and is never restarted, and whose forwarder logs exactly one connection for the whole run; and the raw log, all pages (`GET /v3/events?cursor=C&limit=500` and `next_page_token`).
    Expected: ids(W1) == ids(W2) == ids(raw log up to the last id read) as lists (same length, same order, 0 repeats, 0 gaps), in the other controllers' watches too;
    forwarder connections of W1: at least 3 + 2 + 1 = 6 after the first (3 restarts, 2 RST, at least 1 idle cut); W1 never raises; every gap between a break and the next successful stream is below 20 s except the restarts, below 30 s (the daemon needs about 5 to 10 s).
L2. Run B: the same driver and the same watches, plus a watch on every other controller (so that a restarted controller has a watch on it); no proxy cut; 3 restarts of the controller that leads at that moment, at about 70 s, 200 s and
    250 s, the first two by `systemctl restart nca`, the third by `systemctl kill -s KILL nca` (the leader is read from `cluster status` right before). W1 is on m1. W2 is the watch on a controller that was not restarted in the run (the lowest of m2 and m4 that qualifies); if both
    were restarted, no uninterrupted second watch exists in that run and the record's second watch is reported as not obtained.
    Expected: every watch equals the raw log (same sequence); the reconnections of each watch are counted from its forwarder (a watch on a controller that was restarted: at least one per restart; W1 on m1: only when m1 led); I report the number for each run and watch
    and the sum over both runs, with the precondition "at least 6 reconnections in all".
L3. Control (live): the mutant SDK (reconnects with the cursor it started with, and does not drop an id it has seen) as W1 on the same cluster: 100 s, a RST of its forwarder every 20 s. Expected: W1's list is not equal to the raw log (it holds ids twice).

## Negative control (scripted)

M1: `Watch._open` always sends the cursor the watch started with (`C`), as the record names. M2: M1 and also without the line that drops an id that was already yielded. The same `check.py`, every run capped at 3 s (the real SDK takes under 1 s).
Expected: M2 fails the S1 to S3 runs with repeated ids (a list with an id twice); M1 fails them too, by a different symptom (the SDK's own drop hides the repeats but nothing new arrives: the watch gives up after 5 attempts with `TransportError`, or the cap ends the run with fewer ids than the log).
The control of record is M2 (its failure is "repeats events"); M1 is reported as an extra.

## Not expected to be covered

- A break at the TLS level that is not a TCP close (TLS alert) is not made.
- Leader changes without a restart of the daemon are not made (a network cut between controllers).
- Python 3.14 only (the one `python3`).
