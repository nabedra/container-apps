--------------------------- MODULE WorkloadNetwork ----------------------------
EXTENDS Naturals, FiniteSets
CONSTANTS Mode, Mutant, Machines, Clients, LeaderBudget, PartitionBudget,
          DelayBudget, ReorderBudget, LostReplyBudget
Block == 1
Owners == {"none","b","c"}
Phases == {"free","active","leaving","gone"}
VARIABLES db, policy, channel, env, used, bad
vars == <<db,policy,channel,env,used,bad>>
Keys == {"leader","partition","delay","reorder","lost"}
Spend(k) == used' = [used EXCEPT ![k] = @+1]
CanReach(m) == m \notin env.cut
WillAccept(m,p) == p=0 /\ policy.cursor[m]=0
AnyClient == CHOOSE c \in Clients : TRUE

Init ==
  /\ \E m \in Machines, c \in Clients :
       db = [host |-> m, client |-> c, owner |-> "b", revision |-> 0,
              block |-> [n \in Machines |-> IF n=m THEN "active" ELSE "free"],
              identity |-> [n \in Machines |-> {}], acknowledged |-> {},
              addresses |-> [n \in Machines |-> {}]]
  /\ policy = [cursor |-> [m \in Machines |-> 0], high |-> [m \in Machines |-> 0]]
  /\ channel = [held |-> {}, reply |-> {}]
  /\ env = [cut |-> {}, term |-> 0]
  /\ used = [k \in Keys |-> 0]
  /\ bad = FALSE
TypeOK ==
  /\ db \in [host : Machines, client : Clients, owner : Owners, revision : 0..2,
              block : [Machines -> Phases], identity : [Machines -> SUBSET Clients],
              acknowledged : SUBSET Machines, addresses : [Machines -> SUBSET (1..2)]]
  /\ policy \in [cursor : [Machines -> 0..2], high : [Machines -> 0..2]]
  /\ channel \in [held : SUBSET (Machines \X (0..2)), reply : SUBSET (Machines \X Clients)]
  /\ env \in [cut : SUBSET Machines, term : 0..LeaderBudget]
  /\ used \in [Keys -> Nat]
  /\ bad \in BOOLEAN

ReleaseAddress(c) ==
  /\ Mode="policy" /\ c=db.client /\ db.owner="b"
  /\ db' = [db EXCEPT !.owner = "none", !.revision = 1]
  /\ UNCHANGED <<policy,channel,env,used,bad>>
AllocateReuse(c) ==
  /\ Mode="policy" /\ c # db.client /\ db.owner="none"
  /\ db.acknowledged=Machines \/ Mutant="reuse_after_row_delete"
  /\ db' = [db EXCEPT !.owner = "c", !.revision = 2]
  /\ UNCHANGED <<policy,channel,env,used,bad>>
ApplyPolicy(m,p) ==
  /\ p >= policy.high[m]
  /\ policy' = [policy EXCEPT !.cursor[m] = p, !.high[m] = p]
AcknowledgePolicy(m) ==
  /\ Mode="policy" /\ CanReach(m) /\ policy.cursor[m]>=1 /\ m \notin db.acknowledged
  /\ db' = [db EXCEPT !.acknowledged = @ \cup {m}]
  /\ UNCHANGED <<policy,channel,env,used,bad>>
BuildView(m) ==
  /\ Mode="policy" /\ CanReach(m) /\ policy.cursor[m]<db.revision
  /\ ApplyPolicy(m,db.revision)
  /\ UNCHANGED <<db,channel,env,used,bad>>
DelayDelta(m) ==
  /\ Mode="policy" /\ CanReach(m) /\ used["delay"] < DelayBudget
  /\ channel' = [channel EXCEPT !.held = @ \cup {<<m,db.revision>>}]
  /\ Spend("delay")
  /\ UNCHANGED <<db,policy,env,bad>>
DeliverOldDelta(m,p) ==
  /\ <<m,p>> \in channel.held /\ p < policy.cursor[m] /\ used["reorder"] < ReorderBudget
  /\ channel' = [channel EXCEPT !.held = @ \ {<<m,p>>}]
  /\ Spend("reorder")
  /\ UNCHANGED <<db,policy,env,bad>>
FirstPacket(m) ==
  /\ Mode="policy" /\ db.owner="c" /\ ~bad
  /\ bad' = WillAccept(m,0)
  /\ UNCHANGED <<db,policy,channel,env,used>>
Partition(m) ==
  /\ Mode="policy" /\ CanReach(m) /\ used["partition"] < PartitionBudget
  /\ env' = [env EXCEPT !.cut = @ \cup {m}]
  /\ Spend("partition")
  /\ UNCHANGED <<db,policy,channel,bad>>
Heal(m) ==
  /\ ~CanReach(m)
  /\ env' = [env EXCEPT !.cut = @ \ {m}]
  /\ UNCHANGED <<db,policy,channel,used,bad>>
ElectLeader ==
  /\ env.term < LeaderBudget
  /\ env' = [env EXCEPT !.term = @+1]
  /\ Spend("leader")
  /\ UNCHANGED <<db,policy,channel,bad>>

ClaimBlock(c,m) ==
  /\ Mode="block" /\ db.block[m]="free"
  /\ \A n \in Machines : c \notin db.identity[n]
  /\ \A n \in Machines : db.block[n] \notin {"active","leaving"} \/
       (db.block[n]="leaving" /\ Mutant="release_block_on_leaving")
  /\ db' = [db EXCEPT !.block[m] = "active", !.identity[m] = {c}]
  /\ channel' = [channel EXCEPT !.reply = @ \cup {<<m,c>>}]
  /\ UNCHANGED <<policy,env,used,bad>>
LostReply(m,c) ==
  /\ <<m,c>> \in channel.reply /\ used["lost"] < LostReplyBudget
  /\ channel' = [channel EXCEPT !.reply = @ \ {<<m,c>>}]
  /\ Spend("lost")
  /\ UNCHANGED <<db,policy,env,bad>>
JoinRetry(m,c) ==
  /\ Mode="block" /\ c \in db.identity[m] /\ <<m,c>> \notin channel.reply /\ db.block[m]="active"
  /\ channel' = [channel EXCEPT !.reply = @ \cup {<<m,c>>}]
  /\ UNCHANGED <<db,policy,env,used,bad>>
LeaveMachine(m) ==
  /\ Mode="block" /\ db.block[m]="active"
  /\ db' = [db EXCEPT !.block[m] = "leaving"]
  /\ UNCHANGED <<policy,channel,env,used,bad>>
ObserveGone(m) ==
  /\ Mode="block" /\ db.block[m]="leaving"
  /\ db' = [db EXCEPT !.block[m] = "gone", !.addresses[m] = {}, !.identity[m] = {}]
  /\ UNCHANGED <<policy,channel,env,used,bad>>
AllocateAddress(m,i) ==
  /\ Mode="block" /\ db.block[m]="active" /\ i \notin db.addresses[m]
  /\ i=1 \/ 1 \in db.addresses[m]
  /\ db' = [db EXCEPT !.addresses[m] = @ \cup {i}]
  /\ UNCHANGED <<policy,channel,env,used,bad>>
ReleasePodIP(m,i) ==
  /\ Mode="block" /\ i \in db.addresses[m]
  /\ db' = [db EXCEPT !.addresses[m] = @ \ {i}]
  /\ UNCHANGED <<policy,channel,env,used,bad>>
Next ==
  \/ \E c \in Clients : ReleaseAddress(c) \/ AllocateReuse(c)
  \/ \E m \in Machines :
       \/ AcknowledgePolicy(m) \/ BuildView(m) \/ DelayDelta(m) \/ FirstPacket(m) \/ Partition(m) \/ Heal(m)
       \/ \E p \in 0..2 : DeliverOldDelta(m,p)
       \/ \E c \in Clients : ClaimBlock(c,m) \/ LostReply(m,c) \/ JoinRetry(m,c)
       \/ LeaveMachine(m) \/ ObserveGone(m)
       \/ \E i \in 1..2 : AllocateAddress(m,i) \/ ReleasePodIP(m,i)
  \/ ElectLeader
Spec == Init /\ [][Next]_vars
SEC017_NoStaleAllowAfterReuse == ~bad
RES017_UniqueAddressOwnership ==
  Cardinality({m \in Machines : db.block[m] \in {"active","leaving"}})<=1
=============================================================================
