------------------------------ MODULE SwimJoin ------------------------------
EXTENDS Integers, FiniteSets

CONSTANTS j1, j2, seed1, seed2, Profile, Mutant

ASSUME Cardinality({j1, j2, seed1, seed2}) = 4
ASSUME Profile \in {"coverage", "fault", "auth", "churn", "legacy"}

Clients == {j1, j2}
Seeds == {seed1, seed2}
Slots == {1, 2}
Pieces == {1, 2}
MaxRequests == 4

VARIABLE state

InitiallyKnown == IF Profile = "coverage" THEN SUBSET Slots ELSE {{}}

Flow(c, held) ==
    [stage |-> "initial", capable |-> Profile # "legacy" \/ c = j1,
     lease |-> 0, peer |-> IF c = j1 THEN seed1 ELSE seed2, endpoint |-> 1,
     snapshot |-> 0, known |-> [slot \in Slots |-> IF slot \in held THEN 1 ELSE 0],
     opened |-> {}, certified |-> {}, proof |-> {}, seen |-> [slot \in Slots |-> {}],
     copies |-> [slot \in Slots |-> 0], retry |-> {}, spent |-> 0, afterDone |-> FALSE,
     advanced |-> FALSE, recovered |-> FALSE, fallback |-> FALSE]

Init ==
    \E held \in InitiallyKnown:
       state = [flow |-> [c \in Clients |-> Flow(c, IF c = j1 THEN held
                                                   ELSE IF Profile \in {"fault", "churn"} THEN {1} ELSE {})],
                revision |-> 1, upgraded |-> IF Profile = "legacy" THEN {seed2} ELSE Seeds,
                packets |-> {}, lost |-> FALSE, expired |-> FALSE, injection |-> "none",
                replayed |-> FALSE, duplicated |-> FALSE, reordered |-> FALSE, badAuth |-> FALSE,
                badScope |-> FALSE, badSnapshot |-> FALSE, badWire |-> FALSE]

Packet(c, f, slot, piece, revision) ==
    [requester |-> c, peer |-> f.peer, endpoint |-> f.endpoint, lease |-> f.lease,
     slot |-> slot, piece |-> piece, revision |-> revision, count |-> 2, valid |-> TRUE,
     delivery |-> "original"]

Scoped(c, f, pkt) ==
    /\ pkt.requester = c
    /\ pkt.peer = f.peer
    /\ pkt.endpoint = f.endpoint
    /\ pkt.lease = f.lease
    /\ pkt.slot \in f.opened
    /\ pkt.count = 2

BudgetAvailable(f) == f.spent < MaxRequests \/ Mutant = "exceed-budget"

Open(c) ==
    LET f == state.flow[c]
        compact == f.capable /\ f.peer \in state.upgraded
        matching == \A i \in Slots: f.known[i] = state.revision
        stage == IF compact THEN IF matching THEN "done" ELSE "compact" ELSE "legacy"
    IN /\ f.stage = "initial"
       /\ BudgetAvailable(f)
       /\ state' = [state EXCEPT !.flow[c].stage = stage,
                               !.flow[c].snapshot = IF compact THEN state.revision ELSE 0,
                               !.flow[c].proof = IF compact /\ matching THEN Slots ELSE {},
                               !.flow[c].certified = IF compact /\ matching THEN Slots ELSE {},
                               !.flow[c].spent = @ + 1,
                               !.flow[c].fallback = ~compact,
                               !.badWire = @ \/ (~compact /\ Mutant = "compact-to-legacy")]

ApplyRangeProof(c, slot) ==
    LET f == state.flow[c]
        certified == f.certified \cup {slot}
    IN /\ f.stage = "compact"
       /\ slot \notin f.certified
       /\ f.known[slot] = f.snapshot
       /\ state' = [state EXCEPT !.flow[c].proof = @ \cup {slot},
                               !.flow[c].certified = certified,
                               !.flow[c].stage = IF certified = Slots \/ Mutant = "stop-on-known"
                                                 THEN "done" ELSE "compact"]

SnapshotFor(f) == IF Mutant = "current-roster" THEN state.revision ELSE f.snapshot

RequestSlot(c, slot) ==
    LET f == state.flow[c]
        rev == SnapshotFor(f)
    IN /\ f.stage = "compact"
       /\ slot \notin f.opened \cup f.certified
       /\ BudgetAvailable(f)
       /\ state' = [state EXCEPT !.flow[c].opened = @ \cup {slot},
                               !.flow[c].spent = @ + 1,
                               !.packets = @ \cup {Packet(c, f, slot, k, rev) : k \in Pieces},
                               !.badSnapshot = @ \/ rev # f.snapshot]

RequestMissing(c, slot) ==
    LET f == state.flow[c]
        rev == SnapshotFor(f)
        missing == Pieces \ f.seen[slot]
    IN /\ f.stage = "compact"
       /\ slot \in f.retry \ f.certified
       /\ Mutant # "never-retry"
       /\ BudgetAvailable(f)
       /\ state' = [state EXCEPT !.flow[c].retry = @ \ {slot},
                               !.flow[c].spent = @ + 1,
                               !.packets = @ \cup {Packet(c, f, slot, k, rev) : k \in missing},
                               !.badSnapshot = @ \/ rev # f.snapshot]

NextPeriod(c) ==
    /\ state.flow[c].stage \in {"initial", "compact"}
    /\ state.flow[c].spent >= MaxRequests
    /\ state' = [state EXCEPT !.flow[c].spent = 0]

InstallPiece(c, pkt) ==
    LET f == state.flow[c]
        slot == pkt.slot
        seen == f.seen[slot] \cup {pkt.piece}
        copies == f.copies[slot] + 1
        complete == seen = Pieces \/ (Mutant = "count-duplicates" /\ copies = 2)
        certified == IF complete THEN f.certified \cup {slot} ELSE f.certified
        incarnation == IF Mutant = "overwrite-replay" \/ pkt.revision > f.known[slot]
                       THEN pkt.revision ELSE f.known[slot]
    IN /\ pkt \in state.packets
       /\ f.stage = "compact"
       /\ pkt.requester = c
       /\ slot \notin f.certified
       /\ pkt.valid \/ Mutant = "trust-unauthenticated"
       /\ Scoped(c, f, pkt) \/ Mutant = "accept-old-lease"
       /\ pkt.revision = f.snapshot
       /\ pkt.piece \notin f.seen[slot] \/ Mutant = "count-duplicates"
       /\ state' = [state EXCEPT !.flow[c].seen[slot] = seen,
                               !.flow[c].copies[slot] = copies,
                               !.flow[c].certified = certified,
                               !.flow[c].known[slot] = IF complete THEN incarnation ELSE @,
                               !.flow[c].recovered = @ \/ (complete /\ state.lost),
                               !.flow[c].stage = IF certified = Slots THEN "done" ELSE "compact",
                               !.packets = @ \ {pkt},
                               !.reordered = @ \/ (pkt.piece = 2 /\ 1 \notin f.seen[slot]),
                               !.badAuth = @ \/ ~pkt.valid,
                               !.badScope = @ \/ ~Scoped(c, f, pkt)]

DiscardPiece(pkt) ==
    LET c == pkt.requester
        f == state.flow[c]
    IN /\ pkt \in state.packets
       /\ \/ f.stage # "compact"
          \/ pkt.slot \in f.certified
          \/ ~pkt.valid
          \/ ~Scoped(c, f, pkt)
          \/ pkt.revision # f.snapshot
          \/ pkt.piece \in f.seen[pkt.slot]
       /\ state' = [state EXCEPT !.packets = @ \ {pkt}]

LosePiece(pkt) ==
    LET f == state.flow[j1] IN
    /\ Profile = "fault"
    /\ ~state.lost
    /\ pkt \in state.packets
    /\ f.stage = "compact"
    /\ Scoped(j1, f, pkt)
    /\ pkt.piece \notin f.seen[pkt.slot]
    /\ pkt.slot \notin f.certified
    /\ state' = [state EXCEPT !.lost = TRUE, !.packets = @ \ {pkt},
                            !.flow[j1].retry = @ \cup {pkt.slot}]

ExpireTransfer(peer, endpoint) ==
    LET f == state.flow[j1] IN
    /\ Profile \in {"fault", "churn", "legacy"}
    /\ ~state.expired
    /\ f.stage = "compact"
    /\ f.opened # {}
    /\ state' = [state EXCEPT !.expired = TRUE,
                            !.packets = {p \in state.packets : p.requester # j1},
                            !.flow[j1].stage = "initial", !.flow[j1].lease = 1,
                            !.flow[j1].peer = peer, !.flow[j1].endpoint = endpoint,
                            !.flow[j1].snapshot = 0, !.flow[j1].opened = {},
                            !.flow[j1].certified = {}, !.flow[j1].proof = {},
                            !.flow[j1].seen = [i \in Slots |-> {}],
                            !.flow[j1].copies = [i \in Slots |-> 0], !.flow[j1].retry = {}]

InjectUntrusted(kind) ==
    LET f == state.flow[j1]
        pkt == Packet(j1, f, 1, 1, f.snapshot)
        injected == CASE kind = "invalid-tag" -> [pkt EXCEPT !.valid = FALSE]
                      [] kind = "old-lease" -> [pkt EXCEPT !.lease = 0]
                      [] kind = "other-endpoint" -> [pkt EXCEPT !.endpoint = 3 - f.endpoint]
                      [] OTHER -> [pkt EXCEPT !.count = 1]
    IN /\ \/ (Profile \in {"fault", "churn", "legacy"} /\ kind = "old-lease")
          \/ (Profile = "auth" /\ kind \in {"invalid-tag", "other-endpoint", "bad-count"})
       /\ state.injection = "none"
       /\ f.stage = "compact"
       /\ 1 \in f.opened \ f.certified
       /\ kind # "old-lease" \/ f.lease = 1
       /\ state' = [state EXCEPT !.injection = kind,
                               !.packets = @ \cup {[injected EXCEPT !.delivery = "injected"]}]

RepeatPiece(pkt) ==
    LET f == state.flow[j1] IN
    /\ Profile = "coverage"
    /\ ~state.duplicated
    /\ pkt \in state.packets
    /\ pkt.requester = j1
    /\ pkt.delivery = "original"
    /\ f.stage = "compact"
    /\ state' = [state EXCEPT !.duplicated = TRUE,
                            !.packets = @ \cup {[pkt EXCEPT !.delivery = "duplicate"]}]

ReplayAfterCompletion ==
    LET f == state.flow[j1] IN
    /\ Profile = "coverage"
    /\ ~state.replayed
    /\ f.stage = "done"
    /\ state' = [state EXCEPT !.replayed = TRUE,
                            !.packets = @ \cup {Packet(j1, f, 1, 1, f.snapshot)}]

RerequestAfterCompletion ==
    /\ Mutant = "reopen-done"
    /\ state.replayed
    /\ state.flow[j1].stage = "done"
    /\ ~state.flow[j1].afterDone
    /\ state' = [state EXCEPT !.flow[j1].afterDone = TRUE]

ExceedBudget ==
    /\ Mutant = "exceed-budget"
    /\ state.flow[j1].stage = "compact"
    /\ state.flow[j1].spent = MaxRequests
    /\ state' = [state EXCEPT !.flow[j1].spent = @ + 1]

AdvanceSeedRoster ==
    /\ Profile = "churn"
    /\ state.revision = 1
    /\ state.flow[j1].stage = "compact"
    /\ state' = [state EXCEPT !.revision = 2]

ObserveFreshIncarnation ==
    /\ Profile = "churn"
    /\ state.flow[j1].stage = "compact"
    /\ ~state.flow[j1].advanced
    /\ state' = [state EXCEPT !.flow[j1].known[1] = 2, !.flow[j1].advanced = TRUE]

UpgradeSeed ==
    /\ Profile = "legacy"
    /\ seed1 \notin state.upgraded
    /\ state' = [state EXCEPT !.upgraded = @ \cup {seed1}]

FinishLegacy(c) ==
    /\ state.flow[c].stage = "legacy"
    /\ state' = [state EXCEPT !.flow[c].stage = "legacy-closed"]

Next ==
    \/ \E c \in Clients:
          \/ Open(c) \/ NextPeriod(c) \/ FinishLegacy(c)
          \/ \E slot \in Slots: ApplyRangeProof(c, slot) \/ RequestSlot(c, slot) \/ RequestMissing(c, slot)
    \/ \E pkt \in state.packets:
          \/ InstallPiece(pkt.requester, pkt) \/ DiscardPiece(pkt) \/ LosePiece(pkt) \/ RepeatPiece(pkt)
    \/ \E peer \in Seeds, endpoint \in {1, 2}: ExpireTransfer(peer, endpoint)
    \/ \E kind \in {"invalid-tag", "old-lease", "other-endpoint", "bad-count"}: InjectUntrusted(kind)
    \/ ReplayAfterCompletion \/ RerequestAfterCompletion \/ ExceedBudget
    \/ AdvanceSeedRoster \/ ObserveFreshIncarnation \/ UpgradeSeed

FairWork ==
    \A c \in Clients:
       /\ WF_state(Open(c))
       /\ WF_state(NextPeriod(c))
       /\ WF_state(FinishLegacy(c))
       /\ \A slot \in Slots:
          /\ WF_state(ApplyRangeProof(c, slot) \/ RequestSlot(c, slot))
          /\ WF_state(RequestMissing(c, slot))
          /\ \A piece \in Pieces:
                WF_state(\E packet \in state.packets:
                            packet.slot = slot /\ packet.piece = piece /\ InstallPiece(c, packet))

Spec == Init /\ [][Next]_state /\ FairWork

TypeOK ==
    /\ state.revision \in {1, 2}
    /\ state.upgraded \subseteq Seeds
    /\ \A c \in Clients:
       LET f == state.flow[c] IN
       /\ f.stage \in {"initial", "legacy", "legacy-closed", "compact", "done"}
       /\ f.peer \in Seeds
       /\ f.lease \in {0, 1}
       /\ f.snapshot \in {0, 1, 2}
       /\ f.opened \subseteq Slots /\ f.certified \subseteq Slots /\ f.proof \subseteq Slots
       /\ f.known \in [Slots -> 0..2]
       /\ f.seen \in [Slots -> SUBSET Pieces]

SEC006_GossipForgeryInert == ~state.badAuth
SEC006_NoStaleCoverage == ~state.badScope
SEC006_IncarnationMonotone == state.flow[j1].advanced => state.flow[j1].known[1] = 2
SCA004_CompleteRosterCertified == \A c \in Clients: state.flow[c].stage = "done" => state.flow[c].certified = Slots
SCA004_NoRequestAfterCompletion == \A c \in Clients: ~state.flow[c].afterDone
SCA004_RequestBudget == \A c \in Clients: state.flow[c].spent <= MaxRequests
SCA004_FrozenRoster == ~state.badSnapshot
SCA004_PiecesComplete ==
    \A c \in Clients: LET f == state.flow[c] IN
        \A slot \in f.certified \ f.proof: f.seen[slot] = Pieces
COO001_LegacyWire == ~state.badWire
SCA004_TransferTerminates == <>(\A c \in Clients: state.flow[c].stage \in {"done", "legacy-closed"})

FreshJoinComplete == \A c \in Clients: state.flow[c].stage = "done" /\ state.flow[c].proof = {}
InteriorKnownComplete == state.flow[j1].stage = "done" /\ state.flow[j1].proof = {1} /\ state.flow[j1].seen[2] = Pieces
PreloadedComplete == state.flow[j1].stage = "done" /\ state.flow[j1].proof = Slots /\ state.flow[j1].spent = 1
ReseedAfterLoss == state.expired /\ state.lost /\ state.flow[j1].stage = "done" /\ state.flow[j1].peer = seed2
FreshGossipWins == state.flow[j1].advanced /\ state.flow[j1].stage = "done" /\ state.flow[j1].snapshot = 1
ReleasedFallbackAfterUpgrade == seed1 \in state.upgraded /\ state.flow[j1].fallback /\ state.flow[j1].stage = "legacy-closed"
ReplayAfterDone == state.replayed /\ state.flow[j1].stage = "done" /\ state.packets = {}
ReorderedPiecesComplete == state.reordered /\ state.flow[j1].stage = "done" /\ state.flow[j1].proof = {}
ExpiredReplayAfterLoss == ReseedAfterLoss /\ state.injection = "old-lease" /\ ~state.badScope
ExpiryWithNewerGossip == state.expired /\ state.flow[j1].advanced /\ state.injection = "old-lease"
                         /\ state.flow[j1].stage = "done" /\ state.flow[j1].known[1] = 2
UpgradedTransferRejectsEarlierLease == seed1 \in state.upgraded /\ state.expired
                                      /\ state.injection = "old-lease" /\ state.flow[j1].stage = "done"

NotFreshJoinComplete == ~FreshJoinComplete
NotInteriorKnownComplete == ~InteriorKnownComplete
NotPreloadedComplete == ~PreloadedComplete
NotReseedAfterLoss == ~ReseedAfterLoss
NotFreshGossipWins == ~FreshGossipWins
NotReleasedFallbackAfterUpgrade == ~ReleasedFallbackAfterUpgrade
NotReplayAfterDone == ~ReplayAfterDone
NotReorderedPiecesComplete == ~ReorderedPiecesComplete
NotExpiredReplayAfterLoss == ~ExpiredReplayAfterLoss
NotExpiryWithNewerGossip == ~ExpiryWithNewerGossip
NotUpgradedTransferRejectsEarlierLease == ~UpgradedTransferRejectsEarlierLease
=============================================================================
