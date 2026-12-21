# COR-111 expectations (written before the first run, not changed after)

Record: "Refused sends are retried with backoff". Its pass criteria: simulated cluster, 3 nodes, 20 seeds in parallel, real
timers. The receiver answers 500 to the first 5 attempts of one event, then 200 to everything; a second run refuses
connections for the first 5 attempts instead. Pass: the receiver logs 6 requests for that event with gaps of 1, 2, 4, 8 and
16 s, each between 1.0 and 1.25 times its nominal value; the events after it arrive only after its 200; `deliveries` lists 6
attempts, five failures then one success, with the error kind for the refused connections. Negative control: a variant
retrying with no delay must fail the gap check.

## Reading on 1.2.2

- `cluster.webhooks.deliveries(name)` is `cluster.webhooks.deliveries(id)` (`GET /v3/webhooks/{id}/deliveries`), `webhooks.deploy`
  is `cluster.deploy(Webhook(...))`, the webhook's `name` is its `id` (reading table). Nothing in the table covers the rest:
- "Simulated cluster, 3 nodes, 20 seeds in parallel": run on the live cluster with its 3 controllers (m1, m2, m4), 20 seeds
  (1 to 20), the 20 seeds of one run in parallel, the err run and the refuse run one after the other (a webhook is in one run
  only; the webhooks of the first run are removed before the second). Real timers: the daemon's own (1 s doubling to 300 s,
  +-10 % jitter in `daemon/src/webhooks/mod.rs:430`).
- A cluster webhook URL must be `https` (`Webhook` checks it), so the receivers are HTTPS, in the client container
  (outside the four machines), certificate of a throwaway test CA installed in the machines.
- The 1.2.2 `deliveries` is one row per event with `attempts` (a counter), `state`, `last_attempt_at` and `message` (the last
  failure's reason); it is not one row per attempt. The per-attempt rows of `daemon/src/webhooks/mod.rs` (`queue_attempt`) are in
  the delivering controller's `local.db`, table `delivery`, and are read from there. The record's "`deliveries` lists 6
  attempts, five failures then one success" is therefore judged by two readings, both reported: (a) the API: the row of the
  event ends with `attempts` 6 and state `delivered`, and while it retries the sampled row shows the counter and the failure
  reason (`message`); (b) the stored attempt rows 1 to 6 with their status and error. Which of them the record means is not
  decided here.
- "Refuses connections": the port of the seed has no listener; the kernel answers each SYN with a reset. A packet socket in
  the receiver logs each SYN (arrival time) as "the receiver's log" of a refused attempt. After the 5th SYN the receiver listens
  and answers 200. "Error kind": the failure text in `message` and in the stored row must contain "refused" or "connect"
  (case ignored); for the 500 run it must contain "500".
- "The event": the first event the webhook gets (all webhooks of a run start at the event head and the seeds make their
  events after that, so it is the first event matching the webhook's filter). All later events are "the events after it".

## Run

Per seed `random.Random(seed)` chooses: the webhook's event filter, how many apps it makes (1 to 3; each app is a deploy and a
remove of an app with `scale=0`, two events `app.created` and `app.deleted`), the controller that takes the seed's calls, a
start offset (0 to 1 s) and the pauses between calls (0.3 to 2 s). Plan written to `plan.json`. A run: deploy the 20 webhooks,
4 s later the 20 seed threads start together; a poller reads `webhooks.deliveries` of every webhook (rotating over the three
controllers) about once a second; the run ends when every webhook has delivered every event matching its filter (at most
180 s), then the webhooks are removed. Before each run the 1-minute load average is waited down to below 8 (every 30 s, up to
30 minutes, then run anyway).

## Definitions

- Gap k (k = 1..5) = arrival of attempt k+1 minus the failure of attempt k, on the receiver's clock. The failure of a 500 attempt
  is the time the receiver finished its answer; the failure of a refused attempt is the arrival of its SYN. Nominal 1, 2, 4, 8,
  16 s. Within = `nominal <= gap <= 1.25 * nominal`, no tolerance added. Arrival-to-arrival gaps are reported as information.

## Checks (required unless named info)

- G1: all 5 gaps of all 40 runs (20 seeds x err/refuse) are within. The table of every gap is `gaps.json`.
- G2 (per run): err: exactly 6 requests for the event on the seed's path, statuses 500 x5 then 200, counter 1..6, one event id;
  refuse: exactly 5 SYNs on the seed's port before the listener opened, then one request for the event answered 200.
- G3 (per run): the events after the first arrive after the 200 of the first (none arrives at or before its answer), each exactly
  once, in ascending order, and the set equals the events matching the filter after the first.
- G4 (per run): final `deliveries` on each of the 3 controllers equal; the event's row has `attempts` 6 and `delivered`, each later
  row `attempts` 1 and `delivered`. While retrying: the sampled counter never decreases, a `pending` sample with `attempts` 2 to 5
  exists, and every pending sample with `attempts` >= 2 has a `message` naming the kind.
- G5 (per run): stored rows for the event on one controller: attempts 1..6 once each; rows 1 to 5: status 500 and error text
  "500" (err), or status null and error text with "refused"/"connect" (refuse); row 6: status 200, no error.
- H: all webhooks delivered every event; the retry windows of the 20 seeds overlap at one instant (peak 20); info: requests come from
  the controllers' addresses.

## Negative control

`retry-without-delay.patch`: `backoff()` returns 1 ms (`0 * (1u32 << ...)` in place of the doubling). The same `run.sh` on a cluster
running that build must fail G1 (the gaps are about the 50 to 100 ms tick of the delivery worker, ratio far below 1.0).

## Second attempt (written before its run)

The product changed (`fix/webhook-backoff`, in `be1fcf99`): the jitter only adds (nominal times 1.0 to 1.1, `daemon/src/webhooks/mod.rs:430`,
`docs/api/v2.md` section 14), the delay counts from the end of the failed attempt, and a retry due before the next pass is sent when due.
The words above about "+-10 % jitter" describe the build of the first attempt.

No expectation changes. 6 requests; gaps of 1, 2, 4, 8 and 16 s, each between 1.0 and 1.25 times nominal on the receiver's clock, with
no tolerance; the checks G1 to G5 and H and `check.py` are as they were; the same seeds, plan and control. Changes of the check, the only
ones:

1. The poller reads each webhook about once a second, the reads of a second spread evenly, and the wait for the end of a phase judges from
   the poller's own reads instead of reading every webhook a second time. Reason: the text above already says "about once a second"; the
   first run's poller read the cluster about 140 times a second, and the wait loop read each webhook again.
2. The receiver sets `TCP_NODELAY` on every accepted connection. Reason: without it its 500 answer waits about 40 ms for the sender's delayed
   acknowledgement after the TLS session tickets, so the answer leaves later than the time the receiver takes as the failure.
3. A refused attempt is stamped with the kernel's receive time of its SYN (`SO_TIMESTAMPNS`), and a refused port is opened by a thread of
   its own. Reason: the sniffer slept 50 ms in its own loop for each port it opened, one after another, and stamped packets that waited
   meanwhile too late. `tcpdump` on the cluster network's bridge records the same traffic as a second clock reading (`stamps.py`,
   information only).
4. `retry-without-delay.patch`: the same one-line change, its context lines follow the fixed `backoff()` so that it applies.

`outside.py` and `stamps.py` print tables; neither judges a check.
