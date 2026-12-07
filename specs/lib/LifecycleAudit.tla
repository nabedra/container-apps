--------------------------- MODULE LifecycleAudit ----------------------------

Event(name, subject, version, edge) ==
    [name |-> name, subject |-> subject, version |-> version, edge |-> edge]

EmptyAudit == [emitted |-> {}, retained |-> {}, repeated |-> {}]

AppendEvents(audit, events) ==
    [emitted |-> audit.emitted \cup events, retained |-> audit.retained \cup events,
     repeated |-> audit.repeated \cup (audit.emitted \cap events)]

=============================================================================
