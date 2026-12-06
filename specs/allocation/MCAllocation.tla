---------------------------- MODULE MCAllocation ----------------------------
(* Workloads for TLC. Machines are model values (cfg) for the symmetry set. *)
EXTENDS Allocation, TLC


MCCap1 == [m \in Machines |-> 1]
MCCap2 == [m \in Machines |-> 2]
MCSymmetry == Permutations(Machines)

\* Workload "stateless": app `a` with two pods, `web` depends_on `db`.
SLInst == {"web", "db"}
SLPod == [i \in SLInst |-> i]
SLApp == [i \in SLInst |-> "a"]
SLIso == [i \in SLInst |-> "shared"]
SLStateful == [i \in SLInst |-> FALSE]
SLDeps == [i \in SLInst |-> IF i = "web" THEN {"db"} ELSE {}]

\* Workload "isolation": app `a` under `app` isolation, app `b` under `pod`.
ISInst == {"x", "y"}
ISPod == [i \in ISInst |-> IF i = "x" THEN "px" ELSE "py"]
ISApp == [i \in ISInst |-> IF i = "x" THEN "a" ELSE "b"]
ISIso == [i \in ISInst |-> IF i = "x" THEN "app" ELSE "pod"]
ISStateful == [i \in ISInst |-> FALSE]
ISDeps == [i \in ISInst |-> {}]

\* Workload "stateful": pod `s` with two ordinals and a persistent volume.
SFInst == {"s0", "s1"}
SFPod == [i \in SFInst |-> "s"]
SFApp == [i \in SFInst |-> "a"]
SFIso == [i \in SFInst |-> "shared"]
SFStateful == [i \in SFInst |-> TRUE]
SFDeps == [i \in SFInst |-> {}]
SFScalable == {"s1"}

\* Workload "surge": stateless pod `w` with two ordinals, rolling update.
SUInst == {"w0", "w1"}
SUPod == [i \in SUInst |-> "w"]
SUApp == [i \in SUInst |-> "a"]
SUIso == [i \in SUInst |-> "shared"]
SUStateful == [i \in SUInst |-> FALSE]
SUDeps == [i \in SUInst |-> {}]
SUScalable == {"w1"}

NoInst == {}
=============================================================================
