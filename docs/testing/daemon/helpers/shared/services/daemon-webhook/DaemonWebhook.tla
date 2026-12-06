--------------------------- MODULE DaemonWebhook ---------------------------
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS Nodes, Clients, RetryLimit, MaxCrashes, MaxFailures, Mutant
VARIABLES owner, log, durableCursor, dead, cursor, tries, up, alive, crashes, failures, received
vars == <<owner, log, durableCursor, dead, cursor, tries, up, alive, crashes, failures, received>>
Events == 1..Cardinality(Clients)

TypeOK ==
    /\ owner \in Nodes
    /\ log \in Seq(Clients) /\ Len(log) <= Cardinality(Clients)
    /\ durableCursor \in 0..Len(log) /\ cursor \in 0..Len(log)
    /\ dead \subseteq Events /\ tries \in 0..RetryLimit
    /\ up \in BOOLEAN /\ alive \in BOOLEAN
    /\ crashes \in 0..MaxCrashes /\ failures \in 0..MaxFailures
    /\ received \subseteq Events

Init ==
    /\ owner \in Nodes /\ log = <<>> /\ durableCursor = 0 /\ dead = {}
    /\ cursor = 0 /\ tries = 0 /\ up = TRUE /\ alive = TRUE
    /\ crashes = 0 /\ failures = 0 /\ received = {}

AppendLocalEvent(c) ==
    /\ c \notin {log[i] : i \in 1..Len(log)}
    /\ log' = Append(log,c)
    /\ UNCHANGED <<owner,durableCursor,dead,cursor,tries,up,alive,crashes,failures,received>>

Deliver ==
    LET i == cursor+1 IN
    /\ alive /\ i <= Len(log)
    /\ IF up
       THEN /\ received' = received \cup {i}
            /\ cursor' = i /\ tries' = 0 /\ UNCHANGED dead
       ELSE IF tries+1 >= RetryLimit
            THEN /\ dead' = dead \cup {i}
                 /\ cursor' = i /\ tries' = 0 /\ UNCHANGED received
            ELSE /\ tries' = tries+1
                 /\ UNCHANGED <<cursor,received,dead>>
    /\ durableCursor' = IF Mutant = "daemon_cursor_in_memory" THEN durableCursor ELSE cursor'
    /\ UNCHANGED <<owner,log,up,alive,crashes,failures>>

ReceiverFailure ==
    /\ up /\ failures < MaxFailures
    /\ up' = FALSE /\ failures' = failures+1
    /\ UNCHANGED <<owner,log,durableCursor,dead,cursor,tries,alive,crashes,received>>

ReceiverUp ==
    /\ ~up /\ up' = TRUE
    /\ UNCHANGED <<owner,log,durableCursor,dead,cursor,tries,alive,crashes,failures,received>>

DaemonCrash ==
    /\ alive /\ crashes < MaxCrashes
    /\ alive' = FALSE /\ crashes' = crashes+1
    /\ cursor' = 0 /\ tries' = 0
    /\ UNCHANGED <<owner,log,durableCursor,dead,up,failures,received>>

DaemonRestart ==
    /\ ~alive /\ alive' = TRUE
    /\ cursor' = IF Mutant = "daemon_cursor_in_memory" THEN Len(log) ELSE durableCursor
    /\ UNCHANGED <<owner,log,durableCursor,dead,tries,up,crashes,failures,received>>

Next ==
    \/ \E c \in Clients : AppendLocalEvent(c)
    \/ Deliver \/ ReceiverFailure \/ ReceiverUp \/ DaemonCrash \/ DaemonRestart
    \/ UNCHANGED vars

Spec == Init /\ [][Next]_vars /\ WF_vars(DaemonRestart) /\ WF_vars(Deliver)

REC025_DaemonWebhookResumes ==
    \A i \in Events : (i <= Len(log) /\ up) ~> (i \in received \cup dead \/ ~up)
=============================================================================
