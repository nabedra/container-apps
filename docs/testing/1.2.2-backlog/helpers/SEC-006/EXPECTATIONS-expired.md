# SEC-006, part "expired authorization": expectations, fixed before the run

Binary: `nca-77423c0a` (sha256 starts `6f7b6d29`), by path, on every machine. Seed 20261221 (Python `random.Random`):
first draw `choice(["m3", "m5"])` is the cut-off worker (same draw as the first run's `plan`), second draw
`choice(["workers-first", "controllers-first"])` is the order of the two copy phases. Cluster: controllers `m1` (init, id 1),
`m2` (id 2), `m4` (id 4); workers `m3` (id 3) and `m5` (id 5); gossip port UDP 7400 at `172.31.238.1<N>`.

## What expires, read from `daemon/src/machine/authorization.rs` (before the run)

- What: a receiver's own authorization lease (`Lease`, one per machine, held in memory and cached in `local.db`). A lease is a
  receipt signed by a voter. Its deadline is `request.started_ms + VALID_MS`, with `VALID_MS = 900_000` (15 minutes) and
  `started_ms` the `CLOCK_BOOTTIME` reading (ms) when the machine built the renewal request (`Receipt::deadline`, `request`,
  `clock_ms`). The roster that comes with it (id, key id, address, control flag of every machine) stays held after the
  deadline; only the deadline passes.
- Renewal: `authorization::refresh` runs on every machine. Every `TERM_REFRESH` (1 s) plus a jitter of `id % 251` ms it posts a new
  request to `/peer/v1/authorization` of one voter (next voter after a failure or a 1 s timeout). The voter signs a receipt
  after a read barrier; `Authorizer::save` verifies it and replaces the lease, logging `worker authorization accepted
  ... deadline_ms=...` at debug level. So in a healthy cluster the deadline is always about 900 s ahead, and it stops
  moving at the last renewal that reaches a voter.
- Rule at a receiver (`Authorizer::allowed`, used by `Transport::decode`, `swim/mod.rs:1445`): a sender is admitted only when
  the roster holds its id with the same key id and the same address, and `(sender is a control member || deadline > now)`.
  So after the receiver's lease has expired: gossip from a worker sender is refused with `forbidden` (`packet dropped`);
  gossip from a controller sender is still admitted (control grants stay), but in an admitted packet `permits_hint` drops every
  update or member entry about a worker (`updates.retain`, `SyncPage` members), and refuses a `PingReq` whose target is a worker
  (`forbidden`, "gossip target is not authorized"). Expiry is judged by the receiver on its own lease; it does not
  change how other machines treat the cut-off worker's datagrams (the other worker, with a live lease, admits them).

## How the cut is made

Inside the cut-off worker's own container only: `iptables -I INPUT -s <ip> -j DROP` and `iptables -I OUTPUT -d <ip> -j DROP`
for the three controllers (`172.31.238.11`, `.12`, `.14`), rules in the container's own network namespace (iptables
1.8.11 nf_tables there). That drops every protocol (renewal requests on TCP to the voters, the controllers' gossip, the
overlay endpoints). Gossip with the other worker (`.15`) and the copies sent from the bridge address (`.1`) are not touched.
No rule on the host. At the end the rules are deleted with `iptables -D`.

## Expectations

E-A (before the cut). Baseline of every controller's view and committed state; every machine `active`; `worker authorization
accepted` lines on the worker about every 1 s with `deadline_ms` about 900,000 ms after `started_ms`; the worker's daemon
admits the other worker's and the controllers' datagrams (accepted lines equal the datagrams the capture shows sent to it,
within 3).

E-B (the cut, 15 minutes). The renewal lines stop within seconds of the rule; the last one fixes the deadline. The
controllers cannot reach the worker: its state through the controllers turns `suspect` and then `unreachable` (committed
`machine.lost` after 60 s without contact, `daemon/src/machine/reach.rs`). That is an effect of the cut, not of any record, and
is reported with its time. Before the deadline the worker still admits the other worker's datagrams (accepted lines equal the
capture's m5-to-worker count within 3) and `nca status` on the worker shows `view_age_ms` growing (no view sync).

E-C (expiry, with a 60 s margin). Shown by (1) the last `deadline_ms` of the journal being older than the machine's own
`CLOCK_BOOTTIME`, (2) the first `packet dropped ... forbidden` from the other worker's address at the cut-off worker lying
within about 2 s after that deadline (not before), and (3) `nca status` `view_age_ms` large. If the first refusal comes
earlier or later than the deadline by more than 3 s, that is reported.

E-D (240 s after the expiry plus margin). At the cut-off worker, per sender:
 - other worker (own datagrams, real daemon): every datagram that reaches the daemon is refused: `accepted` lines from its id
   = 0, `packet dropped` lines with its address and code `forbidden` = the datagrams the capture shows it sent to the
   cut-off worker (within 3);
 - controllers (own datagrams): the firewall drops them before the daemon: 0 accepted, 0 dropped lines at the worker, while the bridge
   capture shows how many they sent (reported);
 - views through each controller: every machine other than the cut-off worker `active` in every sample; the cut-off worker
   keeps the state the cut gave it; committed machines, voters, allocations and revision equal to the baseline; no `machine.*`
   event added after the one(s) the cut caused (compared with a reference taken 30 s before the deadline);
 - the cut-off worker's own journal shows no `new member`, `gossip` or `dead` line caused by the other worker after the expiry (it
   admits nothing from it).

E-E (copies, 3 times each, to the cut-off worker only, from the bridge address). Set 1: datagrams the other worker sent to
the cut-off worker in the 90 s before the deadline minus 30 s (fresh and admitted at the time). Set 2: datagrams each
controller sent to it in the 60 s before the cut (fresh and admitted at the time). Expected at the cut-off worker, product:
every copy of set 1 refused (`forbidden`, source address `172.31.238.1`); copies of set 2 admitted (`accepted` lines
with the controller's id) except each `PingReq` with a worker target, which is refused; no change of any view or
committed state; no `machine.*` event; the cut-off worker's own journal shows no membership line caused by the copies other than
what the admitted controller datagrams state about controllers (expected none beyond `gossip` lines about controllers
already `alive`, reported when present). Counts per phase and sender from the journal, compared with the capture.

E-F (rule removed). The renewal posts reach a voter within a few seconds: first `worker authorization accepted` line after the
removal within 5 s (the loop is 1 s plus a 1 s timeout), the other worker's datagrams admitted again from then on, and the
controllers' views and committed state equal to the baseline once the cut-off worker has been reachable (committed
`unreachable` cleared by the leader's probes, expected within 60 s); the time of each step is reported. Events: the cut's
`machine.*` events stay in the log (they are history); the count of events added by the cut and the restoration is reported.

E-G (control). The one-line mutant of the first run (`if false && !authorization.allowed(`) on the cut-off worker only,
same steps: after the deadline it must admit what the product refused: `accepted` lines from the other worker's id equal
to the datagrams sent to it (own and copies), and copies of set 1 accepted (except `PingReq` with a worker target); the
first refusal from the other worker's address never appears. If it does not differ, that is reported.

## Not covered by this part (known before the run)

Applications and allocations (none deployed); an expired authorization of a worker that is the receiver at a controller (the
controllers' leases do not expire here); the incarnation held by a receiver (not exposed); any datagram of the
real controllers reaching the cut-off worker after the expiry (the cut blocks them, so controller gossip after expiry is observed
only through copies).

## Changes to the harness for this part (smallest, listed before the run)

- `enroll.py`: the journal filter now passes `nabedra_container_apps::(swim|machine::authorization)` (was `swim` only), so that
  the `worker authorization accepted` lines with `deadline_ms` are kept. Nothing reads them in the earlier cases.
- New file `sec006_expired.py` imports `sec006.py` and `gossip_pcap.py` unchanged for the plumbing (capture, journal,
  views, snapshot); the capture reader is tolerant of a half-written last record because the file is read while tcpdump
  still writes it (new function in the new file, `gossip_pcap.py` unchanged).
