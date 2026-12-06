------------------------------- MODULE Events -------------------------------
EXTENDS Naturals, FiniteSets

CONSTANTS Nodes, Clients, Subject, MaxPartitions, MaxLeaderChanges, Mutant
VARIABLES leader, state, reached, suspected, drained, idle, cell, localState,
          partition, partitions, changes, transitions, log, localLog

vars == <<leader,state,reached,suspected,drained,idle,cell,localState,
          partition,partitions,changes,transitions,log,localLog>>
NoNode == "none"
MachineEvents == {"machine.joined","machine.ready","machine.suspected","machine.lost",
                  "machine.cordoned","machine.drained","machine.idle","machine.left"}
CellEvents == {"cell.created","cell.drained","cell.deleted","cell.degraded","cell.recovered"}
DaemonEvents == {"daemon.started","daemon.ready","daemon.stopping","daemon.failed"}
Events == [name: MachineEvents \cup CellEvents \cup DaemonEvents, subject: Nodes \cup {"cell"}]
E(name,subject) == [name |-> name, subject |-> subject]

TypeOK ==
    /\ leader \in Nodes /\ state \in [Nodes -> {"absent","joining","active","cordoned","leaving","left"}]
    /\ reached \subseteq Nodes /\ suspected \subseteq Nodes /\ drained \subseteq Nodes /\ idle \subseteq Nodes
    /\ cell \in {"absent","active","degraded","drained","deleted"}
    /\ localState \in [Nodes -> {"off","starting","ready","stopping","failed"}]
    /\ partition \in Nodes \cup {NoNode} /\ partitions \in 0..MaxPartitions /\ changes \in 0..MaxLeaderChanges
    /\ transitions \in [Events -> 0..2] /\ log \in [Events -> 0..2]
    /\ localLog \in [Nodes -> [Events -> 0..2]]

Init ==
    /\ leader \in Nodes
    /\ state = [m \in Nodes |-> "absent"]
    /\ reached = {} /\ suspected = {} /\ drained = {} /\ idle = {}
    /\ cell = "absent" /\ localState = [m \in Nodes |-> "off"]
    /\ partition = NoNode /\ partitions = 0 /\ changes = 0
    /\ transitions = [e \in Events |-> 0] /\ log = transitions
    /\ localLog = [m \in Nodes |-> log]

Emit(cluster, local) ==
    /\ transitions' = [e \in Events |-> transitions[e] + IF e \in cluster \cup local THEN 1 ELSE 0]
    /\ log' = [e \in Events |-> log[e] + IF e \in cluster THEN 1 ELSE 0]
    /\ localLog' = [m \in Nodes |-> [e \in Events |-> localLog[m][e] +
                                      IF e \in local /\ e.subject = m THEN 1 ELSE 0]]

MachineCommand(m,c,before,after,event) ==
    /\ c \in Clients /\ state[m] = before
    /\ state' = [state EXCEPT ![m] = after]
    /\ reached' = IF after = "active" THEN reached \cup {m}
                  ELSE IF after = "left" THEN reached \ {m} ELSE reached
    /\ Emit({E(event,m)}, {})
    /\ UNCHANGED <<leader,suspected,drained,idle,cell,localState,partition,partitions,changes>>

MachineJoin(m,c) == MachineCommand(m,c,"absent","joining","machine.joined")
MachineReady(m,c) == MachineCommand(m,c,"joining","active","machine.ready")
MachineCordon(m,c) == MachineCommand(m,c,"active","cordoned","machine.cordoned")
MachineLeave(m,c) == MachineCommand(m,c,"cordoned","left","machine.left")

MachineIdle(m) ==
    /\ state[m] = "active" /\ m \notin idle
    /\ idle' = idle \cup {m}
    /\ Emit({E("machine.idle",m)}, {})
    /\ UNCHANGED <<leader,state,reached,suspected,drained,cell,localState,partition,partitions,changes>>

MachineDrained(m) ==
    /\ state[m] = "cordoned" /\ m \notin drained
    /\ drained' = drained \cup {m}
    /\ Emit({E("machine.drained",m)}, {})
    /\ UNCHANGED <<leader,state,reached,suspected,idle,cell,localState,partition,partitions,changes>>

CellCommand(c,before,after,event) ==
    /\ c \in Clients /\ cell = before
    /\ cell' = after
    /\ Emit({E(event,"cell")}, {})
    /\ UNCHANGED <<leader,state,reached,suspected,drained,idle,localState,partition,partitions,changes>>

DaemonCommand(m,before,after,event) ==
    /\ localState[m] = before
    /\ localState' = [localState EXCEPT ![m] = after]
    /\ Emit({}, {E(event,m)})
    /\ UNCHANGED <<leader,state,reached,suspected,drained,idle,cell,partition,partitions,changes>>

Partition(m) ==
    /\ partition = NoNode /\ partitions < MaxPartitions /\ m \in reached
    /\ partition' = m /\ partitions' = partitions+1
    /\ UNCHANGED <<leader,state,reached,suspected,drained,idle,cell,localState,changes,transitions,log,localLog>>

SuspicionHint(m) ==
    /\ partition = m /\ m \notin suspected
    /\ suspected' = suspected \cup {m}
    /\ transitions' = [transitions EXCEPT ![E("machine.suspected",m)] = @+1]
    /\ log' = [e \in Events |->
        log[e] + IF e = E("machine.suspected",m) \/ (Mutant = "lost_on_suspicion" /\ e = E("machine.lost",m)) THEN 1 ELSE 0]
    /\ UNCHANGED <<leader,state,reached,drained,idle,cell,localState,partition,partitions,changes,localLog>>

CommitUnreachable(m) ==
    /\ partition = m /\ m \in reached /\ m \in suspected
    /\ reached' = reached \ {m}
    /\ cell' = IF cell = "active" THEN "degraded" ELSE cell
    /\ Emit({E("machine.lost",m)} \cup (IF cell = "active" THEN {E("cell.degraded","cell")} ELSE {}), {})
    /\ UNCHANGED <<leader,state,suspected,drained,idle,localState,partition,partitions,changes>>

CommitReachable(m) ==
    /\ partition = m
    /\ partition' = NoNode
    /\ reached' = IF state[m] \in {"active","cordoned"} THEN reached \cup {m} ELSE reached
    /\ cell' = IF cell = "degraded" THEN "active" ELSE cell
    /\ Emit(IF cell = "degraded" THEN {E("cell.recovered","cell")} ELSE {}, {})
    /\ UNCHANGED <<leader,state,suspected,drained,idle,localState,partitions,changes>>

LeaderChange ==
    /\ changes < MaxLeaderChanges /\ leader' \in Nodes \ {leader}
    /\ changes' = changes+1
    /\ UNCHANGED <<state,reached,suspected,drained,idle,cell,localState,partition,partitions,transitions,log,localLog>>

Next ==
    \/ LET m == Subject IN
        \/ \E c \in Clients : MachineJoin(m,c) \/ MachineReady(m,c) \/ MachineCordon(m,c) \/ MachineLeave(m,c)
        \/ MachineIdle(m) \/ MachineDrained(m)
        \/ Partition(m) \/ SuspicionHint(m) \/ CommitUnreachable(m) \/ CommitReachable(m)
        \/ DaemonCommand(m,"off","starting","daemon.started")
        \/ DaemonCommand(m,"starting","ready","daemon.ready")
        \/ DaemonCommand(m,"ready","stopping","daemon.stopping")
        \/ DaemonCommand(m,"ready","failed","daemon.failed")
    \/ \E c \in Clients :
        \/ CellCommand(c,"absent","active","cell.created")
        \/ CellCommand(c,"active","drained","cell.drained")
        \/ CellCommand(c,"drained","deleted","cell.deleted")
    \/ LeaderChange
    \/ UNCHANGED vars

Spec == Init /\ [][Next]_vars

COR105_OneEventPerTransition ==
    \A e \in Events :
        IF e.name \in DaemonEvents
        THEN /\ log[e] = 0 /\ \A m \in Nodes : localLog[m][e] = IF m = e.subject THEN transitions[e] ELSE 0
        ELSE /\ log[e] = transitions[e] /\ \A m \in Nodes : localLog[m][e] = 0
=============================================================================
