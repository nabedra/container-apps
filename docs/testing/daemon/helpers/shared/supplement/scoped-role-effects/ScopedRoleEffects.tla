-------------------------- MODULE ScopedRoleEffects ---------------------------
EXTENDS Integers

CONSTANTS Voters, Member, Clients, Admin, ConcurrentWriteBudget, Mutant

VARIABLES grants, app, pending, observations, writes

vars == <<grants,app,pending,observations,writes>>
Ingress == Voters \cup {Member}
AppWrite == {"apps.write"}
InheritedWrites == {"pods.write","jobs.write"}
Cascade == {"pods.write","jobs.write","crons.write","routes.write","volumes.write"}
Rights == AppWrite \cup Cascade \cup {"apps.read","pods.read"}
ReadOps == {"app_read","pod_logs","pod_exec","unknown_route","role_admin"}
WriteOps == {"create","update","embedded_cron","delete"}
Operations == ReadOps \cup WriteOps
Versions == 0..(2 + ConcurrentWriteBudget)
NoPending == [op |-> "none", ingress |-> 0, env |-> FALSE, version |-> 0, writesAtAuth |-> 0]
EmptyObservations == [op |-> "none", actual |-> "none", expected |-> "none", effects |-> {}]

Init ==
    /\ grants \subseteq Rights
    /\ \E version \in {0,1} : app = [version |-> version, env |-> FALSE, serial |-> version, children |-> {}]
    /\ pending = NoPending /\ observations = EmptyObservations /\ writes = 0

\* The independent effect oracle uses the state the command will touch and the
\* immutable parsed request. Deletion covers the entire static cascade.
Required(op, env, current) ==
    CASE op = "app_read" -> {"apps.read"}
      [] op = "pod_logs" -> {"pods.read"}
      [] op = "pod_exec" -> {"pods.write"}
      [] op = "embedded_cron" -> AppWrite \cup {"crons.write","jobs.write"}
                                \cup (IF current.version > 0 /\ current.env # env THEN InheritedWrites ELSE {})
      [] op = "delete" -> AppWrite \cup Cascade
      [] op = "update" -> AppWrite \cup (IF current.version > 0 /\ current.env # env THEN InheritedWrites ELSE {})
      [] op = "create" -> AppWrite
      [] OTHER -> {"admin_only"}

CheckOperation(op, env, current, via) ==
    LET required ==
        CASE op = "pod_exec" /\ Mutant = "pods_read_exec" -> {"pods.read"}
          [] op = "unknown_route" /\ Mutant = "allow_unmapped" -> {}
          [] op = "update" /\ Mutant = "omit_inherited_grants" -> AppWrite
          [] op = "embedded_cron" /\ Mutant = "omit_embedded_job_grant" -> Required(op, env, current) \ {"jobs.write"}
          [] op = "delete" /\ Mutant = "check_only_existing_children" -> AppWrite \cup current.children
          [] OTHER -> Required(op, env, current)
    IN \/ required \subseteq grants
       \/ op = "pod_logs" /\ Mutant = "write_implies_read" /\ "pods.write" \in grants
       \/ via = Member /\ Mutant = "trust_forwarded_claim"

CheckScopeAndAppVersion(client, via, op, env) ==
    /\ client \in Clients \ {Admin} /\ pending = NoPending /\ observations = EmptyObservations
    /\ LET allowed == CheckOperation(op, env, app, via)
           required == Required(op, env, app) \subseteq grants
           queued == allowed /\ op \in WriteOps
           show == IF allowed THEN "allow" ELSE "denied"
       IN /\ pending' = IF queued
                        THEN [op |-> op, ingress |-> via, env |-> env,
                              version |-> IF op = "create" THEN 0 ELSE app.version, writesAtAuth |-> writes] ELSE NoPending
          /\ observations' = IF queued /\ required THEN EmptyObservations
                             ELSE [op |-> op, actual |-> show,
                                   expected |-> IF required THEN "allow" ELSE "denied", effects |-> {}]
    /\ UNCHANGED <<grants,app,writes>>

AdminConcurrentEdit(client, newChild) ==
    /\ client = Admin /\ writes < ConcurrentWriteBudget /\ observations = EmptyObservations
    /\ app' = [version |-> app.serial + 1, env |-> ~app.env, serial |-> app.serial + 1,
               children |-> app.children \cup {newChild}]
    /\ writes' = writes + 1
    /\ UNCHANGED <<grants,pending,observations>>

ApplyScopedWrite ==
    /\ pending # NoPending
    /\ LET op == pending.op
           fresh == op = "delete" \/ app.version = pending.version
           commit == fresh \/ Mutant = "apply_without_expected_version"
           actualEffects == IF op = "delete" THEN AppWrite \cup app.children
                            ELSE IF op = "create" /\ app.version > 0 THEN Required("update", pending.env, app)
                            ELSE Required(op, pending.env, app)
           applied == IF commit THEN "applied" ELSE "conflict"
       IN /\ app' = IF commit THEN [app EXCEPT !.version = IF op = "delete" THEN 0 ELSE app.serial + 1,
                                                !.serial = @ + 1, !.env = pending.env] ELSE app
          /\ observations' = [op |-> op, actual |-> applied,
                               expected |-> IF fresh THEN "applied" ELSE "conflict",
                               effects |-> IF commit THEN actualEffects ELSE {}]
    /\ UNCHANGED <<grants,pending,writes>>

ValidateRoleAdmin(client, operation) ==
    /\ client = Admin /\ pending = NoPending /\ observations = EmptyObservations
    /\ observations' = [op |-> operation, actual |-> IF Mutant = "allow_invalid_role_edit" THEN "applied" ELSE "invalid",
                         expected |-> "invalid", effects |-> {}]
    /\ UNCHANGED <<grants,app,pending,writes>>

Next ==
    /\ observations = EmptyObservations
    /\ \/ \E c \in Clients, via \in Ingress, op \in Operations, env \in BOOLEAN : CheckScopeAndAppVersion(c, via, op, env)
       \/ \E c \in Clients, child \in Cascade : AdminConcurrentEdit(c, child)
       \/ ApplyScopedWrite
       \/ \E c \in Clients, op \in {"unknown_permission","edit_builtin","delete_builtin"} : ValidateRoleAdmin(c, op)

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ grants \subseteq Rights
    /\ app \in [version:Versions, env:BOOLEAN, serial:Versions, children:SUBSET Cascade]
    /\ pending \in [op:WriteOps \cup {"none"}, ingress:Ingress \cup {0}, env:BOOLEAN, version:Versions,
                   writesAtAuth:0..ConcurrentWriteBudget]
    /\ observations \in [op:STRING, actual:STRING, expected:STRING, effects:SUBSET Rights]
    /\ writes \in 0..ConcurrentWriteBudget

SEC034_OnlyAuthorizedRouteAndEffects ==
    /\ observations.actual = observations.expected
    /\ observations.effects \subseteq grants

ExecDeniedForReader == grants = {"pods.read"} /\ observations.op = "pod_exec" /\ observations.actual = "denied"
AuthorizedDeleteAfterConcurrentChild ==
    /\ pending.op = "delete" /\ pending.ingress = Member /\ writes > pending.writesAtAuth
    /\ observations.actual = "applied" /\ observations.effects \cap Cascade # {}
AppOverwriteConflicts ==
    /\ pending.op = "update" /\ pending.version = 1 /\ writes > pending.writesAtAuth /\ grants = AppWrite
    /\ observations.actual = "conflict" /\ app.env # pending.env
AppCreateConflicts == pending.op = "create" /\ writes > pending.writesAtAuth /\ observations.actual = "conflict"

NotExecDeniedForReader == ~ExecDeniedForReader
NotAuthorizedDeleteAfterConcurrentChild == ~AuthorizedDeleteAfterConcurrentChild
NotAppOverwriteConflicts == ~AppOverwriteConflicts
NotAppCreateConflicts == ~AppCreateConflicts

=============================================================================
