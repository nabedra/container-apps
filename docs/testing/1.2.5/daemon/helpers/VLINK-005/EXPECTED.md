# VLINK-005: what the check expects, fixed before the first run

Record: `rubrics/cluster_link.csv`, VLINK-005, "A broken link comes back by itself". Product: `release/1.2.5`
at `8a44782f`, release build `~/nca127/rel/nca-125-5b6b96b6` (no difference in `daemon`, `sdk`, `scripts`,
`aws-handler` between `5b6b96b6` and `8a44782f`). One full run, one control run. Nothing below is changed after
the first run.

## Readings

1. **Scenario 5, "the three controllers are restarted at once".** The record does not say whether the daemons or
   the machines restart. Checked here: the three controller **machines** are restarted at once
   (`docker restart` of each machine container, the three commands started together), the harder of the two,
   because it includes the boot. T0 is the latest `State.StartedAt` of the three containers. The fixture README
   suggests restarting the daemons; that is not what is run.
2. **The website** answers every call at once and keeps no connection open (the website of VLINK-001, the
   fixture's default). "A `GET /v3/apps` waiting for the cluster at all times" is the fixture's `feed`: one
   `GET /v3/apps` is always queued; the next is queued when the one before is answered. It runs from at least
   10 s before each fault until that scenario's observation ends, and is stopped between scenarios. Its `before`
   is 1 h ahead, so that no request expires during an outage.
3. **"The next answer arrives"** means an answer with status `200` to such a `GET /v3/apps`, as the website
   receives it. Time of an answer: the arrival at the website of the call that carries it.
4. **Pauses.** The record's pass criteria say 1 s to 31 s, its specification "from 1 s to at most 30 s", the plan
   and the code 1, 2, 4, 8, 16, then 25 s. The criterion is judged at 31 s; anything above 30 s is reported too.

## Fixture

3 controllers (`m1`, `m2`, `m3`) and 2 workers (`m4`, `m5`, label `pool=app`, both ingress) from
`helpers/shared/cluster.sh`, prefix `nca-l5`, cluster network `172.31.185.0/24`, platform network
`172.31.195.0/24`, behind the fixture's firewall. `nca setup <token>` with scope `admin`. App `web`: 2 pods,
`requires pool=app`, one on each worker (precondition), route `web.test`. The request client of the fixture asks
it 10 times a second through the ingress of `m4` from inside the cluster's network for the whole run; a request
failed when it did not end in `200` within 2 s.

## Before each scenario

All 5 machines `active`, 3 voters, `web` has 2 ready pods (one on each worker), the link `connected`, the feed
answered for at least 10 s, 1-minute load below 8 (wait up to 30 minutes, then run and say so). `uptime` at the
start and the end.

## Bounds, per scenario, each run once

D is the time from the start of the scenario's clock to the first `200` answer that arrives after the event
that ends the clock's condition. G is the longest time between two consecutive `200` answers in the window.

| # | Fault | Clock starts | D is the first answer after | Holds when | Window |
|---|---|---|---|---|---|
| 1 | `kill -9` of the daemon of the machine the website heard last (also checked to be the raft leader) | just before the kill command | the kill command returned | D <= 15 s and G <= 15 s | 60 s |
| 2 | that machine loses its network, nothing closed (`cluster.sh isolate`) | just before the command | the command returned | D <= 15 s and G <= 15 s | 60 s |
| 3 | website stopped (connections refused) for 600 s, then started | just before the start of the website | the same moment | D <= 35 s; pauses as below | up to 150 s after |
| 4 | website answers `500` for 120 s, then `401` for 120 s, then normally | just before the switch back to normal | the same moment | D <= 35 s; reasons as below | up to 150 s after |
| 5 | the three controller machines restarted at once | T0 (reading 1) | T0 | D <= 60 s | up to 180 s after |

In scenario 1 and 2 another machine must be the one that calls afterwards at the first answer (2), or the
takeover is recorded as it happened (1: systemd restarts the killed daemon after 2 s).

**Pauses (3).** From a packet capture at the firewall: every TCP connection attempt (first SYN per source port)
from the cluster to port 443 of the website, sent while the website was down and not accepted. Every time between
two consecutive attempts, and between the last refused one and the first accepted one, is in [1.0 s, 31.0 s]; the
time from the stop to the first attempt is at most 31 s. All attempts of all machines are counted together.
The sequence is reported.

**Reasons (4, and 3).** `nca link list` on `m1`, every 10 s in (4) and every 60 s in (3). Every listing from 35 s
after a switch shows the link `failing` with a reason that names it: `500`; in the `401` period that the
website refused this cluster's key (`401`); in (3) `Connection refused`.

**After each scenario.** The link has the same ID and scope as after setup. Every call that carries a key since
setup carries the same key (one SHA-256). No request to the app failed between the start of the scenario's clock
and the end of its observation (the whole run's failures are reported too). Once the cluster is healthy again
the link is `connected`, without anyone having touched the link.

## Control

The build under test plus `control.patch` (the loop makes no call once 10 calls in a row have failed), the same
fixture, scenario 3 only. Expected: no answer within 35 s of the website's start (watched for 150 s), and the
link stays `failing`.

## Not part of this check

"Hangs" (in the specification, not in the pass criteria); a platform that accepts no packets or holds a call
without answering; failures longer than 10 minutes; a website that holds calls open.
