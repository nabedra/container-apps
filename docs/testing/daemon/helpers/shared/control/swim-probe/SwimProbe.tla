------------------------------ MODULE SwimProbe -----------------------------
EXTENDS Integers, FiniteSets

CONSTANTS left, right, subject, Profile, Mutant
ASSUME Cardinality({left, right, subject}) = 3
ASSUME Profile \in {"budget", "repair", "epoch"}

Observers == {left, right}
Kinds == {"idle", "regular", "recheck", "verify"}

VARIABLE s

Watcher(c) ==
    [phase |-> 0, selected |-> "idle", probe |-> "idle", used |-> 0,
     incarnation |-> IF c = left THEN 1 ELSE 0,
     verdict |-> IF c = left /\ Profile = "epoch" THEN "suspect"
                ELSE IF c = left \/ Profile = "budget" THEN "alive" ELSE "dead",
     episode |-> IF c = left /\ Profile = "epoch" THEN 1 ELSE 0,
     probeEpoch |-> 0, probeIncarnation |-> 0,
     hint |-> FALSE, admissions |-> 0, failed |-> 0, started |-> FALSE,
     provedAlive |-> FALSE]

Init == s = [w |-> [c \in Observers |-> Watcher(c)], crashed |-> FALSE,
            oldPackets |-> 0, invalidPacket |-> FALSE, lostReply |-> FALSE,
            unauthenticatedHint |-> FALSE, demotedFromOldClaim |-> FALSE,
            ackCleared |-> FALSE, oldCompleted |-> FALSE,
            countedEarlierCheck |-> FALSE, declaredBeforeTwo |-> FALSE]

ReceiveOldDeath(authenticated) ==
    LET f == s.w[left]
        eligible == f.verdict = "alive" /\ (f.admissions = 0 \/ Mutant = "duplicate-hint")
        admit == eligible /\ (authenticated \/ Mutant = "trust-untagged")
        demote == eligible /\ authenticated /\ Mutant = "use-old-death"
    IN /\ Profile = "repair"
       /\ IF authenticated THEN s.oldPackets < 2 ELSE ~s.invalidPacket
       /\ s' = [s EXCEPT !.oldPackets = IF authenticated THEN @ + 1 ELSE @,
                       !.invalidPacket = @ \/ ~authenticated,
                       !.w[left].hint = @ \/ admit,
                       !.w[left].admissions = IF admit THEN @ + 1 ELSE @,
                       !.w[left].verdict = IF demote THEN "dead" ELSE @,
                       !.unauthenticatedHint = @ \/ (admit /\ ~authenticated),
                       !.demotedFromOldClaim = @ \/ demote]

ReadyRecheck(f) == Profile = "budget" \/ (f.verdict = "suspect" /\ f.failed < 2)
ReadyVerify(f) == f.hint /\ Mutant # "ignore-hint"

Pick(f) ==
    CASE Profile = "budget" /\ Mutant = "starve-normal" -> "recheck"
      [] f.phase = 0 -> "regular"
      [] f.phase = 1 /\ ReadyRecheck(f) -> "recheck"
      [] f.phase = 2 /\ ReadyVerify(f) -> "verify"
      [] ReadyRecheck(f) -> "recheck"
      [] ReadyVerify(f) -> "verify"
      [] OTHER -> "regular"

Period(c) ==
    LET f == s.w[c]
        kind == Pick(f)
    IN /\ f.probe = "idle"
       /\ s' = [s EXCEPT !.w[c].phase = (@ + 1) % 3,
                       !.w[c].selected = kind, !.w[c].probe = kind,
                       !.w[c].probeEpoch = f.episode,
                       !.w[c].probeIncarnation = f.incarnation,
                       !.w[c].used = IF Mutant = "extra-probe" /\ kind # "regular" THEN 2 ELSE 1,
                       !.w[c].hint = @ /\ kind # "verify",
                       !.w[c].started = @ \/ kind = "verify"]

FinishProbe(c) ==
    LET f == s.w[c]
        verification == Profile = "repair" /\ f.probe = "verify"
        oldCheck == Profile = "epoch" /\ c = left /\ f.probe = "recheck"
                    /\ f.probeEpoch = 1 /\ f.episode = 2
        matching == f.verdict = "suspect" /\ f.probeEpoch = f.episode
                    /\ f.probeIncarnation = f.incarnation
        failedCheck == f.probe = "recheck" /\ (s.crashed \/ oldCheck)
                       /\ (matching \/ Mutant = "count-earlier-recheck")
        liveCheck == Profile = "repair" /\ f.probe = "recheck" /\ ~s.crashed /\ matching
    IN /\ f.probe # "idle"
       /\ s' = [s EXCEPT !.w[c].probe = "idle",
                       !.w[c].provedAlive = @ \/ (verification /\ ~s.crashed) \/ liveCheck,
                       !.w[c].verdict = IF verification /\ s.crashed THEN "suspect"
                                         ELSE IF liveCheck THEN "alive" ELSE @,
                       !.w[c].episode = IF verification /\ s.crashed THEN @ + 1 ELSE @,
                       !.w[c].failed = IF liveCheck THEN 0 ELSE IF failedCheck THEN @ + 1 ELSE @,
                       !.oldCompleted = @ \/ oldCheck,
                       !.countedEarlierCheck = @ \/ (failedCheck /\ ~matching)]

LoseOneReply ==
    /\ Profile = "repair"
    /\ ~s.lostReply
    /\ s.w[left].probe = "verify"
    /\ s' = [s EXCEPT !.lostReply = TRUE, !.w[left].probe = "idle",
                     !.w[left].verdict = "suspect", !.w[left].episode = @ + 1]

ClearOnIndependentAck(advance) ==
    LET f == s.w[left] IN
    /\ Profile = "epoch"
    /\ ~s.ackCleared
    /\ f.verdict = "suspect" /\ f.episode = 1 /\ f.probe = "recheck"
    /\ s' = [s EXCEPT !.ackCleared = TRUE, !.w[left].verdict = "alive", !.w[left].failed = 0,
                     !.w[left].incarnation = IF advance THEN 2 ELSE @]

BeginNewSuspicion ==
    LET f == s.w[left] IN
    /\ Profile = "epoch"
    /\ s.ackCleared
    /\ f.verdict = "alive" /\ f.episode = 1 /\ f.probe = "recheck"
    /\ s' = [s EXCEPT !.w[left].verdict = "suspect", !.w[left].episode = 2]

ConfirmDeath ==
    /\ s.w[left].verdict = "suspect"
    /\ s.w[left].failed >= IF Mutant = "one-recheck" THEN 1 ELSE 2
    /\ s' = [s EXCEPT !.w[left].verdict = "dead",
                     !.declaredBeforeTwo = @ \/ s.w[left].failed < 2]

ReceiveNewDeath ==
    /\ s.w[left].verdict = "dead"
    /\ s.w[right].incarnation < s.w[left].incarnation
    /\ s.w[left].failed >= 2
    /\ s' = [s EXCEPT !.w[right].incarnation = s.w[left].incarnation,
                     !.w[right].verdict = "dead"]

CrashSubject ==
    /\ Profile = "repair"
    /\ ~s.crashed
    /\ s' = [s EXCEPT !.crashed = TRUE]

Next ==
    \/ \E c \in Observers: Period(c) \/ FinishProbe(c)
    \/ \E authenticated \in BOOLEAN: ReceiveOldDeath(authenticated)
    \/ \E advance \in BOOLEAN: ClearOnIndependentAck(advance)
    \/ BeginNewSuspicion \/ LoseOneReply \/ ConfirmDeath \/ ReceiveNewDeath \/ CrashSubject

FairWork ==
    /\ \A c \in Observers: WF_s(Period(c)) /\ WF_s(FinishProbe(c))
    /\ WF_s(ConfirmDeath)
    /\ WF_s(ReceiveNewDeath)

Spec == Init /\ [][Next]_s /\ FairWork

TypeOK == \A c \in Observers:
    LET f == s.w[c] IN
    /\ f.phase \in 0..2 /\ f.used \in 0..2 /\ f.probe \in Kinds /\ f.selected \in Kinds
    /\ f.incarnation \in 0..2 /\ f.verdict \in {"alive", "suspect", "dead"}
    /\ f.episode \in 0..2 /\ f.failed \in 0..2
    /\ f.admissions \in 0..3

SCA001_OneProbeSlot == \A c \in Observers: s.w[c].used <= 1
SCA001_OrdinaryProgress == \A c \in Observers: []<>(s.w[c].selected = "regular")
SCA002_VerificationProgress == [](s.w[left].hint => <>s.w[left].started)
SEC006_StaleHintInert == ~s.demotedFromOldClaim
SEC006_HintRequiresAuthentication == ~s.unauthenticatedHint
SEC006_OncePerIncarnation == s.w[left].admissions <= 1
SEC006_NoEarlierRecheckCounts == ~s.countedEarlierCheck
SCA003_TwoCompletedRechecks == ~s.declaredBeforeTwo

LiveNewerSurvives == ~s.crashed /\ s.w[left].started /\ s.w[left].provedAlive
                     /\ s.w[left].verdict = "alive" /\ s.w[left].incarnation = 1
NewerDeathConverges == s.crashed /\ s.w[left].started /\ s.w[left].failed = 2
                       /\ \A c \in Observers: s.w[c].verdict = "dead" /\ s.w[c].incarnation = 1
EarlierCheckIgnoredSameIncarnation == s.ackCleared /\ s.oldCompleted /\ s.w[left].incarnation = 1
                                      /\ s.w[left].episode = 2 /\ s.w[left].failed = 0
EarlierCheckIgnoredAfterAdvance == s.ackCleared /\ s.oldCompleted /\ s.w[left].incarnation = 2
                                   /\ s.w[left].episode = 2 /\ s.w[left].failed = 0

NotLiveNewerSurvives == ~LiveNewerSurvives
NotNewerDeathConverges == ~NewerDeathConverges
NotEarlierCheckIgnoredSameIncarnation == ~EarlierCheckIgnoredSameIncarnation
NotEarlierCheckIgnoredAfterAdvance == ~EarlierCheckIgnoredAfterAdvance
=============================================================================
