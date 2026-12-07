# Certify SWIM join roster coverage

The compact protocol in this plan was an experiment at `6db68ce`. It passed
74 of 80 seeded joins and failed the canonical T2 convergence gate. Commit
`446229c` restored the released SWIM source and closed this repair round.
[Final SCA-004 evidence](../docs/testing/daemon/evidence/scalability/SCA-004.md)

The legacy UDP response fits at most 14 fixture members in the authenticated 1,400-byte datagram. A strictly sequential cursor also needs an entire round trip before the next request. The hosted SCA-004 baseline failed all 80 seeds, including every loss-free case. The compact join path needs both filled logical pages and independent requests for page slots. [Baseline membership run](https://github.com/nabedra/container-apps/actions/runs/47721547050)

## Proposed protocol

An initial legacy JSON sync request can carry an optional bounded capability offer and a fresh join nonce. A released seed answers with its legacy page, and the joiner can use the existing cursor path. An upgraded seed uses the authenticated offer to begin a compact transfer. An upgraded seed still answers a released joiner with a legacy page. The new format is scoped to an individual join transfer. Existing probe, relay and incarnation messages use their current format and behavior.

The seed captures an immutable, ordered roster for the transfer. It describes the roster with its member count, slot count, canonical digest and transfer identity bound to the requester identity, observed endpoint and join nonce. The seed retains a bounded number of snapshots and releases each at expiry, completion or shutdown. The roster carries the seed, excludes the requester and omits `Left` entries as the legacy page does. Suspicions stay local. The normal merge compares incarnations when a certified page is applied, so a transfer can finish while fresh gossip continues. One seed cannot extend another seed's lease or provide fragments for its snapshot. A replacement seed opens a new lease and transfer. Partially assembled slots from the old lease are discarded.

Each page slot addresses a distinct contiguous range of the ordered snapshot. A fresh joiner requests the uncovered slots in a window of at most eight outstanding slots. In each join period it emits at most four physical request datagrams, including the open, retries and requests for missing pieces. A slot without its signed pieces waits at least two periods before it is eligible to retry. Missing-piece requests ask only for the remaining pieces when their indices are known. With no loss the open and one request per slot take 5 request datagrams for 200 members and 33 for 2,000. The five-tick fixture delivers a no-loss round trip within six ticks. The window permits four new slots per period through that bound. The existing time limits remain the acceptance gates.

Current IPv4 fixture entries encode in about 16 bytes each, so all 64 entries fit in one compact response. The worst supported IPv6 entry carries an 8-byte ID, up to 10 bytes for a variable-length incarnation, a 16-byte address, a 2-byte port, two 4-byte scope or flow fields and one discriminator. A page at that width fits within three individually authenticated datagrams. Each transmitted datagram must pass the existing 1,400-byte absolute limit. Each piece carries a bounded header, slot index, piece count, member count, lease identity and authenticated sender data. The decoder verifies the existing 32-byte HMAC before interpreting fields or allocating page state. The independent piece limit and per-seed reply budget count every physical response. The server limits concurrent transfers per peer and process, and the client limits incomplete pages and bytes by its window. Duplicate requests can resend pieces within those budgets. A duplicated piece cannot satisfy an additional slot.

SCA-004 says the joiner “stops at the first page that teaches it nothing new.” A page repeating known member IDs can still certify a range of the seed's roster. A duplicate of an already certified range provides zero new coverage. The joiner verifies a full matching roster digest at open when it already holds the roster. A bounded manifest of range bounds and digests can certify other ranges the joiner already holds, including ranges ahead of a discovered gap. Slot digests use the canonical ordered entries, including endpoint and incarnation. A range is complete only after matching the manifest or receiving and validating every piece of its slot. Terminal no-news means that the entire roster is certified and no pulls remain. This preserves first-response completion for a fully preloaded joiner and keeps an interior duplicate from hiding an untouched range. The compact protocol treats range certification as new information. The legacy fallback retains the released peer's first-known-page behavior.

## Design review

SWIM supplies hints. The consensus apply path continues to own machine registration, removal and allocations. The model covers two concurrent joiners and two seed nodes, with a released or upgraded seed, two roster slots and two pieces per slot. The fault profiles include dropped pieces, a packet replayed from the previous lease, an unauthenticated packet, expiry and restart at the same endpoint, a roster change during transfer and upgrade during legacy fallback. One profile combines expiry with a dropped piece and verifies recovery on a replacement seed. The proof abstracts HMAC, concrete bytes, real epochs and duration. Hosted wire and fleet fixtures cover those operational checks.

Independent review identified late pieces from the previous seed after restart, inconsistent metadata on repeated pieces, two transfers sharing a source endpoint, partial held ranges with stale versions, and fresh higher-incarnation gossip racing application of an older certified slot. The receiver checks the full lease and sender tuple before allocating piece state. It accepts a held range only on its canonical digest, charges each physical request, and keeps terminal certification closed when a duplicate arrives. Authentication failures at the production decoder drop before the core can reply, forward or mutate local hints. The existing consensus rule keeps roster evidence out of committed membership decisions.

| Record | Property | Negative control |
|---|---|---|
| SEC-006 | `SEC006_GossipForgeryInert` | Count an unauthenticated piece as accepted coverage. |
| SEC-006 | `SEC006_NoStaleCoverage` | Accept a piece scoped to the prior lease. |
| SEC-006 | `SEC006_IncarnationMonotone` | Apply an old certified row over a higher-incarnation observation. |
| SCA-004 | `SCA004_CompleteRosterCertified` | Stop after a known interior range. |
| SCA-004 | `SCA004_NoRequestAfterCompletion` | Request another slot after complete coverage. |
| SCA-004 | `SCA004_RequestBudget` | Send once more after exhausting the period budget. |
| SCA-004 | `SCA004_FrozenRoster` | Serve a slot from the current roster after the snapshot changes. |
| SCA-004 | `SCA004_PiecesComplete` | Count duplicate pieces toward page completion. |
| SCA-004 | `SCA004_TransferTerminates` | Withhold the retry for a lost piece. |
| COO-001 | `COO001_LegacyWire` | Emit a compact response without a capable receiver. |

The witnesses exercise clean completion, both pieces reordered, a lost piece followed by recovery, stale replay after restart, simultaneous snapshot expiry and loss, complete preloaded roster, partial interior-known coverage and legacy fallback through upgrade. Concrete testing must check the 1,400-byte limit for every physical datagram, request counts including negotiation and retransmission, physical server replies and bytes, all existing seeds, loss, reordered and duplicate pieces, legacy sender and receiver directions, endpoint binding, and the repeated-pull negative control. The SCA-004 performance claim requires both sides to use the compact protocol. Legacy mode preserves interoperability with the released pagination behavior. The COO-001 legacy-wire property checks only the negotiation contribution to that record. Its join and leave timing and committed-side criteria still require their own verification. The formal proof does not establish a numeric timing bound.

Per open, a seed copies at most `MAX_MEMBERS` entries once and produces at most a bounded first group of range digests for a joiner that advertises held data. The fresh path does not need the per-range manifest to start. Each slot visits at most 64 entries and each page requires at most three bounded pieces. The bounded client window holds at most 24 pieces while full certification uses one bit per roster slot. After certification the new transfer emits zero additional pulls.

Run the compact proof with `gh workflow run daemon-design.yml --ref review/system-code-performance -f scope=swim-join`. Fairness applies to open, budget replenish, retry and delivery actions. TLC must exhaust all profiles and match the named mutants and witnesses before these proposed wire changes are used by the daemon. [Model and profiles](../docs/testing/daemon/helpers/shared/control/swim-join)

The first hosted attempt exhausted the coverage and legacy profiles and reached all eight
original witnesses. Its combined fault profile reached 6,394,685 distinct states with
3,800,528 still queued at the 900 s search limit. Mutants whose matched control was that
profile remained unverified. [First proof run](https://github.com/nabedra/container-apps/actions/runs/47726844520)

The refined profiles retain two concurrent clients and separate authentication inputs
from changes to roster contents. The delivery profile overlaps a dropped piece, expiry and
receipt of an old signed piece after reseeding. The churn profile overlaps a newer direct
incarnation, a seed roster change, expiry and stale delivery. The legacy profile includes
capability changes during fallback, then also exercises expiry and replay for a new-mode
transfer. Coverage checks duplicate and reordered pieces before completion and late replay
after completion. The fault and churn profiles start the second requester with one proof
of coverage, so its independent transfer still overlaps the first client without enumerating
an unrelated second two-page delivery permutation. The coverage and authentication profiles
retain two full concurrent transfers.

On expiry the model removes buffered pieces of that lease and permits an explicit old-lease
replay with the previous generation. In a valid implementation every old-generation,
duplicate or malformed piece is rejected before changing coverage, hint state, reply budget
or local incarnation. Such repeated pieces stutter on the checked receiver state. One
representative overlapping replay therefore exposes an acceptance bug without enumerating
every ordering of redundant expired datagrams.

The second hosted run exhausted all five positive profiles, with 42,143, 4,849,
2,231,041, 1,971,981 and 17,970 distinct states across coverage, authentication,
churn, fault and legacy. All ten mutants and eleven witnesses matched. The
coverage audit rejected two transitions enabled only in mutant configurations.
[Second proof run](https://github.com/nabedra/container-apps/actions/runs/47729230936)

The final formal check puts those negative controls on the real protocol
transitions. Reopening requires receipt of a valid current snapshot piece after
completion and is a negative branch of the receiver's discard action. Excess
requests use the budget guard mutant on an actual open, page request or retry.
For example, opening, requesting both slots, retrying a lost piece, expiring the
lease and opening again gives the mutant five requests in one period. The
normal guard forces a new period before that last open. All baseline actions,
properties and matched controls remain subject to the same coverage audit.

The final hosted proof at `4fc53dc` passed that audit and all matched controls
and witnesses. The product candidate is `6db68ce`. It keeps a bounded seed
snapshot available for retries until idle or hard expiry and drops it on leave
or shutdown. Certification closes the requester immediately and requires no
extra close packet. Upgraded and released peers retain the existing authenticated
JSON fallback when the compact offer is absent or unanswered by a released peer.
[Passing proof](https://github.com/nabedra/container-apps/actions/runs/47732878730/job/146346127457)
[Hosted experimental verification](https://github.com/nabedra/container-apps/actions/runs/47737511714)

The compact transfer remains an unshipped experiment. It passed 74 of 80 seeded joins and regressed canonical T2 convergence. Commit `446229cc` restored the released UDP path, and the focused rollback run passed. The large-cluster acceptance failure remains recorded against the released behavior. [Rollback verification](https://github.com/nabedra/container-apps/actions/runs/47745163047) · [SCA-004 evidence](../docs/testing/daemon/evidence/scalability/SCA-004.md)
