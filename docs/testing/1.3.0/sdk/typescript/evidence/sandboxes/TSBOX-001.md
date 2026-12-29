# TSBOX-001 · FAIL

The first pair of Python calls returned different results for
`import matplotlib.pyplot as plt; data = [12,30]`. The saved frames
point to the [first import](../../helpers/TSBOX-001/check.py#L245) and
the [field comparison](../../helpers/TSBOX-001/check.py#L174). One or
more of exit code, timeout, next offset, truncation, stdout, stderr,
combined output, value and error differed. The logger kept the line
number but dropped the field name. Command IDs and PNGs are compared
separately. This observation cannot distinguish a guest difference
from an SDK defect.

The failure stopped the Python group before state reuse, the sum,
the chart and the traceback. No check ran twice. If a repeat is
authorized, the next check would retain the differing field and
compare both clients' readings of the same guest command before
checking state reuse.

[Package and exports](assets/TSBOX-001/package.txt) ·
[Live run and hashes](assets/TSBOX-001/run.txt) ·
[Fixture and commands](../../helpers/TSBOX-001/README.md)

One run on 2026-12-29 used `17e90bdf96e889a3c3516d690c7838c74b288b37`
on WSL Ubuntu x86_64, Linux 6.18.58.1, systemd 259, Docker 29.1.3 and
one isolated controller with KVM and a sparse 144 GiB XFS volume.
The runtime inputs came from `b27530db2`. The running controller
SHA-256 was `35b39579ab4594e2b810f1c0a2237d815578c0432197be8fde2ca08b84ddbefc`.
The live log identifies ingress as `nca`, the guest as `-` and the
original driver by the unlabelled hash after the image digest.
Temporary release trust, a local certificate authority and a test
app runtime kept the check local. The Ubuntu fixture added a tiny
project in `/app` for the unchanged plan snippet.

- The packed SDK installed in a clean project. The snippet compiled
  with strict TypeScript 5.9.3 and ran on Node 22.22.1. Both SDKs got
  exit 0 and the same output. Declarations, runtime exports and the
  cluster handle exposed no app, job or machine administration.
- Generated names on the explicit BusyBox image had 2 CPUs, 4 GiB RAM,
  20 GiB disk and 10 minute and 1 day timers. Named defaults kept the
  10 minute timer and had no removal timer. Both labelled Ubuntu guests
  reused the setup marker, had 1 hour and 30 day timers and appeared
  only under the matching label. IDs, machine, state and timestamps
  matched v3. Restart and copy timestamps were null.
- Exit 9 preserved separate streams and the order first, second, third.
  Stream offsets ran from 0 to 6 to 11. New clients resumed at byte 6,
  wrote input and got the same acknowledgement and stop exit 137.
  Both shells kept the directory, variable and function. Read, write,
  edit, upload, listing and download matched, including all 256 byte values.
- Both browser tunnels showed the page. PNG headers and dimensions
  matched at 15,926 bytes each. Each page observed one click, one Enter,
  three wheel events and the requested text. Both local forwards and
  both private and public links served the marker over the expected
  transport. Private links first redirected and set a cookie.
- Each live fork kept the server and file and left its parent unchanged.
  Each local snapshot listed 21,474,836,480 bytes. Restore kept the
  file digest without the running server. Snapshot removal, running
  resize to 3 CPUs, 5 GiB RAM and 21 GiB disk, manual sleep and removal
  matched.
- Both clients reported the same pending reasons for no eligible machine
  and a two-core request against a one-core quota. Missing-domain errors
  returned HTTP 400 with deployment and forwarding guidance.
- Another team's key got `NotFoundError`, HTTP 404 and `not_found` in
  each SDK for get, run and snapshot use. Retained handles let both
  commands reach the server independently of the lookup denial. Neither
  forbidden file nor either requested sandbox appeared.
