# VUPD-001 · Manual rolling update

**PASS** on 2026-12-29. One main run and one negative control under the
[frozen 1.2.4 guarantee](../../../../1.2.4/daemon/rubrics/self_update.csv)
and [original reading](../../../../1.2.4/README.md#readings).

## What ran

Each run used a fresh cluster of three controllers and two workers on Docker
machines in x86_64 WSL Ubuntu. Each machine had four CPUs and 5 GiB of memory.
Both release builds came from `a32fe3116e43ca6eec86c0a9e1228ca520b1d63f`
and trusted the same temporary signer. The higher fixture changed the version
to 1.3.1 and listed 1.3.0 in `updates_from`. Automatic checks were disabled
and the private HTTPS source served the binary at 2,000,000 bytes/s.
These optimized builds used 16 code generation units and no cross-crate
link-time optimization. The scheduled update and guest behavior belong to
[VBOX-022](../sandboxes/VBOX-022.md).

| Executable | SHA-256 |
| --- | --- |
| 1.3.0 | `3be70cd99114ec239d555d073707f58d140ee862c7b2cad0cbfa8b9f5a9fcdce` |
| 1.3.1 | `085765182ed32892b2efa30a232e1e5447d31d2f3b625ef76e1c10593fca7cf8` |
| 1.3.0 control | `d7203071d15e0ab7a589c21fd5fb2a0123e0678f2cecea8695e7fcb67f49914a` |

## Main run

[Measurements](assets/VUPD-001/main.json) · [Client samples](assets/VUPD-001/main.tsv.gz)

All five machines started with the 1.3.0 hash. Four ready `web` pods ran on
m1 through m4 behind the ingress route. The SDK call `cluster.updates.start()`
returned `updating` with target 1.3.1. From two seconds before the call
until 30 seconds after `update.finished`, the window was 165.9 s. The
one-minute load was 5.55 before the clients started and 0.66–3.27 in the
window. One of 82 load samples included a compiler.

| Observation | Result |
| --- | --- |
| HTTP at 20 requests/s per client, 2 s deadline | Ingress 3,317/3,317 HTTP 200, slowest 179.3 ms. Direct pod 3,317/3,317 HTTP 200, slowest 55.5 ms. Zero failures across all 8,775 requests, including outside the window. |
| Changed SDK deploy every 5 s via m2, rotating through five apps | 33 distinct updates, 33 accepted and ready. Slowest call 47.1 ms against 10 s. Longest wait for ready 12.6213 s against 60 s. All 44 deploys in the full run became ready. |
| Versions, order and availability | All five reported 1.3.1 within 134.5 s of the call against 600 s. All hashes matched. The controllers moved m2, m3, then original leader m1 after handing over. Workers m4 and m5 followed. |
| One machine at a time | No overlap in the controller restart intervals from the daemon journals. The next download began 0.307, 2.102, 1.454 and 0.670 s after the preceding machine logged active on 1.3.1. |
| Status and events | 134 once-per-second polls during the update, all with the target and five version and state rows. No errors or out-of-order moves. One `update.started`, one `update.machine_updated` per machine in the same order, then one `update.finished`. |
| App continuity | All four container IDs and start times matched before and after the move. |
| Final state | All five `updated` on 1.3.1, cluster `idle`, no target. CLI JSON matched the SDK to 1 ms. The text showed the same state and five rows. |
| Second start | SDK and CLI both reported up to date. No change to versions, binary hashes, daemon process IDs or start times, or web containers. |
| Old peer | A fresh machine running 1.3.0 tried to join and exited 1 with `incompatible_api`. The cluster still listed five machines. |

## Negative control

[Measurements](assets/VUPD-001/control.json) · [Client samples](assets/VUPD-001/control.tsv.gz)

The [original patch](../../../../1.2.4/daemon/helpers/VUPD-001/final/control.patch)
let both followers update together. Only in this run, the source held the
final chunk of the first binary transfer for up to three seconds for a
concurrent download to catch up. The timeline still measured actual daemon
stops and starts from the journals.

The check caught a **148 ms** overlap between m3 and m2. Their daemons
were away at +26.521–26.682 s and +26.534–26.718 s, respectively.
Twenty-five polls showed both updating. The control reported false for
both one controller at a time and waiting for the preceding machine.
Its load was 1.25 before the clients started and 0.26–1.21 in the window.
All 2,814 ingress requests, 2,813 direct requests and 28 deployments in
that window succeeded.

## Repeat in a clean Linux clone

Use the [shared Docker fixture](../../../../1.2.4/daemon/helpers/shared/final/)
with its images cached and a free 172.31.225.0/24 subnet. Run the
[helper](../../helpers/VUPD-001/) from the repository root in a login shell.
Keep the temporary build and signing material private. Only the analysis
and client samples under `out-main` and `out-control` are evidence.

```bash
h=docs/testing/1.3.0/daemon/helpers/VUPD-001
work=$(mktemp -d)
bash "$h/build.sh" "$work/build" a32fe3116
bash "$h/run.sh" "$work/build"
```
