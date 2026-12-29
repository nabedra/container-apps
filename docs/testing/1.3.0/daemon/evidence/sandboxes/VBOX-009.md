# VBOX-009 · PARTIAL_PASS

On 2026-12-29 one isolated controller at
`341cfc0e6ffa1db44c5be050593cc244bce076ea` ran on WSL x86_64,
Linux 6.18.58.1, systemd 259, Docker 29.1.3 and a private 32 GiB XFS
volume. Its KVM desktop had 2 CPUs, 3 GiB RAM and an 8 GiB disk.
The runtime came from `b27530db2`. The app runtime and proxy used
integration doubles. The driver used LinuxNet with a private bridge.

[Commands and fixture](../../helpers/VBOX-009/README.md) ·
[Output and SHA-256 hashes](assets/VBOX-009/run.txt)

- Playwright 1.66.1 connected over CDP to guest Chromium 159.0.8154.112.
  The fixture on guest loopback returned HTTP 200. The screen API's
  1280 × 800 PNG contained the 100 × 60 pink rectangle at (80, 166).
  All 6,000 pixels matched RGB (215, 25, 131).
- The screen API clicked the field, typed `violet`, pressed Enter and
  scrolled down three steps. The page reported one click, that text,
  one Enter, three wheel deltas of 120, a 360-pixel offset and the
  expected `Result 17: violet`.
- An unrelated team given the target metadata received HTTP 404 for
  screenshot, click and both tunnel requests (viewer 6080 and CDP 9222).
- The local journal counted one `nca box screen desktop` launch and
  one viewer helper exit. The person saw the same result, reported a
  prompt to click 4, clicked it and saw “Done”. The fixture shows that
  message only after a trusted click on the randomly requested button.
  The number itself was not logged and cannot be verified independently.
- The person reported closing Chromium. Playwright raised
  `TargetClosedError` while waiting for handback. The run did not
  independently confirm challenge completion through Playwright, the
  original tab and session without a reload, or the second PNG. The
  remaining check needs the person to close only the local viewer tab,
  leaving guest Chromium open for the original Playwright connection.

The running controller's SHA-256 was
`974c30e06705cdf85296349f4cb4d1901d465283f79a41f30a0bc4d4313f8266`.
The first standalone hash identifies the unmodified driver, `host` and
`nca` use the fixture trust root and the hash marked `-` identifies the
guest binary. One run only.
