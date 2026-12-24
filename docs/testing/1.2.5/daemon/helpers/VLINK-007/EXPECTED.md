# VLINK-007: what the check expects (fixed before the first run)

Record: `docs/testing/1.2.5/daemon/rubrics/performance.csv`, VLINK-007. Nothing below is changed after a
result has been seen.

## Texts that do not say the same, and what is checked

1. **When the next call follows an empty answer.** Record: "the cluster asks again 2 s after an empty
   answer". Plan 1.2.5 section 4 and `docs/api/v3.md`: the next waiting call "starts 2 s after the last one
   started" (v3: "2 seconds after that call started"), "or at once if the website held it longer". The two
   differ by the time the call itself takes. Checked both ways on an idle link of a website that answers at
   once: (a) record's words, seen from the website: from sending an empty answer to the arrival of the next
   call, 2.0 s +/- 0.2 s; (b) plan's words: from one arrival to the next, 2.0 s +/- 0.1 s. A call here costs
   about 3 one-way delays (TCP and TLS set-up, because the fixture's website keeps no connection) so (a) is
   expected to be shorter than (b) by about 50 ms of round trip.
2. **"Immediately".** The record gives no number. Checked: the next call that asks (`wait` > 0) arrives at
   the website within 300 ms of the website sending the answer that held requests (first kind and second), or
   the answer of a held call (second kind). The floor on this fixture is about 100 ms (25 ms for the answer,
   75 ms for a new connection to be accepted); 300 ms is far from the 2 s pace.
3. **"An answer is sent as soon as it is ready".** No number either. Checked: for every request, from the
   website sending it to the arrival of the call that brings its answer, at most 400 ms, on both kinds
   (floor about 100 ms plus the time the request takes on the cluster).

## Fixture

- Product: `~/nca127/rel/nca-125-5b6b96b6` (release build; product code equal to `8a44782f`).
- `helpers/shared/cluster.sh up --controllers 3 --workers 0 --token a` (scope admin): 3 machine containers of
  4 CPUs and 4 GiB, all controllers. Prefix `nca-l7`, subnet `172.31.187`, platform `198.18.187`.
- One app `web`, 2 pods, deployed with the direct API before any measuring, so that `GET /v3/apps` answers
  something. No other load.
- `cluster.sh fw delay 25`: netem of 25 ms on both interfaces of the firewall, so 25 ms each way between
  cluster and website and none among the machines. Seen from a machine as the TCP connect time to
  `platform.test:443` (expected 45 to 80 ms) before the first counted part.
- The website's two kinds are its switch `mode`: `at_once` for (1) and the first idle part, `hold` (up to the
  cluster's `wait`, 30 s) for (2) and the second. One link, one website. The mode is switched on the running
  link; (2) starts after a held call is seen and 10 s more.
- Order: direct timing, (1), idle of the first kind, switch, (2), idle of the second kind, then the control.

## Before each counted part

1-minute load below 8 (checked every 30 s, up to 15 minutes, then run and say so) and no compile job
(`pgrep -af 'cargo|rustc'` shows nothing but an idle `sccache` server, which is not a compile). `uptime` and
the `docker ps` names are recorded. During the parts the load and the compile jobs are sampled every 10 s.
`~/nca127/bin/quiet` is held from the first gate to the end of the last run.

## Definitions and bounds

- **Time of a request**: the website's `latency_ms`, its monotonic clock from queueing the request (the
  moment it has it) to reading the call that brings the answer.
- **The 100 requests**: `GET /v3/apps` through the link, one at a time. The next is queued a pause after the
  previous answer, uniform in [3, 6] s from `random.Random(20261222)`: the same pauses for (1), (2) and the
  control.
- **Failed**: no answer within 60 s, or a status other than 200, or a body that does not list the app. A
  failed one ranks as infinitely slow. Expected: none.
- **Percentiles**: nearest rank of the 100 times: p50 the 50th, p95 the 95th smallest.
- (1) p95 <= 3.0 s. (2) p95 <= 0.5 s. Minimum, p50, p95, maximum reported for both.
- "when the request itself takes less than 100 ms on the cluster": 100 `GET /v3/apps` with the admin key
  straight to a controller from the WSL host (new TLS connection each, no delay), maximum below 100 ms.
- (3) Idle part: 300 s from a mark set 5 s or more after the last answer; counted are all calls (of any
  kind) that arrive at the website in [mark, mark + 300 s). First kind at most 150, second at most 12. A call
  already held at the mark is reported beside the count. Valid only if the link is `connected` before and
  after and every call in the window got 200 (a failing link backs off, which would lower the count).
- "A link that is idle makes at most 30 calls a minute": each of the five 60 s bins of the idle window holds
  at most 30 calls, both kinds. The largest number in any sliding 60 s window is reported beside it.
- "On a website that holds the call open ... the cluster waits for it": in the second idle part every call
  that ended was held 29 to 31 s, none was closed by the cluster (`client_gone`), and each got 200.
- At no time more than 2 calls of the link in flight, and no `violations` in the website's state (reported;
  not a sentence of this record).

## Negative control

`control.patch` on `origin/release/1.2.5`: `IDLE_PACE` is 10 s and it applies after every waiting call, also
after one that brought requests ("always waits 10 s between calls"). The call that brings answers stays
immediate. This is the weakest reading that fits the words: a build that also delays the answer's call can
only be slower, so if this one fails (1) the stronger one does too. Run: the binary of all three machines is
replaced, the daemons restarted, the website answers at once, same delay, the 100 requests of (1). Expected:
p95 above 3 s. One run.
