# VBOX-009

Start in a fresh Linux clone on an exclusive KVM host. Use the
[VBOX-023 prerequisites](../VBOX-023/README.md) with the default desktop
image, the [VBOX-013 driver](../VBOX-013/README.md), iproute2 and nftables.
The Python client needs Playwright and Pillow. Chromium runs in the VM.

```bash
h=docs/testing/1.3.0/daemon/helpers
python3 -m venv ../desktop-python
../desktop-python/bin/pip install playwright==1.66.1 pillow==13.0.0
bash "$h/VBOX-013/build.sh" ../build-desktop
bash "$h/VBOX-009/run.sh" ../build-desktop "$proof" "$stage" "$image" ../desktop-python/bin/python
```

The check uses the signed image pin, a private controller, LinuxNet with a
private bridge, a 32 GiB sparse XFS volume and the existing fake app and
proxy adapters. It gives setup 600 seconds. The guest only serves the local
fixture. The SDK controls the X display. Playwright connects to the visible
Chromium tab through the Chrome DevTools Protocol (CDP). It reads the
page's events and document identifier. Only screenshot hashes and marker
measurements are recorded. An unrelated team gets the target metadata
and tries to capture, click and open the two live tunnels.

At `Human handover ready`, a person has ten minutes to run the following
command from another interactive terminal in the same clone, outside the
private network namespace.

```bash
bash docs/testing/1.3.0/daemon/helpers/VBOX-009/handover.sh
```

Open the printed loopback address privately. Follow the on-screen prompt
once. Leave the guest Chromium window open. Close only the local browser
tab showing the loopback address and press Ctrl+C in that terminal. The helper
runs `nca box screen desktop` over the temporary local controller socket
with automatic browser launch disabled. Do not copy the address into a
log. The check compares the original tab, document identifier and load
count, then checks the new marker in the second PNG. If nobody is
available, the operator can end the wait without claiming a handover.

```bash
sudo -n touch "$(cat "$h/VBOX-009/.active")/skip"
```
