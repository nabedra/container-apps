# Fresh install baseline

Supports “NCA updates itself” and setup in [Use cases](../../product/USE_CASES.md).
The owner requested a fresh baseline with no prior users on 2026-12-24.
VING-003 asks for an automatic move from Caddy on 1.2.5. That move, historical upgrade legs,
tests of retired commands and old-release controls stay in the historical record only.
“Apps and deploys never stop” still applies to future updates from this baseline.
Use the current signed update path, including strict version checks during a rolling update.
The old release evidence is not evidence for the new build.

The [baseline check](daemon/evidence/install/VFRESH-001.md) covers the locked build,
the SDK and the selected daemon cases. A separate [signed rollout](daemon/evidence/install/forward-update.md)
exercised the forward leg of VUPD-001 with requests and deploys in progress.

## What survives a fresh install

The old `v2` module already declared `API_VERSION = 3`. Its validation, units and wire types now
live with the current declarations in `daemon/src/contract`. The only admin router is
`daemon/src/api/admin`. The API header, peer URLs, credential prefixes and signature fields
identify the one format each client and server must agree on. A wrong version still fails.

The first install writes state format 6. Startup, snapshot installation and restore refuse
unsupported state. The signed release manifest lists no predecessors. The next release must
explicitly allow this baseline as a source. The cluster still checks daily, moves controllers
one at a time, hands off traffic and can put the last working binary back after a failed swap.

Setup creates the cluster keys and starts the built-in ingress directly. There is no old proxy
to discover, monitor or migrate. A job uses the execution settings stored when it started, so
an active handler no longer needs to load the image platforms of every scheduled job. Removing
an app can find incoming grants by their indexed target. These changes avoid work by design.
This check measures no speedup.

## Attempts

Before round 1, two attempts remain for VFRESH-001 and the affected existing records
VSET-001, VUPD-001 through VUPD-005, VING-001 and VING-002, VCERT-001 through VCERT-005,
VMS-001 and VMS-002, VLINK-001 through VLINK-007, VNET-001 through VNET-003, VROLL-001 and
VROLL-002, VAWS-001 through VAWS-005, VDEL-001, VQUO-001, VVOL-001, VRUN-001 through VRUN-004,
VLIFE-001 and VLIFE-002, VUSE-001 and VUSE-002, VZERO-001 and VZERO-002, COR-007 and PYV-005.
Changes to the daemon, CLI, SDK and release manifest form one round. The focused check uses the
existing suites. No prior verdict is promoted by this check.

Before round 2, one attempt remains for VFRESH-001 and each record listed above. The
restore records REC-027 and REC-028 also have one attempt left, counting the format
change in round 1. This round covers removal of the last obsolete restore query and
any failures from the first integration run. Only failed sections may be repeated.
