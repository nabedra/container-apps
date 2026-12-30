# VBOX-011

Run once from the root of a fresh Linux clone on a dedicated KVM host.
Use the [VBOX-019 prerequisites](../VBOX-019/README.md), the restored
runtime and tools from `b27530db2`, and the default Ubuntu desktop
image loaded locally in Docker. The build directory must be outside
the clone.

```bash
h=docs/testing/1.3.0/daemon/helpers
bash "$h/VBOX-019/build.sh" ../build-011
bash "$h/VBOX-011/run.sh" ../build-011 "$proof" "$stage" ghcr.io/nabedra/nca-sandbox:wp7-local
```

The VBOX-019 driver uses the app runtime double, Linux network policy,
real ingress and KVM. VBOX-024 signs a private release and substitutes
the corresponding public key in temporary copies of the driver and CLI.
VBOX-003 isolates and cleans up the cluster, registry and sparse 40 GiB
XFS volume. Allow 600 seconds for machine readiness including conversion
of the desktop image. Each sandbox requests one CPU, 2 GiB RAM and an
8 GiB disk.

The fixture uploads a full wildcard chain, deploys the domain and saves
a temporary CLI context. The default local socket is unreachable in
both MCP clients. Only MCP tool calls touch the sandboxes. Setup makes a
local Git repository, clones it and installs its npm dependency offline.
The client runs the same two app tests before and after the edit. The
HTTPS visitor uses separate connections for the link, the redirect with
its cookie and a fresh unauthenticated request. The screenshot check
verifies the PNG structure, checksums and compressed image data.

The second sandbox is the live fork. Its marker changes after inheritance
so the bound session must read the original. The unrestricted session
checks the fork's marker after the denials, removes the fork and checks
that it is gone. Keep only stdout as evidence. Private URLs, credentials
and screenshot bytes stay out of it.
