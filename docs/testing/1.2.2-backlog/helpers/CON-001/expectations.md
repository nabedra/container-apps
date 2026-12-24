# CON-001 expectations (written before the counted run)

Record, frozen: a join token with `max_uses=N` registers at most N distinct installations however many joiners use it at
the same moment, through however many machines. A use is charged when a machine record first commits, and the check is made
by the state machine against committed uses. Joiners beyond N get an error and leave no machine record and no address block.
PASS: simulated cluster, 3 voters, 100 seeds, a token with max uses 2 and 6 joiners released within 5 ms through 3 different
nodes, plus a token with max uses 1 and 5 joiners, for `join-as-worker` and `join-as-controller` tokens: exactly 2 and exactly 1
machines registered, every other joiner rejected with no record and no block. Live cluster: 5 machines, max uses 1, 2 joins
started within 50 ms: one enrolled.

## Reading (names of 1.1 to 1.2.2; written before the run)

- `nca token create --scope join-as-worker|join-as-controller --max-uses N` and `machines.invite(max_uses=N)` are read as
  `POST /v3/machines:invite` with `{"role": "worker"|"controller", "max_uses": N, "expires_in": ...}` followed by
  `POST /v3/tokens/{id}:confirm` (the CLI form is `nca machine invite --role worker|controller --max-uses N`). Table rows
  SEC-004 and PYCOR-032 of `README.md`. A worker token has role `join` in the stored state, a controller token `join-control-plane`.
- "Simulated cluster, 3 voters, 100 seeds" is read as the live cluster of 3 controllers (`INPROCESS.md`), seeds 1 to 100.
  Every case, seed and count of the record runs; none is cut.
- "A joiner" in the seeds is a test joiner of the harness that sends the request the daemon's own joiner sends (`POST /v3/join`,
  body `JoinRequest` of `daemon/src/cluster/mod.rs`, header `X-NCA-Daemon-Version`), with its own `install_id` and its own
  certificate request. It never makes a peer call with a machine certificate, so a registered machine stays `joined` 0. It is not
  `nca join`. In the live part the joiners are real `nca join` commands on two machines.
- "Through 3 different nodes" is read as the 3 controllers m1, m2, m3 (3 voters), each with at least one of the joiners of a
  group. The leader is named at the start and at the end of the run. Only a voter or a standby answers a join.
- "Released within 5 ms" is read as: the spread between the first and the last moment a joiner's request is written to its
  already connected socket (the handshake of every joiner is done before the release). It is measured on the client with the
  wall clock and, for a second reading, from packet captures on the 3 controllers (time at which the first packet of the request
  arrives at the controller). The record's 5 ms is one row (B1) judged on the client reading; the measured numbers of both
  readings are reported whatever they are.
- "Machine registered" is read from the stored state of each controller (`machine` rows, `state.db`, read only); "address block"
  is the `block` column of a machine row (blocks are only assigned to a machine row: `daemon/src/state/machines.rs` `free_block`).
  "Error" is an answer with an HTTP status of 400 or more.
- Left out for release 1.2.3: no sentence of this record is about `usage.query`, `usage.costs`, prices or price sheets.
- Not covered by a reading table: "join-as-controller" machines with the test joiner (a registered controller machine that never
  made a peer call stays `joined` 0 and is not a voter or a standby); "5 machines" for the live part is read as 5 machine
  containers of the live fixture, 3 of them the controllers m1, m2, m3 and 2 of them (m4, m5) the joiners.

## Groups

Each seed has 4 groups, run one after the other, each with its own token (so 400 tokens and 2,200 joiners over the 100 seeds):
`W2` worker token, max uses 2, 6 joiners; `W1` worker, max uses 1, 5 joiners; `C2` controller, max uses 2, 6 joiners;
`C1` controller, max uses 1, 5 joiners. N is the max uses and J the number of joiners. The seed (`random.Random(seed)`) draws:
the order of the groups' controllers, which controller each joiner uses (every one of m1, m2, m3 gets at least one joiner of
a group), the release offset of each joiner (0 to 2,000 microseconds after the common start), the install id of each joiner
and which controller issues the 4 tokens. Install ids are fixed by the seed (`--salt` gives other ones for a rerun on a cluster
that holds them).

## Rows, per group of every seed

- A (before): the token is `active`, with `uses_left` N, `role` `join` or `join-control-plane`, on all 3 controllers; no machine
  row exists for any of the J install ids on any controller.
- B1 (release): the spread of the J request-write times on the client is at most 5 ms (5,000 microseconds); every one of m1, m2,
  m3 receives at least one request.
- B2 (overlap): every request of the group was written before the first byte of any answer of the group arrived.
- C (answers): exactly N of the J answers have status 200 with a machine id and a block; the N machine ids are distinct and the N
  blocks are distinct; the other J - N answers have a status of 400 or more and carry no machine id and no block. The statuses
  and the error texts are recorded; the text that comes from the state machine (`the join token has no uses left`) is told
  from the text of the early check of the receiving node (`join token has no uses left`).
- D (state): after the 3 controllers hold the same number of machine rows (read until they agree, at most 15 s), on each
  of the 3 controllers: exactly N machine rows have the token; their install ids are the install ids of the N answers with 200 and
  their ids and blocks are those of the answers; the J - N other install ids have no machine row; the number of machine rows grew
  by exactly N.
- E (uses): the token's `uses_left` is 0 and its state is `active` on all 3 controllers.
- F (equal): the machine rows (id, install id, joined, token, block) and the token rows read from the 3 controllers are equal.

At the end of every seed (S): no block is held by two machine rows (the number of distinct blocks equals the number of rows).

## Rows, once for the whole run

- G1: after seed 100 the 3 controllers hold equal machine rows and token rows; the number of machine rows is the number at the
  start plus 600 (6 per seed); the distinct blocks equal the rows; all 400 tokens have `uses_left` 0.
- G2: the audit line `machine.joined` names each of the 400 tokens as many times as it has registered machines (2, 1, 2, 1 per
  seed), 600 lines in all, in the journals of the 3 controllers together.
- G3: the 3 controllers are the 3 voters with quorum at the start and the end of the run, and the leader is named.

## Live part (rows L)

Five machines (m1 to m5); m1 is initialised, m2 and m3 join as controllers (3 voters). Then `nca machine invite --role worker
--max-uses 1` on m1 gives one token, and m4 and m5 each run `nca join` with that token, m4 through the peer m1 and m5 through
the peer m2, both started at one moment (each machine waits for the same target time on the shared clock, then runs `nca join`).
The live part runs first, on the cluster before the seeds.

- L1: the token is `active` with `uses_left` 1 on the 3 controllers; the cluster has 3 machines; m4 and m5 are not enrolled.
- L2 (release): the two `nca join` processes start within 50 ms of each other (measured in the machines just before the
  command is run), and the 2 join requests arrive at the controllers within 50 ms of each other (packet captures); the measured
  numbers are reported whatever they are.
- L3 (answers): exactly one of the 2 commands exits 0 and enrols; the other exits with a non-zero code and an error text.
- L4 (state): after the winner is joined, `nca machines` on a controller lists 4 machines, the token's `uses_left` is 0 on the
  3 controllers, the machine rows of the 3 controllers are equal, and the loser has no machine row (its install id is in no
  row) and no block (4 rows, 4 distinct blocks).

Reading of the arrival time of a request at a controller (fixed before the counted run, after a trial on the cluster that was
then thrown away): tcpdump on each controller keeps the packets to port 7400 whose TCP payload starts with a TLS application-data
record (byte `0x17`); the request is the first such packet of at least 300 payload bytes of a connection at or after the
client's write (seeds) or at or after the start of the `nca join` process (live part); the client's own Finished record is
smaller. Its capture time (nanoseconds, the controller's receive time) is the arrival. In the live part every packet of that kind
from the joiner's address is stored in `live.json` beside the one taken as the request. The packet captures are kept out of the
repository (they hold encrypted requests).

## Negative control

The check is run unchanged on a fresh cluster of the same shape whose controllers run a binary built from
`state-machine-skips-uses-check.patch` (the state machine no longer refuses a registration for a token whose `uses_left` is 0;
the check of the receiving node's own view stays). The expected failure is the one the record names: more than N machines
registered through a token (rows C and D, and the count of rows in G1) in seeds where the joiners race.

## Not to be claimed

Duplicated and retried requests in flight (a sentence of the record's SPEC, not of its PASS line) are not in the groups: a retry
that is not charged again is the record IDM-002. The server-side arrival times are read from packet captures; no request is
traced inside the daemon.
