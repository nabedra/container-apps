# SEC-006, part "copies of an admitted sender whose daemon has stopped": expectations, fixed before the run

Binary: `nca-77423c0a` (sha256 starts `6f7b6d29`), by path, on every machine, checked by hash on each machine before the run.
Seed 20261222 (Python `random.Random`). Cluster A: 3 controllers `m1` (init, id 1), `m2` (id 2), `m4` (id 4) and 2 workers
`m3` (id 3), `m5` (id 5); gossip port UDP 7400 at `172.31.238.1<N>`; prefix `nca-bl-sec006`, subnet `172.31.238`.
Draws: first `choice(["m3", "m5"])` is the worker W (this draw gives `m5`); second `choice(sorted(followers))`, with the followers
being the controllers that are not the Raft leader at the first baseline, is the follower controller C (with leader `m1` the
followers are `m2`, `m4` and this draw gives `m2`); third and fourth, `shuffle` of the order in which the other members get their copies in each round (one for the case W, one for
the case C).

## The case

The earlier parts sent copies while their sender was alive and well (nothing to change), after the sender was removed (refused)
and to a worker whose own authorization had expired (controller copies accepted, new suspicions of controllers followed; not shown
directly to be an effect of the copies). The case here is the direct one: copies of the datagrams of an admitted sender (a member
of the committed roster, with its key and address) whose daemon has stopped, sent to every other member while every other member
holds that sender as not alive. Every sender is a real daemon; the only other traffic is an unchanged copy of a datagram of cluster A
captured on its own bridge and sent again from the bridge address (`172.31.238.1`) to the gossip port of the member it was sent to.
No key is read, no packet is built or signed. "Stop" is `systemctl stop nca` inside the container; the container is not touched.

## What the code says (read before the run, `daemon/src/swim/mod.rs`)

- Admission (`Transport::decode`): a sender is admitted when the roster holds its id with the same key id and the same address (the
  address inside the message, not the UDP source) and (sender is a control member || the receiver's lease is unexpired). A stopped
  sender stays in the roster, the receivers' leases are unexpired, so every copy of its datagrams passes `decode` and logs
  `authenticated packet accepted sender=<id>`. There is no nonce, counter or time in the packet (product observation 2 of the note).
  Expected counts: accepted = copies sent to that member; refused = 0.
- State (`Swim::receive`, `observe`, `merge`): a datagram of a sender is direct evidence that it is alive (`observe`): a higher
  incarnation than the receiver holds makes it `Alive` again (`set_alive`, gossiped when the receiver held it dead); an equal
  incarnation clears a `Suspect` (`clear_suspicion`) but leaves a `Dead` as it is; a lower one changes nothing. In `merge`, an
  `Alive` claim wins only with a strictly higher incarnation. So, by reading, a change at a receiver needs a copy that states an
  incarnation of the sender higher than the receiver holds for it, or a receiver that holds the sender as `Suspect`. The harness
  waits until every other member holds the sender as dead before the copies, so only the first can apply; the capture tells which
  incarnations the copies state (reported per round).
- What the record expects is "zero state changes", so the expectations below are the record's, whatever the code reading suggests.

## Expectations

E-1 (capture, 3 min). Before any stop, one capture of the bridge for 180 s: every member sends gossip datagrams to every other
member (the earlier parts counted at least one Ping and one Ack per ordered pair in 300 s); the copies for the case W are the datagrams
W sent to each other member, for the case C those C sent to each other member, each member getting what was sent to it. Counts per
destination are reported. Capture files stay outside the repository and are deleted at the end.

E-2 (case W, stop). Baseline before the stop: every member `active` in every controller's view; committed machines, voters, allocations
and revision recorded; event log through each controller recorded. After `systemctl stop nca` on W: within the product's own timers
(suspicion and death by SWIM at the other four members; `machine.lost` after 60 s without contact, `daemon/src/machine/reach.rs`) every
other member's journal shows W suspect and then dead, every controller shows W not `active` (`suspect` or `unreachable`) and the log
holds a committed `machine.lost` for W. The times from the stop are reported, with the events. Wait cap: 600 s; if the condition is not
reached, that is reported and the case goes on from there. The "stopped baseline" is taken 15 s after the condition holds: each member's
view of W (state through every running controller's `nca machines`; a worker's local socket serves no cluster command, so a worker's
own view is read from its journal lines about W, its `nca status` (`view_age_ms`, `view_cursor`) and its daemon's own event log; the incarnation W and the other members state about W in their datagrams, from the capture), the committed state and
the event log through each controller.

E-3 (case W, copies). Three rounds, 60 s apart (at 0, 60, 120 s, about 3 minutes of copies), each round sending once every captured
datagram of W to the member it was sent to, in the order of the third draw. After each round (15 s after the last copy) and 60 s after the
last round: the reads of E-2. By the record: no member's view of W changes (state; the journal shows no new `suspect`, `new member`,
`gossip` or `dead` line about W after the stopped baseline), no event is committed since the stopped baseline, committed machines,
voters, allocations, revision and reachability (`unreachable`) stay as at the stopped baseline. Accepted copies = copies sent, refused
= 0 at each member (code reading); the counts are read from the journal (`accepted sender=W`; `packet dropped` with the bridge address
and its code) against the number sent and the number the bridge capture shows.

E-4 (positive control of the observation, case W). `systemctl start nca` on W. The same reads must see it come back: every controller
shows W `active`, new journal lines about W (`new member` or `gossip` with liveness alive) at the other members, the committed
`machine.*` events of the return, and W's stated incarnation higher than before. Times from the start are reported. If a read does not
see it, that is reported (the reads would then not be able to see a change by the copies either).

E-5 (case C). After W is back and every controller shows every machine `active` with committed state equal to the first baseline
(wait cap 300 s; reported if not reached), the same steps 2 to 4 with C stopped: the other two controllers keep the quorum
(reads through them only while C is stopped; through all three in the positive control). Copies are the datagrams C sent to each other
member in the capture of E-1 (taken before the case W; they are unchanged datagrams of C and older than in the case W). Same
expectations as E-2 to E-4 with C in place of W.

E-6 (if a copy changed anything). A change is: any controller's view of the stopped sender (or of any machine) differs from the stopped baseline in a read
after a round; any event is committed since the stopped baseline; any committed
machine, voter, allocation, revision or reachability differs from the stopped baseline; or any journal line `suspect`, `new member`,
`gossip` or `dead` about the stopped sender appears at any member after the first copy. If the case shows one of these, what changed,
where, for how long and whether it went back by itself is reported, then 5 more minutes without copies, then one further round
(same copies), with the same reads after it. No setup is looked for in which it does not happen. Not triggered otherwise.

## Not covered by this part (known before the run)

- The incarnation as each receiver holds it is not exposed by the product (no status or debug output carries it). What is read instead:
  the stated incarnations in the captured datagrams (the sender's own and the claims about W, or C, in piggybacked updates and
  sync pages), the receivers' states through the controllers' `nca machines`, and the journal lines `suspect`/`new member`/`gossip`/
  `dead`. A change of the held incarnation that changes none of these is not seen.
- Applications and allocations (none deployed). The mutant of the earlier parts is not run again (no negative control here, as the
  task says).
- The copies reach the members from the bridge address; their replies (Acks to a Ping copy) go to that address, where nothing
  listens.

## Changes to the harness for this part (smallest, listed before the run)

New file `sec006_stopped.py`, importing `sec006.py` and `gossip_pcap.py` unchanged for capture, journal, views and snapshot; it reads the
capture while tcpdump still writes it (whole records only, the same function as in `sec006_expired.py`, copied because importing that file
changes `sec006.OUT`). `enroll.py`, `fleet_light.sh`, `sec006.py`, `gossip_pcap.py` are unchanged. Results go to
`evidence/assets/SEC-006/stopped-sender/`.
