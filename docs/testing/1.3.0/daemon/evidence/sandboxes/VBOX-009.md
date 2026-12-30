# VBOX-009 · PASS

On 2026-12-30 a person took over the desktop with `nca box screen`, clicked
the number the page asked for and handed back the same tab. Playwright saw it
at once, without a reload or a new session. The whole record was observed in
this one run on the final product, `18ad54a4c`.

[Commands and fixture](../../helpers/VBOX-009/README.md) ·
[Output with the person](assets/VBOX-009/person.txt)

## 2026-12-30, product `18ad54a4c`, with a person

Attempt 3, on the laptop from PowerShell: WSL x86_64, Linux 6.18.58.1,
systemd 259, Docker 29.1.3, a fresh controller and guest. The helpers are the
ones in this repository. The app runtime and proxy are integration doubles.

| Sentence | Observed |
| --- | --- |
| The browser runs inside the guest, driven over CDP | Playwright 1.66.1 reached Chromium 159.0.8154.112. The fixture on guest localhost gave HTTP 200 |
| A PNG shows the known marker | 6,000 pixels of RGB (215, 25, 131) at (80, 166) |
| Click, query, Enter and 3 steps down through the screen API | 1 click, `violet`, 1 Enter, 3 × 120, `Result 17: violet`, offset 360 |
| A person completes a one-time challenge | Asked for 5, clicked 5, a click the browser trusted. 8 clicks by a script were ignored before |
| The same tab comes back, seen through Playwright | Same tab, session, mark, address and start time, 1 load. One live viewer, none before |
| A second PNG | 6,000 pixels of RGB (20, 140, 82) at (80, 166), 0.21 s after the click was noticed |
| Control: an unrelated team | HTTP 404 for view, drive, live viewer and CDP |

The person also sent a picture of the page saying "DONE. Close THIS viewer
tab." The viewer was still open when the check ended, which changes nothing.

## Rehearsals without a person

[Laptop output](assets/VBOX-009/rehearsal-2-laptop.txt) ·
[EC2 output](assets/VBOX-009/rehearsal-1-ec2.txt) ·
[Stand-in dry run](assets/VBOX-009/standin-dry-run-ec2.txt)

### 2026-12-30, product `0aee66fcc`

Attempt 2 ran the owner's command on the laptop, started from PowerShell,
with the stand-in: WSL x86_64, Linux 6.18.58.1, systemd 259, Docker 29.1.3,
helpers `e6e64f852`, the runtime and guest of 2026-12-29. Three complete runs,
each with a fresh controller and guest, took 219, 215 and 153 s beside other
builds.

What the check does differently since the person's try: Playwright notices
the click by itself, compares the tab, the page's session, a mark set before
the handover, the document's start time and the load count, and takes the
second PNG. Only then the page says "DONE. Close THIS viewer tab. Leave the
browser inside alone." The page keeps the number asked for, the button
clicked and whether the browser trusted the click. The click on the asked
number is the handback, as the page says.

| Observed | EC2, attempt 1 | Laptop, attempt 2 |
| --- | --- | --- |
| Playwright over CDP, fixture on guest localhost | HTTP 200, three guests | HTTP 200, three guests |
| Marker in the PNG, 6,000 pixels of RGB (215, 25, 131) | at (80, 166), three guests | at (80, 166), three guests |
| Screen API: click, `violet`, Enter, 3 steps down | 1, `violet`, 1, 3 × 120, `Result 17: violet` | the same, three guests |
| Unrelated team: view, drive, live viewer, CDP | HTTP 404 for each, three guests | HTTP 404 for each, three guests |
| 8 clicks by a script on the challenge | ignored | ignored |
| Stand-in types, clicks a wrong number, then the right one, closes its tab | not reached | trusted click, same tab, session, mark and start time, 1 load, second PNG with the green marker, all within 0.21 s |
| Stand-in clicks, then closes **the browser inside** | not reached | the same within 0.32 s, and closing it changed nothing |
| Stand-in reloads the page inside | not reached | refused: `NOT YET`, session and mark lost, 2 loads |

- **Attempt 1** (EC2 m8i.2xlarge, Linux 7.0.0, helpers `72c84c01a`): the
  stand-in failed before it touched the screen. The viewer forbids code from
  strings and the stand-in's wait needed that. The viewer itself was right.
- A **dry run** on EC2 (helpers `e6e64f852`) then tried only the repaired
  stand-in against the real `nca box screen`, with no sentence judged.
- The stand-in opens the printed address in its own Chromium, reads the
  number from the picture and uses mouse and keyboard on the live screen. It
  has no connection to the guest.
- From `341cfc0e6` to `0aee66fcc` no change touches the screen, the browser,
  the tunnel, the guest or its image. `ee860a6f6` gives each engine its own
  host user. The sentences above were still observed again on this build.
  Later, `e6ab39ddd` added Matplotlib's font list to the default image.

## 2026-12-29, product `341cfc0e6`, with a person

On 2026-12-29 one isolated controller at
`341cfc0e6ffa1db44c5be050593cc244bce076ea` ran on WSL x86_64,
Linux 6.18.58.1, systemd 259, Docker 29.1.3 and a private 32 GiB XFS
volume. Its KVM desktop had 2 CPUs, 3 GiB RAM and an 8 GiB disk.
The runtime came from `b27530db2`. The app runtime and proxy used
integration doubles. The driver used LinuxNet with a private bridge.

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
  original tab and session without a reload, or the second PNG.

The running controller's SHA-256 was
`974c30e06705cdf85296349f4cb4d1901d465283f79a41f30a0bc4d4313f8266`.
The first standalone hash identifies the unmodified driver, `host` and
`nca` use the fixture trust root and the hash marked `-` identifies the
guest binary. One run only.
