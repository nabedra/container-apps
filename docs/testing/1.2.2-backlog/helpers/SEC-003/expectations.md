# SEC-003 expectations (fixed before the counted run)

Record (frozen): "Simulated cluster of 3 voters and 2 members, 20 seeds: the first join reply is dropped, the invite's token is revoked with
`tokens.revoke()`, the joiner retries through another member: `unauthenticated`, no certificate on the joiner's disk, record not joined
after 60 s. Control: the same sequence without the revocation enrols. Second control: a host that already made its first peer call stays
`active` after its token is revoked. Evidence: commit hash, seeds, the command, Actions run URL."

## Reading (no table of the README covers these; each was written down before the run)

- "Simulated cluster of 3 voters and 2 members": the live cluster of five controllers, as `INPROCESS.md` decides: m1 (init), m2, m3 are the
  3 voters; m4 and m5 are the 2 standbys the daemon makes of a fourth and fifth controller (`MAX_LEARNERS`, `daemon/src/cluster/mod.rs`). A
  standby holds the replicated state and answers `POST /v3/join` as a voter does (`group_state`, `daemon/src/lib.rs`); a plain `member`
  (a sixth controller) holds none and answers a join `unavailable`, so it cannot be the controller of the retry. "Members" of the record are
  read as the controllers that are not voters and can serve a join: m4 and m5. A retry "through another member" is a retry through a
  controller other than the one that took the first request, drawn among the four others (voters and standbys).
- "20 seeds": seeds 1 to 20; `random.Random("SEC-003/<seed>")` draws the controller of the first request (A), the controller of the retry (B, not A),
  the controller of the revocation, two delays (0 to 1.5 s before the revocation, 0 to 2 s before the retry is let through), the controller of the
  forced removal of the record afterwards, and, with the parity of the seed (odd: worker, even: controller), the role of the invite.
- "the first join reply is dropped": a relay of this check (a copy of the recording point of SEC-005 and REC-010, on the cluster network's gateway
  address) reads the controller's whole 200 answer to the joiner's real `nca join` and closes the joiner's connection without a byte of it. The
  controller has then committed the record (state `RegisterMachine`), charged the token and signed a certificate that the joiner never holds.
  The three real controller addresses of the token are refused for the joiner (iptables in the joiner's own container) so that its own loop does not
  retry before the revocation, as in REC-010.
- "the joiner retries through another member": the retry is the joiner's own: when B is a voter, it is the retry loop of the same `nca join` process
  (B's address is let through after the revocation; the loop tries the relay again, which refuses, then the token's three voter addresses); when B
  is a standby, which the token does not list, the joiner's daemon is stopped at the cut (the loop ends) and after the revocation a new
  `nca join --peer B` with the same token is run on the same installation (same persisted install id and key). Both are "the same joiner, the same
  `install_id`, the same token".
- "no certificate on the joiner's disk": `identity` of the joiner's `local.db` holds none of `machine_id`, `cert.pem`, `ca.pem`, `worker_ca.pem`,
  `ca.key`, `worker_ca.key`, `data_key`, `cluster_id`, `block`, `voters`, `admin_sans`, `advertise` (the rows of an enrolled machine); no file under
  `/var/lib/nca` or `/etc/nca` holds `BEGIN CERTIFICATE`; `nca status` says `initialised: false` and gives no machine id. The joiner's own key and install id are
  written before the first request and may be there.
- "record not joined after 60 s": 7 looks every 10 s from the end of the retry (0, 10, ..., 60 s), on each of the 5 controllers.
- "`unauthenticated`": the joiner's `nca join` exits non-zero and its output holds `unauthenticated`; and the identical request replayed by the harness
  to each controller is `401` with error code `unauthenticated`.
- "Control: the same sequence without the revocation enrols": the same 20 seeds, no `tokens.revoke`.
- "Second control": 20 seeds on a second joiner (m7), no relay, running while the main phase waits; role by seed parity (odd: worker, even: controller).
- Left out for release 1.2.3: nothing in the record is about `usage.query`, `usage.costs`, prices or price sheets.
- "Actions run URL": no Actions run is dispatched (the rules forbid it); not observed.
- Not in the PASS line, not tested as separate cases: the leader changing between the registration and the retry (the leader is only recorded), a
  duplicated request in flight at the same time as the first (the harness replays the request after the revocation, at once to 5 controllers).

## Expectations

Phase `main` (revocation), per seed:

- S0 the cluster is 5 active controllers, voters m1-m3, learners m4-m5, quorum. (Amended after the first counted run: S0 counts the records of the five controllers, m1 to m5. The first draft required the whole machine list to be 5, which failed in 18 of 20 seeds of that run because the second control's host, which runs at the same time, was joined then; see the note.)
- M1 the relay read a 200 answer in full from A, delivered 0 bytes of it, and the answer carries cluster keys iff the role is controller; right after the cut the
  joiner holds no certificate.
- M2 the registration is on all 5 controllers with `joined = 0`, the id and block of the dropped answer, and the token row is on all 5 (charged, not yet revoked).
- M3 `tokens.revoke(token_id)` through the drawn controller returns `None`; the token row is gone from all 5 controllers' state within 20 s and absent from
  `tokens.list()` read through another controller.
- M4 the retry reaches B (packets counted at B's ACCEPT rule in the joiner's container) and ends within 90 s with a non-zero exit and `unauthenticated`.
- M5 the joiner holds no certificate after the retry (reading above).
- M6 the harness's replay of the joiner's request, to all 5 controllers at once, is `401 unauthenticated` from each, and the body has none of `cert_pem`, `ca_pem`,
  `worker_ca_pem`, `block`, `machine`, `control_plane`, `ca_key_pem`, `worker_ca_key_pem`, `data_key`, `voters`, `seeds`, `cluster_id`.
- M7 at each of the 7 looks, on every controller: one record with the first request's id, `joined = 0`, 0 allocations, 0 `machine.joined` events naming it;
  through each controller's API: state `joining`, allocated cpu 0, no raft role; voters and learners equal to those at the start.
- M8 the record (id, joined, state, block, token) is the same on all 5 controllers before the retry and after the 60 s. (`reachable` is the leader's liveness view of a joiner that never answers; the trial showed it going from 1 to 0 with time, in every controller, so it is left out of the comparison and recorded apart. The trial also showed that the first M8 draft, which included it, was an over-specification of the harness, not a product observation.)

Phase `control` (no revocation), per seed: S0, M1 (the dropped first reply, as in `main`), M2 (as in `main`), C0 the token row is on all 5; C1 the retry reaches B and ends with exit 0 within 90 s; C2 the joiner holds
machine_id (equal to the id of the dropped answer), cert.pem, ca.pem, worker_ca.pem, and `ca.key` iff the role is controller, with the block of the dropped answer, and is initialised;
C3 within 60 s the record is `joined = 1`, `active` on all 5 controllers with that id.

Phase `second`, per seed: K1 the host joins (exit 0) and its record is `joined = 1`, `active` on all 5 within 60 s; K2 `tokens.revoke(token_id)` returns `None` and the
token row is gone from all 5; K3 at 7 looks over 60 s after it, the record is `joined = 1`, `active`, reachable on every controller and in the API, never in `removed_machine`, voters
and learners unchanged; K4 `last_seen` of the record (API) is larger at the last look (60 s after the revocation) than at the first look that has one (the first look, right after the revocation, may have none yet: seen in the trial), the host's `nca status` says initialised with the record's id and none of
its identity keys (`local.db`) was removed since the join (the daemon adds some with time: seen in the trial) while `machine_id`, `cert.pem` and `ca.pem` are there.

End: Z0 the cluster is again 3 voters, 2 learners, 5 machines.

Negative control: the same `check.py` (phase `main`) on a fleet whose five controllers run the mutant of `revoke-keeps-token-that-registered-a-machine.patch`: a revocation
of a token that registered a machine returns success and keeps the token. It must fail M3 to M8 in the way the record names (the retry enrols, a certificate is on the disk, the record joins).
