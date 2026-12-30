# VBOX-009 · PARTIAL_PASS

One sentence is open: **a person** opens `nca box screen`, completes the
one-time challenge and hands back the same tab, seen through Playwright and
a second PNG. Everything else was observed. On 2026-12-30 no person was
available. A program stood in for one to rehearse the handover, which does
not count as a person and changes no verdict.

[Commands and fixture](../../helpers/VBOX-009/README.md) ·
[Laptop output](assets/VBOX-009/rehearsal-2-laptop.txt) ·
[EC2 output](assets/VBOX-009/rehearsal-1-ec2.txt) ·
[Stand-in dry run](assets/VBOX-009/standin-dry-run-ec2.txt)

## 2026-12-30, product `0aee66fcc`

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

**What remains.** A person runs one command on the laptop and clicks one
number. It prints `VBOX-009 PASS` or what is missing, and keeps its output
in the folder's `results/`:

```powershell
wsl -d Ubuntu /home/dev/nca130r/owner-009/go
```

The folder holds the programs of `e6e64f852`. If a later change touches the
screen, the browser, the tunnel or the image, run `owner-009/prepare COMMIT`
first.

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
