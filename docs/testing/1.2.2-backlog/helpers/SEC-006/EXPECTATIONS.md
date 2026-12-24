# SEC-006: expectations, fixed before the live part was run

Seed 20261221 (Python `random.Random`) chooses: the worker that is retired, the receiver whose daemon is restarted,
and whether cluster B's copies or the retirement come first after the first replay. Binary under test:
`nca-77423c0a` (sha256 starts `6f7b6d29`), source of commit `77423c0a`. Cluster A: m1 (init), controllers m2 and m4,
workers m3 and m5; ids are `0000000000000001` to `0000000000000005` in that order. Cluster B: m1, controller m2,
worker m3 (ids 1 to 3), on its own bridge.

What is read. The product offers no incarnation in its status or API. The views are: the `state` of each machine in
`nca machines` on each controller (that controller's own SWIM view merged with committed reachability: `active`,
`suspect`, `unreachable`, `draining`, `left`); the daemon journal at debug level (`NCA_LOG=debug`, filtered to the
`swim` target) of every machine, whose lines `swim: authenticated packet accepted sender=ID`, `swim: packet dropped
src=ADDR code=CODE`, `swim: suspect`, `swim: new member`, `swim: gossip`, `swim: suspicion expired, dead` are the
product's own admission and membership record; the committed events `machine.*`; and the capture of the bridge, whose
plain-text message part states each sender's own incarnation (the key and signature bytes are never read out). Committed
state is `nca cluster status` (machine count, voters, revision, apps, pods) and the committed part of `nca machines`
(id, address, role, ingress, labels, allocated resources) on every controller; leader and raft role may move by
themselves and are reported, not compared.

E1 ordinary traffic (300 s). Every one of the 20 ordered pairs of A's machines carries at least 20 Ping and 20 Ack
datagrams in the capture. Every sampled view (7 samples on 3 controllers) shows every machine `active`. No machine
journal has a `packet dropped` line, no `dead` line; per machine, accepted lines equal the datagrams the capture shows
sent to it by A's machines, within 3. No incarnation series in the capture decreases. Committed state before and after
is equal and no `machine.suspected` or `machine.lost` event is added. Suspicion lines under the host load are reported
with counts, not excluded.

E2 retired sender. `nca machine remove --force` of the seeded worker. After it, committed state differs from the
earlier one only by that machine (machine count 4, voters unchanged). Over the following 180 s: the machine is in no
controller's list; no view of it appears; each receiver's `accepted` lines from its id are 0 and its `dropped` lines
(code `forbidden`) equal the datagrams of that daemon the capture shows sent to it, within 3, if the daemon keeps
sending (if it does not, that is reported and its earlier datagrams are replayed in E4); committed state and the
views of the other machines are equal to the baseline; no new `machine.*` event. After `systemctl restart nca` of the
seeded receiver and 40 s: the same holds over 120 s.

E3 wrong key and unknown identity. All datagrams that B's machines send to each other during 60 s are sent unchanged
3 times to each of A's machines. At each A machine: dropped lines = copies sent (code `forbidden`), accepted lines =
the datagrams A's machines sent to it (the copies add none). Views, committed state and events of A equal the
baseline. B's ids (1 to 3) all exist in A's roster, so these are wrong-key records; an id that A does not have is
covered only by the retired worker's id after removal (the same branch, `roster.get(&id)` empty), not by B.

E4 replay. The kept worker is paused with `docker pause` for 6 s (the product declares dead after 3 periods of probe
plus 5 periods of suspicion, 1 s each) with the capture on. At least one `swim: suspect` line about it appears on some
machine; no `dead` line; all views show it `active` again within 40 s; its own incarnation in the capture is not lower
than before. All datagrams of A's machines captured before the resume are sent unchanged 3 times to every machine of A
(the burst). After the burst, for 60 s: no `swim: suspect`, `dead` or `gossip` line about any machine is added that the
burst could cause (a line about the burst's window is reported with its time), no `machine.suspected` event, views
`active`, committed state equal, no sender's incarnation in the capture lower than before. Repeated after the retired
worker is removed (its copies are expected to be refused: `dropped` = copies of its datagrams) and after the receiver
restart. The transport has no per-packet freshness: a copy of a datagram of an admitted sender is expected to be
accepted by `Transport::decode` and counted as `accepted`; the zero is expected in state changes, not in admission.

E5 admission. Fresh datagrams of A are `accepted` exactly (within 3); copies of B and of the removed worker are
`dropped` exactly; copies of old datagrams of admitted senders are `accepted` (no replay counter exists) and change no
state. If the debug counters do not show this, that is reported.

Control. A daemon built from `77423c0a` with the sender check of `Transport::decode`
(`authorization.allowed(...)`) switched off, run on A's machines: the copies of B's datagrams (ids 1 to 3, B's
addresses) are expected to be `accepted` and to change at least one view or raise an event (a member's address is
replaced by `observe`, so pings go to B's address and the member turns `suspect`). If nothing changes, that is reported.
