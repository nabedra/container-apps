---- MODULE WebhookEdit ----
EXTENDS Naturals
CONSTANTS Nodes, Clients, MaxLoss, MaxOutage, MaxElections, Mutant
VARIABLES subscription, event, receipts, worker, wire, faults, violation
vars == <<subscription,event,receipts,worker,wire,faults,violation>>
None == "none"
Urls == {"R1","R2",None}
Types == {"pod.ready","job.completed"}
Filters == SUBSET Types
Options == [generation:0..3,url:Urls,types:Filters]
Packet == [generation:0..3,url:Urls,phase:{"none","inflight","ack","failed"},epoch:0..MaxElections]
EmptyPacket == [generation |-> 0,url |-> None,phase |-> "none",epoch |-> 0]
Actors == Clients \cup {None}
Matches(config,t) == config.types = {} \/ t \in config.types

TypeOK ==
    /\ subscription \in Options
    /\ event \in [type:Types, author:Actors, advanced:BOOLEAN]
    /\ receipts \subseteq ((0..3) \X (Urls \ {None}) \X (0..MaxElections))
    /\ worker \in [node:Nodes,snapshot:Options]
    /\ wire \in Packet
    /\ faults \in [loss:0..MaxLoss,outages:0..MaxOutage,elections:0..MaxElections,down:Urls]
    /\ violation \in BOOLEAN

Init ==
    /\ subscription = [generation |-> 0,url |-> "R1",types |-> {"pod.ready"}]
    /\ event \in [type:Types,author:{None},advanced:{FALSE}]
    /\ receipts = {}
    /\ worker \in [node:Nodes,snapshot:{subscription}]
    /\ wire = EmptyPacket
    /\ faults = [loss |-> 0,outages |-> 0,elections |-> 0,down |-> None]
    /\ violation = FALSE

PublishEvent(c) ==
    /\ event.author = None
    /\ event' = [event EXCEPT !.author = c]
    /\ UNCHANGED <<subscription,receipts,worker,wire,faults,violation>>

UpdateWebhook(c,types) ==
    /\ c # event.author /\ subscription.generation = 0
    /\ subscription' = [generation |-> 1,url |-> "R2",types |-> types]
    /\ UNCHANGED <<event,receipts,worker,wire,faults,violation>>

DeleteWebhook(c) ==
    /\ c # event.author /\ subscription.generation < 2
    /\ subscription' = [generation |-> 2,url |-> None,types |-> {}]
    /\ UNCHANGED <<event,receipts,worker,wire,faults,violation>>

RecreateWebhook(c) ==
    /\ c # event.author /\ subscription.generation = 2
    /\ subscription' = [generation |-> 3,url |-> "R1",types |-> {}]
    \* A newly created subscription starts after the existing high-water mark.
    /\ event' = [event EXCEPT !.advanced = (event.author # None)]
    /\ UNCHANGED <<receipts,worker,wire,faults,violation>>

ListWebhooks(c) ==
    LET selected == IF Mutant = "list_stale_config" THEN worker.snapshot ELSE subscription
    IN /\ c # event.author
       /\ violation' = (violation \/ selected # subscription)
       /\ UNCHANGED <<subscription,event,receipts,worker,wire,faults>>

RefreshWorker ==
    /\ worker' = [worker EXCEPT !.snapshot = subscription]
    /\ UNCHANGED <<subscription,event,receipts,wire,faults,violation>>

DispatchWebhook ==
    LET selected == IF Mutant = "send_worker_snapshot" THEN worker.snapshot ELSE subscription
    IN /\ event.author # None /\ ~event.advanced /\ wire.phase = "none"
       /\ selected.url # None /\ Matches(selected,event.type)
       /\ wire' = [generation |-> selected.generation,url |-> selected.url,phase |-> "inflight",
                   epoch |-> faults.elections]
       /\ violation' = (violation \/ selected # subscription)
       /\ UNCHANGED <<subscription,event,receipts,worker,faults>>

SkipWebhook ==
    /\ event.author # None /\ ~event.advanced /\ subscription.url # None
    /\ ~Matches(subscription,event.type)
    /\ event' = [event EXCEPT !.advanced = TRUE]
    /\ UNCHANGED <<subscription,receipts,worker,wire,faults,violation>>

ReceiverReply ==
    /\ wire.phase = "inflight"
    /\ IF wire.url # faults.down
       THEN /\ receipts' = receipts \cup {<<wire.generation,wire.url,wire.epoch>>}
            /\ wire' = [wire EXCEPT !.phase = "ack"]
       ELSE /\ wire' = [wire EXCEPT !.phase = "failed"]
            /\ UNCHANGED receipts
    /\ UNCHANGED <<subscription,event,worker,faults,violation>>

ApplyAckWebhook ==
    LET valid == wire.generation = subscription.generation /\ wire.epoch = faults.elections
    IN /\ wire.phase \in {"ack","failed"}
       /\ event' = IF wire.phase = "ack" /\ (valid \/ Mutant = "ack_stale_generation")
                   THEN [event EXCEPT !.advanced = TRUE] ELSE event
       /\ violation' = (violation \/ (wire.phase = "ack" /\ ~valid
                                      /\ Mutant = "ack_stale_generation"))
       /\ wire' = EmptyPacket
       /\ UNCHANGED <<subscription,receipts,worker,faults>>

LoseAck ==
    /\ wire.phase = "ack" /\ faults.loss < MaxLoss
    /\ faults' = [faults EXCEPT !.loss = @ + 1]
    /\ wire' = EmptyPacket
    /\ event' = IF Mutant = "prefix_receipt_oracle"
                THEN [event EXCEPT !.advanced = TRUE] ELSE event
    /\ violation' = (violation \/ Mutant = "prefix_receipt_oracle")
    /\ UNCHANGED <<subscription,receipts,worker>>

ReceiverUnavailable(url) ==
    /\ faults.down = None /\ faults.outages < MaxOutage
    /\ faults' = [faults EXCEPT !.down = url, !.outages = @ + 1]
    /\ UNCHANGED <<subscription,event,receipts,worker,wire,violation>>

ReceiverRecover ==
    /\ faults.down # None
    /\ faults' = [faults EXCEPT !.down = None]
    /\ UNCHANGED <<subscription,event,receipts,worker,wire,violation>>

ElectLeader(n) ==
    /\ n # worker.node /\ faults.elections < MaxElections
    /\ worker' = [node |-> n,snapshot |-> subscription]
    /\ faults' = [faults EXCEPT !.elections = @ + 1]
    /\ UNCHANGED <<subscription,event,receipts,wire,violation>>

Next ==
    \/ \E c \in Clients : PublishEvent(c) \/ DeleteWebhook(c) \/ ListWebhooks(c) \/ RecreateWebhook(c)
                          \/ \E types \in Filters : UpdateWebhook(c,types)
    \/ \E n \in Nodes : ElectLeader(n)
    \/ \E url \in Urls \ {None} : ReceiverUnavailable(url)
    \/ RefreshWorker \/ DispatchWebhook \/ SkipWebhook \/ ReceiverReply \/ ApplyAckWebhook
    \/ LoseAck \/ ReceiverRecover
    \/ UNCHANGED vars

Spec == Init /\ [][Next]_vars
COR110_DeliveryFollowsSubscription == ~violation

EditedBacklogDelivered == faults.outages > 0 /\ subscription.generation = 1
                          /\ \E e \in 0..MaxElections : <<1,"R2",e>> \in receipts
DeletedInFlightArrived == subscription.url = None /\ wire.phase = "ack"
                          /\ wire.generation < subscription.generation /\ ~event.advanced
LostAckRecovered == faults.loss > 0 /\ faults.elections > 0 /\ subscription.generation = 0
                    /\ <<0,"R1",0>> \in receipts /\ <<0,"R1",1>> \in receipts /\ event.advanced
EditFiltersEvent == subscription.generation = 1 /\ event.author # None
                    /\ ~Matches(subscription,event.type) /\ event.advanced /\ receipts = {}
NotEditedBacklogDelivered == ~EditedBacklogDelivered
NotDeletedInFlightArrived == ~DeletedInFlightArrived
NotLostAckRecovered == ~LostAckRecovered
NotEditFiltersEvent == ~EditFiltersEvent
====
