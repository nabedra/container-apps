# VLINK-004: what is expected, fixed before the first run

Record: `docs/testing/1.2.5/daemon/rubrics/cluster_link.csv`, VLINK-004, "The owner can cut a link off at any
time". Fixed on 2026-12-22, before any cluster of this check was started. Nothing here is loosened after a
result.

## Texts that do not quite say the same, and the reading checked

1. Calls of a cut-off controller.
   - Specification: "From 5 s after it returns, the cluster makes no call to the platform for that link and
     carries out no request from it. This holds when the platform can't be reached, and on a controller that
     is cut off from the majority."
   - Pass criteria (3): "from 5 s after the removal the website's requests change nothing and get no answer
     other than an error, and 5 s after that controller is back it makes no call."
   - The pass criteria allow the cut-off controller to call while it is cut off; the specification does not.
   - Reading: both are checked. (3) as worded, and beside it the specification's sentence: the number of
     calls (website log) and of connection attempts (capture at the firewall) from T + 5 s while the
     controller is still cut off. Expected: 0.
2. A cut-off controller's answer. Plan section 4: "If it fails, answer `503 unavailable`. A leader that was
   cut off therefore does and tells nothing." `daemon/src/link/request.rs:15` and `docs/api/v3.md`: no answer,
   it tries again. Either is "no answer other than an error". No reading needed for this record; what is
   observed is reported.
3. `docs/api/v3.md` says the cluster stops "within a second" of the commit. The record says 5 s. The record's
   5 s is the bound checked; the measured times are reported.
4. "the website is watched for 2 minutes after each": from the last event of the scenario, which is the later
   reading: (1) T; (2) the return of the website's host; (3) the return of the cut-off controller; (4) the end
   of `nca setup --restore`.
5. "never hears from the cluster again" (2): no call arrives at the website at any time from T on.
6. "(4) ... restored into a new cluster: ... the website receives no call": the five machines of the old
   cluster are stopped before the restore, so every call after that point could only come from the new one.
7. (2) to (4) "On a new link": one link exists at a time; each new one is added with `POST /v3/links` and the
   admin key after the one before was removed.

## Fixture

- The shared fixture `helpers/shared/` as it is. Product: `~/nca127/rel/nca-125-5b6b96b6` (release build;
  `daemon sdk scripts aws-handler` equal to `8a44782f`). Prefix `nca-l4`, cluster subnet `172.31.184`,
  platform subnet `172.31.194` (`FIX_OUT`).
- 3 controllers (m1 to m3) and 2 workers (m4, m5), `cluster.sh up --controllers 3 --workers 2 --token a`.
  m1 and m4 are ingress machines.
- App A (`a`, `a.test`, scale 1 at the start), app B (`b`, `b.test`, scale 2), job `j` (`sleep 3600`, one
  run started before scenario 1).
- "Asked 5 times a second from inside": the request client of the fixture in the cluster's network,
  `GET http://172.31.184.14/` with `Host: b.test`, 5 a second, 2 s timeout. It runs from before scenario 1
  until the old cluster is stopped in scenario 4. A request fails on any status but 200, an error or a
  timeout.
- "Changes the scale of app A through the link as fast as answers come back": `web.feed` with `pause_ms=0`,
  cycling `POST /v3/deploy` of A with scale 2 and with scale 1.
- The website answers at once (`mode="at_once"`, VLINK-001's website) in scenarios 1, 2 and 4. In scenario
  3 the website of link `c` holds calls (`mode="hold"`): with a website that answers at once, a controller
  that stops calling never receives a request after the removal, and "carries out no request" would be true
  without being tested. Holding lets the website hand the cut-off controller requests after T + 5 s. To get
  a held call, the feed is stopped just before the cut, the check waits until a call of the leader with
  `wait` 30000 is open and younger than 3 s, and cuts then.
- A write that would be visible if carried out is queued as well: a deploy of A with scale 3 (a value the
  feed never uses), and in scenario 3 also `PUT /v3/secrets/cut-held` and `POST /v3/apps/a:stop`.

## Definitions

- T: `date +%s%3N` on the machine that ran `nca link remove`, right after the command returned (containers
  share the host's clock, as does the website). For `cluster.links.remove`: the host's clock after the call
  returned.
- A call received by the website: any entry of its call log (any kind: link, check, failed TLS, other) by
  its arrival time `t`, ended or still open.
- A call made by the cluster: a TCP SYN from the cluster's network to the platform's host, port 443, in the
  capture at the firewall (`tcpdump -i any`, incoming side, so attempts that are dropped count).
- A change committed by `link/<id>`: a row of `idempotency` in `state.db` with `token` = the link's id (the
  receipt every write of a link leaves, written in the same transaction as the change) and `created_at` >
  T + 5 s, in a copy of each running controller's `state.db` taken at the end of the watch. The same query
  must find rows from before T, else it proves nothing. Beside it: the cluster revision and the spec of A at
  T + 5 s and at the end of the watch are equal.
- Left as they are: the machines (id, role, state), the jobs, the run of `j` and the pod IDs of B are the
  same before the removal and at the end of the watch; app A's spec is the same at T + 5 s and at the end.

## Scenarios and expectations

Before each counted part: 1-minute load below 8 (checked every 30 s, up to 30 minutes, then run and say
so); `uptime` recorded.

1. Link `a`. Feed for 20 s. `nca link remove` on m1. Watch 120 s from T. A scale-3 deploy is queued at
   T + 5.5 s and every 10 s after.
   Expected: 0 calls at the website with `t` > T + 5 s; 0 SYNs after T + 5 s; 0 receipts after T + 5 s;
   revision and A equal at T + 5 s and T + 120 s; every request to B from the start of the feed to the end of
   the watch succeeded; B's pod IDs the same; machines, job, run the same; `nca link list` empty.
2. Link `b`. Feed for 10 s. The website's host is cut off at the firewall (`fw cut web`), 10 s pass (the
   link's state is recorded), `nca link remove` on m1. 60 s after T the host is restored. Watch 120 s from
   then. A scale-3 deploy is queued at T + 5.5 s and every 10 s after.
   Expected: the command exits 0 within 5 s (measured on the machine); 0 calls at the website from T to the
   end of the watch; 0 SYNs after T + 5 s; 0 receipts after T + 5 s; B answers every request.
3. Link `c`, holding website. Feed for 10 s, feed stopped, no request pending. The leader (which is the
   machine whose calls the website sees) is cut off from the other two controllers (`cluster.sh cut`), not
   from the platform or the workers. When a majority controller reports another leader, `nca link remove` on
   one of the two. At T + 5.5 s the three writes are queued in one answer; then the feed starts again (A,
   scale 2 and 1) and a scale-3 deploy is queued every 10 s. 60 s after T the controller is restored
   (`uncut`, at R). Watch 120 s from R.
   Expected (pass criteria): no answer arriving at the website after T + 5 s has a status below 400; 0
   receipts after T + 5 s on any of the three controllers; revision at T + 5 s equals that at the end; no
   secret `cut-held`; A not stopped and not scale 3; 0 calls from any machine with `t` > R + 5 s and 0 SYNs
   after R + 5 s.
   Expected (specification): 0 calls and 0 SYNs from T + 5 s to R.
   Recorded, not an expectation: whether the held call brought the requests to the cut-off controller.
4. Link `d`, connected. `nca cluster backup` and `nca cluster restore-authority` on m1. A sixth, bare
   machine is added. m1 to m5 are stopped. `nca setup --restore` on m6. Watch 120 s from its end.
   Expected: the restored cluster answers; its `nca link list` is empty; 0 calls at the website from the
   stop of the old machines to the end of the watch; 0 SYNs from m6 to the platform; 0 `link` rows and 0
   `link_` token rows in m6's `state.db`. After the watch, one request from m6 to the website by `curl`
   shows that m6 could have reached it.

Extra, not one of the record's scenarios, for the specification's "(`cluster.links.remove`)": link `e`,
removed with the SDK's `cluster.links.remove` after scenario 3; 0 calls after T + 5 s in the following 40 s.

## Negative control

"A build that keeps the list of links in memory until the next restart goes on calling and fails (1)."
`control.patch`: the leader's `LinkTask` keeps every link it has seen in a process-wide list and runs the
loops from that list; a removal never takes one out. Build: `~/nca127/bin/build 8a44782f
~/nca127/rel/t-l4/nca-control control.patch`. The control runs scenario 1 only, unchanged.
Expected: the website receives calls after T + 5 s (scenario 1's first expectation is false).

## Reruns

None. Only a fault of this harness (not of the product) allows the failed part to run once more, and the
report says so.
