---- MODULE WebhookProtocol ----
EXTENDS Naturals, FiniteSets
CONSTANTS Nodes, Clients, Hooks, Focus, Mode, Mutant, Count
VARIABLES leader, epoch, fenced,settled, subs, cursor, claim, wire, high, floor,
          types, clock, down, outage, lost, stopped, active, old,
          sent, receipts, due, inherited, stale, bad
vars == <<leader,epoch,fenced,settled,subs,cursor,claim,wire,high,floor,types,clock,
         down,outage,lost,stopped,active,old,sent,receipts,due,inherited,stale,bad>>
Zero == "none"
Rooms == {"R1","R2"}
Events == 1..Count
Kinds == {"matching","other"}
Revs == 1..4
Epochs == 1..2
Packet == [hook:Hooks, epoch:Epochs, rev:Revs, event:Events, base:0..Count,
           url:Rooms, phase:{"flight","receipt","proposed"}]
Claim == [epoch:Epochs,rev:Revs,event:Events,base:0..Count]
EmptyClaim == [epoch |-> 0,rev |-> 0,event |-> 0,base |-> 0]
Config == [rev:Revs,url:Rooms \cup {Zero},filter:SUBSET Kinds]
Match(s,e) == s.filter = {} \/ types[e] \in s.filter
Available(h) == subs[h].url # Zero
Current(h) == Available(h) /\ cursor[h] < high /\ cursor[h]+1 >= floor
Dispatchable == active /\ fenced
Mark(p) == <<p.hook,p.event,p.url,p.epoch>>
Token(p) == [epoch |-> p.epoch,rev |-> p.rev,event |-> p.event,base |-> p.base]
Valid(p) == Available(p.hook)
            /\ p.rev = subs[p.hook].rev /\ p.epoch = epoch
            /\ p.base = cursor[p.hook] /\ Token(p) = claim[p.hook]
PrefixValid(p,h) == Available(h) /\ p.rev = subs[h].rev
                    /\ p.epoch = epoch-1 /\ p.base = cursor[h] /\ Token(p) = claim[h]

TypeOK ==
    /\ leader \in Nodes /\ epoch \in Epochs /\ fenced \in BOOLEAN /\ settled \in BOOLEAN
    /\ subs \in [Hooks -> Config] /\ cursor \in [Hooks -> 0..Count]
    /\ claim \in [Hooks -> Claim \cup {EmptyClaim}] /\ wire \subseteq Packet
    /\ high \in 0..Count /\ floor \in 1..(Count+1) /\ types \in [Events -> Kinds]
    /\ clock \in 0..1 /\ down \in Hooks \cup {Zero}
    /\ outage \in BOOLEAN /\ lost \in BOOLEAN /\ stopped \subseteq Nodes
    /\ active \in BOOLEAN /\ old \subseteq Nodes
    /\ sent \subseteq (Hooks \X Events)
    /\ receipts \subseteq (Hooks \X Events \X Rooms \X Epochs)
    /\ due \in 0..Count /\ inherited \in BOOLEAN /\ stale \in BOOLEAN
    /\ bad \subseteq {"grant","completion","activate"}

Init ==
    /\ leader \in Nodes /\ epoch = 1 /\ fenced = FALSE /\ settled = TRUE
    /\ subs = [h \in Hooks |-> [rev |-> 1,url |-> "R1",filter |-> {}]]
    /\ cursor = [h \in Hooks |-> 0] /\ claim = [h \in Hooks |-> EmptyClaim]
    /\ wire = {} /\ high = 0 /\ floor = 1 /\ types = [e \in Events |-> "matching"]
    /\ clock = 0 /\ down = Zero /\ outage = FALSE /\ lost = FALSE
    /\ stopped = {} /\ active = (Mode # "upgrade")
    /\ old = IF Mode = "upgrade" THEN Nodes ELSE {}
    /\ sent = {} /\ receipts = {} /\ due = 0
    /\ inherited = FALSE /\ stale = FALSE /\ bad = {}

Publish(c) ==
    /\ c \in Clients /\ high < Count /\ settled
    /\ high' = high+1
    /\ types' = [types EXCEPT ![high+1] =
         IF Mode = "edit" /\ c # CHOOSE x \in Clients : TRUE THEN "other" ELSE "matching"]
    /\ UNCHANGED <<leader,epoch,fenced,settled,subs,cursor,claim,wire,floor,clock,
                   down,outage,lost,stopped,active,old,sent,receipts,due,inherited,stale,bad>>

StopOld(n) ==
    /\ Mode = "upgrade" /\ n \in old \ stopped
    /\ stopped' = stopped \cup {n}
    /\ UNCHANGED <<leader,epoch,fenced,settled,subs,cursor,claim,wire,high,floor,types,clock,
                   down,outage,lost,active,old,sent,receipts,due,inherited,stale,bad>>

ReplaceOld(n) ==
    /\ n \in old \cap stopped
    /\ old' = old \ {n}
    /\ UNCHANGED <<leader,epoch,fenced,settled,subs,cursor,claim,wire,high,floor,types,clock,
                   down,outage,lost,stopped,active,sent,receipts,due,inherited,stale,bad>>

Activate ==
    /\ Mode = "upgrade" /\ ~active
    /\ (old = {} \/ Mutant = "activate_mixed")
    /\ active' = TRUE
    /\ bad' = IF old = {} THEN bad ELSE bad \cup {"activate"}
    /\ UNCHANGED <<leader,epoch,fenced,settled,subs,cursor,claim,wire,high,floor,types,clock,
                   down,outage,lost,stopped,old,sent,receipts,due,inherited,stale>>

Elect(n) ==
    /\ active /\ Mode \in {"recovery","edit","trim"}
    /\ epoch = 1 /\ fenced /\ n # leader
    /\ leader' = n /\ epoch' = 2 /\ fenced' = FALSE /\ settled' = FALSE
    /\ UNCHANGED <<subs,cursor,claim,wire,high,floor,types,clock,down,outage,lost,
                   stopped,active,old,sent,receipts,due,inherited,stale,bad>>

ResolvePrefix(keep) ==
    LET passed(h) == {p \in wire : p.hook = h /\ p.phase = "proposed" /\ PrefixValid(p,h)}
        resolved(h) == IF keep /\ passed(h) # {}
                       THEN (CHOOSE p \in passed(h) : TRUE).event ELSE cursor[h]
    IN /\ active /\ ~settled /\ epoch = 2
       /\ settled' = TRUE
       /\ cursor' = [k \in Hooks |-> resolved(k)]
       /\ inherited' = (inherited \/ resolved(Focus) > cursor[Focus])
       /\ wire' = {p \in wire : p.phase # "proposed"}
       /\ UNCHANGED <<leader,epoch,fenced,subs,claim,high,floor,types,clock,down,outage,lost,
                      stopped,active,old,sent,receipts,due,stale,bad>>

Fence ==
    LET h == Focus
    IN /\ active /\ ~fenced /\ settled
       /\ fenced' = TRUE
       /\ cursor' = [k \in Hooks |-> IF Mutant = "resume_from_sent" /\ epoch = 2
                                      /\ <<k,cursor[k]+1>> \in sent
                                     THEN cursor[k]+1 ELSE cursor[k]]
       /\ due' = IF Mode = "recovery" /\ epoch = 2 /\ Available(h) /\ cursor[h] < high
                    /\ \E r \in receipts : r[1] = h /\ r[2] = cursor[h]+1
                 THEN cursor[h]+1 ELSE due
       /\ claim' = [k \in Hooks |-> EmptyClaim]
       /\ UNCHANGED <<leader,epoch,settled,subs,wire,high,floor,types,clock,down,outage,lost,
                      stopped,active,old,sent,receipts,inherited,stale,bad>>
Change(c,filter) ==
    LET h == Focus
        before == subs[h]
        route == CASE before.rev = 1 -> "R2"
                      [] before.rev = 2 -> Zero
                      [] OTHER          -> "R1"
        s == [rev |-> before.rev+1,url |-> route,
              filter |-> IF route = Zero THEN {} ELSE filter]
    IN /\ Mode = "edit" /\ settled /\ c \in Clients /\ before.rev < 4
       /\ subs' = [subs EXCEPT ![h] = s]
       /\ cursor' = IF before.url = Zero THEN [cursor EXCEPT ![h] = high] ELSE cursor
       /\ claim' = [claim EXCEPT ![h] = EmptyClaim]
       /\ UNCHANGED <<leader,epoch,fenced,settled,wire,high,floor,types,clock,down,outage,lost,
                      stopped,active,old,sent,receipts,due,inherited,stale,bad>>

ClaimWebhook(h) ==
    LET s == subs[h]
        replay == Mutant = "replay_settled" /\ h = Focus /\ inherited /\ epoch = 2
        e == IF replay THEN cursor[h] ELSE cursor[h]+1
        g == IF Mutant = "send_worker_snapshot" /\ s.rev = 2
             THEN [rev |-> 1,url |-> "R1",filter |-> {}] ELSE s
        p == [hook |-> h,epoch |-> epoch,rev |-> g.rev,event |-> e,base |-> cursor[h],
              url |-> g.url,phase |-> "flight"]
    IN /\ Dispatchable /\ (Current(h) \/ replay)
       /\ Match(g,e)
       /\ ~(\E w \in wire : w.hook = h /\ w.epoch = epoch /\ w.rev = g.rev)
       /\ claim' = [claim EXCEPT ![h] = Token(p)]
       /\ wire' = wire \cup {p}
       /\ sent' = sent \cup {<<h,e>>}
       /\ bad' = IF g # s THEN bad \cup {"grant"} ELSE bad
       /\ UNCHANGED <<leader,epoch,fenced,settled,subs,cursor,high,floor,types,clock,down,
                      outage,lost,stopped,active,old,receipts,due,inherited,stale>>

SkipWebhook(h) ==
    /\ Dispatchable /\ Current(h) /\ ~Match(subs[h],cursor[h]+1)
    /\ cursor' = [cursor EXCEPT ![h] = @+1]
    /\ UNCHANGED <<leader,epoch,fenced,settled,subs,claim,wire,high,floor,types,clock,down,
                   outage,lost,stopped,active,old,sent,receipts,due,inherited,stale,bad>>

ReceiverReply(p) ==
    /\ p.phase = "flight" /\ p.hook # down
    /\ wire' = (wire \ {p}) \cup {[p EXCEPT !.phase = "receipt"]}
    /\ receipts' = receipts \cup {Mark(p)}
    /\ stale' = (stale \/ p.rev # subs[p.hook].rev)
    /\ UNCHANGED <<leader,epoch,fenced,settled,subs,cursor,claim,high,floor,types,clock,down,
                   outage,lost,stopped,active,old,sent,due,inherited,bad>>

LoseAck(p) ==
    /\ p.phase = "receipt" /\ ~lost
    /\ wire' = wire \ {p} /\ lost' = TRUE
    /\ UNCHANGED <<leader,epoch,fenced,settled,subs,cursor,claim,high,floor,types,clock,down,
                   outage,stopped,active,old,sent,receipts,due,inherited,stale,bad>>

ProposeAck(p) ==
    /\ p.phase = "receipt"
    /\ IF p.epoch = epoch \/ Mutant = "ack_stale_generation"
          THEN wire' = (wire \ {p}) \cup {[p EXCEPT !.phase = "proposed"]}
          ELSE wire' = wire \ {p}
    /\ UNCHANGED <<leader,epoch,fenced,settled,subs,cursor,claim,high,floor,types,clock,down,
                   outage,lost,stopped,active,old,sent,receipts,due,inherited,stale,bad>>

ApplyAck(p) ==
    /\ fenced /\ p.phase = "proposed"
    /\ wire' = wire \ {p}
    /\ IF Valid(p) \/ (Mutant = "ack_stale_generation" /\ p.event > cursor[p.hook])
          THEN /\ cursor' = [cursor EXCEPT ![p.hook] = p.event]
               /\ bad' = IF Valid(p) THEN bad ELSE bad \cup {"completion"}
          ELSE UNCHANGED <<cursor,bad>>
    /\ UNCHANGED <<leader,epoch,fenced,settled,subs,claim,high,floor,types,clock,down,
                   outage,lost,stopped,active,old,sent,receipts,due,inherited,stale>>

ReceiverDown(h) ==
    /\ Mode = "trim" /\ ~outage
    /\ outage' = TRUE /\ down' = h
    /\ UNCHANGED <<leader,epoch,fenced,settled,subs,cursor,claim,wire,high,floor,types,clock,
                   lost,stopped,active,old,sent,receipts,due,inherited,stale,bad>>
ReceiverUp ==
    /\ down # Zero /\ down' = Zero
    /\ UNCHANGED <<leader,epoch,fenced,settled,subs,cursor,claim,wire,high,floor,types,clock,
                   outage,lost,stopped,active,old,sent,receipts,due,inherited,stale,bad>>
Age ==
    /\ Mode \in {"trim","stamp"} /\ high = Count /\ clock = 0 /\ clock' = 1
    /\ UNCHANGED <<leader,epoch,fenced,settled,subs,cursor,claim,wire,high,floor,types,down,
                   outage,lost,stopped,active,old,sent,receipts,due,inherited,stale,bad>>

SafeFloor(b) == b <= high+1 /\ \A h \in Hooks : Available(h) => b <= cursor[h]+1
TrimEvents ==
    LET candidates == {b \in floor..(high+1) :
             CASE Mutant = "trim_to_acknowledged_webhook" -> b <= cursor[Focus]+1
               [] Mutant = "keep_quiet_tail" -> SafeFloor(b) /\ b <= high
               [] Mode = "stamp" /\ Mutant # "trim_newer_prefix" -> SafeFloor(b) /\ b <= 1
               [] OTHER -> SafeFloor(b)}
        bound == CHOOSE b \in candidates : \A x \in candidates : b >= x
    IN /\ Mode \in {"trim","stamp"} /\ Dispatchable /\ clock = 1 /\ candidates # {} /\ bound > floor
       /\ floor' = bound
       /\ UNCHANGED <<leader,epoch,fenced,settled,subs,cursor,claim,wire,high,types,clock,down,
                      outage,lost,stopped,active,old,sent,receipts,due,inherited,stale,bad>>

Next ==
    \/ \E c \in Clients : Publish(c) \/ \E f \in SUBSET Kinds : Change(c,f)
    \/ \E n \in Nodes : Elect(n) \/ StopOld(n) \/ ReplaceOld(n)
    \/ \E b \in BOOLEAN : ResolvePrefix(b)
    \/ \E h \in Hooks : ClaimWebhook(h) \/ SkipWebhook(h) \/ ReceiverDown(h)
    \/ \E p \in wire : ReceiverReply(p) \/ LoseAck(p) \/ ProposeAck(p) \/ ApplyAck(p)
    \/ Fence \/ Activate \/ ReceiverUp \/ Age \/ TrimEvents
    \/ UNCHANGED vars

Spec == Init /\ [][Next]_vars
LiveSpec == Spec
    /\ WF_vars(\E b \in BOOLEAN : ResolvePrefix(b)) /\ WF_vars(Fence)
    /\ \A h \in Hooks : WF_vars(ClaimWebhook(h))
    /\ WF_vars(\E p \in wire : ReceiverReply(p))
    /\ WF_vars(\E p \in wire : ProposeAck(p) \/ ApplyAck(p))
    /\ WF_vars(ReceiverUp) /\ WF_vars(TrimEvents)

Retried == due > 0 /\ <<Focus,due,"R1",2>> \in receipts
REC024_ResendAfterCrashBeforeAck == [](due > 0 => <>Retried)
REC024_CommittedCursorSuppressesReplay ==
    Mode # "recovery" \/ ~inherited \/ ~ (<<Focus,1,"R1",2>> \in receipts)
COR110_DeliveryFollowsSubscription == bad \cap {"grant","completion"} = {}
RES020_RetainsUnread == SafeFloor(floor)
RES020_TrimsQuietTail == [](clock = 1 /\ SafeFloor(high+1) => <>(floor = high+1))
PreservesFirstFresh == Mode # "stamp" \/ floor = 1
OfflineActivation == "activate" \notin bad

InheritedCompletion == inherited /\ cursor[Focus] >= 1 /\ <<Focus,1,"R1",1>> \in receipts
                        /\ <<Focus,1,"R1",2>> \notin receipts /\ fenced
ReplacementRoute == <<Focus,1,"R1",1>> \in receipts /\ <<Focus,1,"R2",1>> \in receipts
StaleArrival == stale /\ subs[Focus].rev = 4
TrimPins == clock = 1 /\ down # Zero /\ cursor[Focus] = high
            /\ cursor[down] < cursor[Focus] /\ floor = cursor[down]+1
QuietTailRemoved == clock = 1 /\ floor = high+1
ConcurrentRequests == Cardinality({p.hook : p \in {q \in wire : q.phase = "flight"}}) >= 2
NotConcurrentRequests == ~ConcurrentRequests
NotInheritedCompletion == ~InheritedCompletion
ReceivedReplayAfterLostAck == Retried /\ lost
NotReceivedReplayAfterLostAck == ~ReceivedReplayAfterLostAck
FilteredByEdit == subs[Focus].rev = 2 /\ cursor[Focus] > 0
                  /\ ~Match(subs[Focus],cursor[Focus]) /\ receipts = {}
NotFilteredByEdit == ~FilteredByEdit
NotReplacementRoute == ~ReplacementRoute
NotStaleArrival == ~StaleArrival
NotTrimPins == ~TrimPins
NotQuietTailRemoved == ~QuietTailRemoved
Activated == active
NotActivated == ~Activated
====
