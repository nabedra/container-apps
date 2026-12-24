# VING-003: what is observed and what counts as true

Written before the first run. The row and `READINGS.md` are frozen; where this file reads something they leave open, it says so.

## How it runs

`scripts/aws/check run VING-003`, the timed machine. Three machines as containers: `m1` set up (the one controller, an ingress machine), `m2` a worker joined with `--ingress`, `m3` a worker without ingress. With three controllers, 1.2.5 itself updates nothing while one is off (it keeps a majority of voters), so sentence (1) could not be set up. The start is the release build of 1.2.5 (`5deee38c`, the head of `release/1.2.5`), the move is to the checked commit, both with the machine's own test key (fixture of 1.2.4, `shared/final`). The authority is the shared ACME fixture of 1.2.6: Caddy and the daemon keep their default authority and reach the fixture by its DNS; its root is in the machines' trust store and in the image of Caddy. Let's Encrypt's staging server does not exist in the fixture. Domains: `a.nca.test`, `b.nca.test` (Caddy got them from Pebble), `up.nca.test` (uploaded, our own CA), `in.nca.test` (`https="internal"`). One app, 4 pods on `m1` and `m2` only (`requires edge=1`), so switching `m3` off moves no pod.

Each Caddy of 1.2.5 orders and answers only for itself, so the names point at `m1` until it has its certificates, then at `m2` until it has its own (its Caddy is restarted once, so that it asks the real authority again), then at both. So the two ingress machines hold different certificates and different internal roots at the start, as a 1.2.5 cluster does.

Before the update two keys are written into the node config of every machine: `ingress_caddy_stay`, the clean-up time, 150 s (1.2.5 ignores it); and `extra_acme_roots`, the root of the fixture's server and Pebble's issuing root, without which the product hands over no certificate that Caddy got from Pebble and stays with Caddy, as it should. Each Caddy is restarted after its machine's resolver is switched, and no route is deployed unless it resolves through the fixture, so that it never asks a real authority. `VING3SMOKE-1` runs every part once with the control build and short waits; it judges nothing.

Load (`load/main.go`), from the test machine to each ingress machine and domain: 100 POSTs a second on new connections (half HTTP/1.1, half HTTP/2), 10 a second on two kept HTTP/1.1 connections and 10 a second on one kept HTTP/2 connection. The row asks for 10 on kept connections; we send 10 for each of the two protocols. A request on a kept connection stays 120 ms in the pod, so a connection that is cut has a request open most of the time. Nothing is sent twice, except what Go's HTTP/2 client repeats when a `GOAWAY` says a request was never processed (the reading for VING-002, used here too).

A request counts as failed on any error, a status other than 200, a body other than 1,024 bytes, a certificate that does not verify, or 10 s without an answer. A kept HTTP/1.1 connection that ends with no request on it is allowed and counted apart; one that ends with a request open is a failed request (`cut`), except in the case of reading VING-003 (3): Caddy stops and closes an idle connection while the request is on its way. The judge takes a failed request for that case only when all of this holds, and prints each one: it was on a kept connection whose last answer was Caddy's; the client got no byte of an answer; it was under way while Caddy was being stopped on that machine (its Docker's `kill` and `die` events, 1 s either side); the pods' logs do not have its `X-Check-Id`; and they do have an earlier request of the same stream, so they cover that moment.

An answer is Caddy's when it carries `Via` or `Server` naming Caddy (section 7 of the plan: ours carries neither).

## Before the move

| Line | Counts as true |
|---|---|
| `start.cluster` | 3 machines report 1.2.5; `nca-caddy` runs on `m1` and `m2` and not on `m3` |
| `start.certificates` | In the steady window each ingress machine shows one serial per domain, signed by Pebble (a, b), our CA (up), its own Caddy root (in), and every answer is Caddy's |
| `start.clean` | At least 600 s: 0 failed, every one of the 24 streams at 99% of its rate or more in every second, no new-connection request over a used connection |
| `judge.restart` | `docker restart` of Caddy on `m2`: failed requests on new connections of `m2` above 0, none on `m1` |
| `judge.kill` | `SIGKILL` of Caddy on `m2`: the same, and at least one failed request on a kept connection of `m2` |

## The sentences of the pass criteria

| # | Sentence | How it is observed | True when |
|---|---|---|---|
| 1 | "With the third machine off, the other two run 1.2.6 and Caddy still serves after 5 minutes." | `m3` stopped, update published and started; 300 s after `m1` and `m2` report 1.2.6 (the leader's task runs once a second, so this is 300 chances to switch), an observation | `m3` off, both on 1.2.6, `nca-caddy` running on both, and no answer on a new connection since the update started came from anything but Caddy |
| 2 | "With it back and updated, both ingress machines serve through ours within 10 minutes." | Time of the last Caddy answer on a new connection of each ingress machine, from the moment `m3` reports 1.2.6; `ingress.json` | At most 600 s on each, answers of ours after it, `ingress.json` phase `ours` |
| 3 | "From start to end no request on a new connection fails, and a kept connection is only ended between two requests." | The load from `move-start` to `end` (after the clean-up) | 0 failed on new and kept but the printed cases of reading (3), every stream at its rate (a gap would hide a failure) |
| 4 | "Pebble's log shows no order after the update started; the two automatic domains keep their serial numbers; the client that trusted the internal root of the ingress machine with the lowest ID still trusts what both present." | Orders in the fixture's log between `update-start` and `end`; serials and roots of every handshake. Positive controls: each Caddy reaches the authority when the move begins, and after `end` one more route is deployed and its order must be in the log; else the sentence is `NOT OBSERVED` | No order; for a and b (reading VING-003 (4)) both machines present after the move the serial that lasted longest before it (plan 6: "the one that lasts longest wins"); both present `in` under `m1`'s root; `up` keeps its one serial |
| 5 | "With the clean-up time shortened by its test setting, both containers, both images and `/var/lib/nca/caddy` are gone from every machine." | Observation before the move and after twice the shortened time | Before: both ingress machines had the two containers, images and the directory. After: no container or image of Caddy or CoreDNS and no directory on any of the three |
| 6 | "In a second cluster one certificate that Caddy held is made unreadable for the new ingress: that machine stays with Caddy, serves every request and reports the reason; the other machine is not affected." | A second cluster in which `b.nca.test` points at `m2` only, and only `m2` gets load for it (reading VING-003 (6)); on `m2` the key file of `b.nca.test` in Caddy's directory is overwritten while Caddy serves from memory; observation twice the clean-up time after the move; load | `m2`: Caddy runs, phase `caddy`, no answer of ours, 0 failed, `ingress_note` of `nca machine get` names `b.nca.test`. `m1`: answers of ours, phase `ours`, 0 failed |
| control | "a build that skips the check before the switch fails (6)" | The second cluster with that build | Line (6) on it is `FAIL` |
