# VBOX-009

Start in a fresh Linux clone on an exclusive KVM host. Use the
[VBOX-023 prerequisites](../VBOX-023/README.md) with the default desktop
image, the [VBOX-013 driver](../VBOX-013/README.md), iproute2 and nftables.
The Python client needs Playwright and Pillow. Chromium runs in the VM.

```bash
h=docs/testing/1.3.0/daemon/helpers
python3 -m venv ../python
../python/bin/pip install playwright==1.66.1 pillow==13.0.0
bash "$h/VBOX-013/build.sh" ../build
bash "$h/VBOX-009/handover.sh" ../build "$proof" "$stage" "$image" ../python/bin/python
```

`handover.sh` runs the whole check and brings the person in. It starts the
controller and the guest, runs `nca box screen desktop` outside the private
network, opens the printed loopback address, prints one line with the
result and removes everything. Do not copy the address into a log.

The check uses the signed image pin, a private controller, LinuxNet with a
private bridge, a 32 GiB sparse XFS volume and the existing fake app and
proxy adapters. It gives setup 600 seconds. The guest only serves the local
fixture. The SDK controls the X display. Playwright connects to the visible
Chromium tab through the Chrome DevTools Protocol (CDP). It reads the
page's events and document identifier. Only screenshot hashes and marker
measurements are recorded. An unrelated team gets the target metadata
and tries to capture, click and open the two live tunnels.

## The handover

The page inside shows a random number from 1 to 8 and eight buttons. The
person has ten minutes to click that number. Each number counts once. A
wrong click spends it and the page asks for another. The page keeps every
number, the button clicked, whether the browser trusted the click, its time
and its position. Clicks by a script are ignored, which the check tries first.

Playwright waits on the page and notices the click within 50 ms. At once it
compares the page's session, a random mark set before the handover, the
load count, the document's start time, the address and the browser's tab
identifier, takes the second PNG and counts the viewers connected to the
guest's display. Only then the page says "DONE. Close THIS viewer tab. Leave
the browser inside alone." What the person closes after that is written down
and changes nothing. A reload or a browser closed before the click gives
`NOT YET` with the reason.

`handover.sh` prints `VBOX-009 PASS` only if a person did it. To rehearse
without one, a program opens the same address in a browser of its own, reads
the number from the picture and uses mouse and keyboard on the live screen.
It has no connection to the guest. Its runs say `REHEARSAL`.

```bash
bash "$h/VBOX-009/rehearse.sh" ../build "$proof" "$stage" "$image" ../python/bin/python
```

On the [shared EC2 runner](../shared-ec2/README.md), use `--build
$h/VBOX-013/build.sh`, `--image "$image"` and the commands above from
`python3 -m venv` on, without the build.
