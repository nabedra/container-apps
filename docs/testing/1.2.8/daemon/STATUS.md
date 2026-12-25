# Daemon 1.2.8

| ID | Name | Kind | Status | Note |
| --- | --- | --- | --- | --- |
| VNAT-001 | Controller runs and private worker launches | liveness | PASS | [Evidence](evidence/nat/VNAT-001.md). Two controller runs without overlap. Duplicate owner rejected, pause respected, preferred private worker launch verified against simulated EC2. |
| VNAT-002 | NAT pool lifecycle and forwarding | invariant | PASS | [Evidence](evidence/nat/VNAT-002.md). Simulated EC2 scale, drain, recovery and teardown. Real Linux forwarding and both negative controls passed. |
