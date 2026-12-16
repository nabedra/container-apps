# SEC-018 second attempt: expectations written before the run (2026-12-16, before any run on c586511b)

Product: `~/nca123/rel/nca-c586511b` (sha256 8662fb3a...), policy source `daemon/src/net/policy.rs` and
`daemon/src/net/mod.rs` of that commit, `docs/api/v3.md` line 42 ("An open connection lasts as long as what allowed
it ... stop passing packets, in both directions, as soon as each machine has applied the change (within a few
seconds)").

Expectation on the product (all bounds as in the first attempt: 10 repetitions per protocol, 100 ms, 10 s of flow
before, 5 s after T, 500 ms gap bound):

1. TCP stream A (a to b/0 on the same machine m1, a to b/1 on m2): last byte delivered before T+5 s at both pods in
   10 of 10 repetitions (I expect 1 to 4 s: the flow is cut when the machine applies the rule set, one-second view
   build plus poll). Both machines drop it: m1 by the grant mark of its own rule set, m2 by its own.
2. UDP stream A (every datagram acked, so conntrack holds it as established): same as 1.
3. UDP stream O (one-way: a sends, the receiver never answers). Conntrack holds it as unreplied (state new, not
   established), so every datagram goes through the ordinary allow rules: cut by the removal of the allow rule, last
   delivery before T+5 s. This flow is NOT decided by the `established` chain.
4. UDP stream H (the first datagram is answered once, then only a sends): established in conntrack after the one
   reply, then silent in the reply direction. Cut within T+5 s (original direction through the `established` chain).
5. UDP stream Q (a sends one datagram, the receiver answers it and then is the only side that sends, one datagram per
   100 ms from the pod of b to the pod of a): established; the reply direction is cut within T+5 s. Last delivery is
   read at a.
6. New connects at T+5.05 s: TCP 60 of 60 ECONNREFUSED at the sender's machine; UDP new datagrams get no answer
   (an ICMP error EHOSTUNREACH, or nothing within 2 s), none is answered.
7. The streams that must not stop (S: b/0 to b/1 and b/1 to b/0, same app; C: c to both pods of b, whose connection
   stays): no gap above 0.5 s, in both protocols.
8. No pod restarts (pod ids, container ids, start times equal).
9. A flow "whose Connection is replaced by another that also allows it": not run. The record does not speak of it, and
   the v3 API cannot express it (`connects_to` is the only source of a Connection; a grant id is the hash of source
   selector, target selector and protocol, `daemon/src/net/mod.rs:656`, so two Connections for one ordered pair and
   protocol are one grant). The document says only "lasts as long as what allowed it".

Negative control: `helpers/SEC-018/accept-established.patch` makes the `established` chain accept without looking at
the mark (its first rule `ct mark != @valid drop` becomes `accept`; the flows' marks and every other rule stay).
Prediction: the same check fails on it, at the sentences of the record "the last message received at each pod of b
arrives before T+5 s" and "the maximum delay is at most 5 s":
  - TCP stream A: delay at least 9 s (the stream runs until the check stops it at T+9 s) at both pods, 10 of 10.
  - UDP streams A, H, Q: the same, delay at least 9 s at both pods (Q: at a), 10 of 10.
  - UDP stream O passes on the mutant too (state new, not decided by the chain): that flow's cut comes from the
    ordinary rules, so the mutant cannot discriminate it; stated as such, not counted as a control for O.
  - New connects refused (60 of 60 TCP), S and C without gap above 0.5 s, pods unchanged: unchanged by the mutant.
