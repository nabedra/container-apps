------------------------- MODULE WebhookEdit -------------------------
EXTENDS Naturals
CONSTANTS Nodes, Clients, MaxLoss, MaxOutage, MaxElections, Mutant
VARIABLES subscription, event, receipt, worker, wire, faults, violation
vars == <<subscription,event,receipt,worker,wire,faults,violation>>
None == "none"
Urls == {"R1","R2",None}
Types == {"pod.ready","job.completed"}
Filters == SUBSET Types
Options == [generation:0..2,url:Urls,types:Filters]
Packet == [generation:0..2,url:Urls,phase:{"none","inflight","ack","failed"}]
EmptyPacket == [generation |-> 0,url |-> None,phase |-> "none"]
Actors == Clients \cup {None}
Matches(config,t) == config.types = {} \/ t \in config.types

TypeOK ==
    /\ subscription \in Options
    /\ event \in [type:Types, author:Actors, advanced:BOOLEAN]
    /\ receipt \in Urls
    /\ worker \in [node:Nodes,snapshot:Options]
    /\ wire \in Packet
    /\ faults \in [loss:0..MaxLoss,outages:0..MaxOutage,elections:0..MaxElections,down:Urls]
    /\ violation \in BOOLEAN

Init ==
    /\ subscription = [generation |-> 0,url |-> "R1",types |-> {"pod.ready"}]
    /\ event \in [type:Types,author:{None},advanced:{FALSE}]
    /\ receipt = None
    /\ worker \in [node:Nodes,snapshot:{subscription}]
    /\ wire = EmptyPacket
    /\ faults = [loss |-> 0,outages |-> 0,elections |-> 0,down |-> None]
    /\ violation = FALSE

PublishEvent(c) ==
    /\ event.author = None
    /\ event' = [event EXCEPT !.author = c]
    /\ UNCHANGED <<subscription,receipt,worker,wire,faults,violation>>

UpdateWebhook(c,types) ==
    /\ c # event.author /\ subscription.generation = 0
    /\ subscription' = [generation |-> 1,url |-> "R2",types |-> types]
    /\ UNCHANGED <<event,receipt,worker,wire,faults,violation>>

DeleteWebhook(c) ==
    /\ c # event.author /\ subscription.url # None
    /\ subscription' = [generation |-> 2,url |-> None,types |-> {}]
    /\ UNCHANGED <<event,receipt,worker,wire,faults,violation>>

ListWebhooks(c) ==
    /\ c # event.author /\ subscription.url = None
    /\ violation' = (violation \/ (Mutant = "list_stale_config" /\ worker.snapshot.url # None))
    /\ UNCHANGED <<subscription,event,receipt,worker,wire,faults>>

RefreshWorker ==
    /\ worker' = [worker EXCEPT !.snapshot = subscription]
    /\ UNCHANGED <<subscription,event,receipt,wire,faults,violation>>

DispatchWebhook ==
    LET selected == IF Mutant = "send_worker_snapshot" THEN worker.snapshot ELSE subscription
    IN /\ event.author # None /\ ~event.advanced /\ wire.phase = "none"
       /\ receipt = None \/ Mutant = "forget_receiver_receipt"
       /\ selected.url # None /\ Matches(selected,event.type)
       /\ wire' = [generation |-> selected.generation,url |-> selected.url,phase |-> "inflight"]
       /\ violation' = (violation \/ receipt # None \/ selected # subscription)
       /\ UNCHANGED <<subscription,event,receipt,worker,faults>>

ReceiverReply ==
    /\ wire.phase = "inflight"
    /\ IF wire.url # faults.down /\ (wire.generation = subscription.generation
                                     \/ Mutant = "accept_stale_generation")
       THEN /\ receipt' = wire.url
            /\ wire' = [wire EXCEPT !.phase = "ack"]
            /\ violation' = (violation \/ receipt # None \/ wire.generation # subscription.generation)
       ELSE /\ wire' = [wire EXCEPT !.phase = "failed"]
            /\ UNCHANGED <<receipt,violation>>
    /\ UNCHANGED <<subscription,event,worker,faults>>

ApplyAckWebhook ==
    /\ wire.phase \in {"ack","failed"}
    /\ event' = IF wire.phase = "ack" \/ (Mutant = "ack_stale_generation" /\ wire.generation # subscription.generation)
                THEN [event EXCEPT !.advanced = TRUE] ELSE event
    /\ wire' = EmptyPacket
    /\ UNCHANGED <<subscription,receipt,worker,faults,violation>>

ReconcileReceipt ==
    /\ receipt # None /\ ~event.advanced
    /\ event' = [event EXCEPT !.advanced = TRUE]
    /\ UNCHANGED <<subscription,receipt,worker,wire,faults,violation>>

LoseAck ==
    /\ wire.phase = "ack" /\ faults.loss < MaxLoss
    /\ faults' = [faults EXCEPT !.loss = @ + 1]
    /\ wire' = EmptyPacket
    /\ UNCHANGED <<subscription,event,receipt,worker,violation>>

ReceiverUnavailable(url) ==
    /\ faults.down = None /\ faults.outages < MaxOutage
    /\ faults' = [faults EXCEPT !.down = url, !.outages = @ + 1]
    /\ UNCHANGED <<subscription,event,receipt,worker,wire,violation>>

ReceiverRecover ==
    /\ faults.down # None
    /\ faults' = [faults EXCEPT !.down = None]
    /\ UNCHANGED <<subscription,event,receipt,worker,wire,violation>>

ElectLeader(n) ==
    /\ n # worker.node /\ faults.elections < MaxElections
    /\ worker' = [node |-> n,snapshot |-> subscription]
    /\ faults' = [faults EXCEPT !.elections = @ + 1]
    /\ UNCHANGED <<subscription,event,receipt,wire,violation>>

Next ==
    \/ \E c \in Clients : PublishEvent(c) \/ DeleteWebhook(c) \/ ListWebhooks(c)
                          \/ \E types \in Filters : UpdateWebhook(c,types)
    \/ \E n \in Nodes : ElectLeader(n)
    \/ \E url \in Urls \ {None} : ReceiverUnavailable(url)
    \/ RefreshWorker \/ DispatchWebhook \/ ReceiverReply \/ ApplyAckWebhook
    \/ LoseAck \/ ReconcileReceipt \/ ReceiverRecover
    \/ UNCHANGED vars

Spec == Init /\ [][Next]_vars
COR110_DeliveryFollowsSubscription == ~violation /\ (event.advanced => receipt # None)

EditedBacklogDelivered == faults.outages > 0 /\ subscription.generation = 1 /\ receipt = "R2"
DeletedInFlightRejected == subscription.url = None /\ wire.phase = "failed" /\ wire.url # faults.down
LostAckRecovered == faults.loss > 0 /\ faults.elections > 0 /\ event.advanced
EditFiltersEvent == subscription.generation = 1 /\ event.author # None /\ ~Matches(subscription,event.type)
NotEditedBacklogDelivered == ~EditedBacklogDelivered
NotDeletedInFlightRejected == ~DeletedInFlightRejected
NotLostAckRecovered == ~LostAckRecovered
NotEditFiltersEvent == ~EditFiltersEvent
=======================================================================

