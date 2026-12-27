# VCTL-006 · PARTIAL_PASS

Worker limits held. **Promotion ran with two observed ingress zones and no enforced zone policy.**
The record asks to “Set worker min 2 max 3 across two required zones.” The daemon replied
HTTP 400 at `resources[0].zones` because it requires “three or more distinct AWS availability
zones” ([normalization](../../../../../../daemon/src/contract/normalize.rs#L291)).
The [SDK](../../../../../../sdk/python/src/nabedra_container_apps/specs.py#L2076) also requires three.
Keeping the 1.2.9 placement rule preserves its failure coverage. With a ceiling of three,
three healthy ingress workers leave no slot for a separate automatic promotion candidate.
The next supported check would use min 3, max 4, three verified ingress zones and an empty
fourth worker without ingress. That would exercise enforced placement during promotion.
It would still leave the exact two-zone declaration unsupported.

One run at `5605827d7c9607baeb2795aa096f4023aebab52b`. The offline development build used
`integration-faults` for local provider and block device hooks. SHA-256
`ed3f3fcee2ea403d9251409e542e77d67c5fb6ae0bfb276caf88ba7de5faddf3`.
Six Docker machines in WSL Ubuntu, two CPUs and 3 GiB each. Load 1.35 at timed start.
The VRLT-003 fixture answered metadata, subnet and outbound health checks.
The built-in image pointed to local BusyBox. The driver supplied machines and answered
volume requests using a shared directory for the disk. No remote provider ran.

| Stage | Enrolled + pending workers | Observation |
| --- | --- | --- |
| Floor | 2 + 0 | B joined as auto, C as worker. One of three votes and “waiting for worker capacity”. Reserving and claiming F as a dedicated controller left both counts unchanged. |
| Race | 2 + 1 → 3 + 0 | Two infrastructure requests started at 8.220 s. One invitation succeeded, the other got 409 at the maximum. A third request also got 409. Registration exchanged the reservation for D. |
| Promotion | 3 + 0 → 2 + 0 | At generation 62 the committed reservation still showed B as a worker. Infrastructure removal got 403. D served requests before B became a controller. F joined without consuming a worker slot. A, B and F voted. |
| Zoned drain | 2 + 1 → 3 + 0 | Enabled A/B/C inventory, with workers serving zones A and B. Both zones initially awaited fresh probes at 14.525 s and cleared by the 14.682 s sample. Route requests succeeded throughout. With E active, another worker request got 409. |
| Disk and ingress | 3 + 0 → 2 + 0 | E passed the committed ingress check and served the route before C began draining. The disk journal showed one format, mount, unmount and second mount. Neither host had a running writer at detach. The new writer on E read back `retained` on the same disk before C was removed. |

Across 360 samples, at least two active workers remained, total enrolled and pending never
exceeded three and both required zones answered the route. The log retains sampled changes
and periodic snapshots. Over 30.647 s after removal, D and E stayed active. The full event
history had six distinct joins and one departure, C. All 59 one-second GETs through A
returned 200 with the expected body. The route moved from the probe to a healthy app on D
before draining C. Six other apps deployed at ten-second intervals reached Ready in
0.345–1.306 s against a 90 s limit.

[Observations](assets/VCTL-006/events.jsonl) · [Environment](assets/VCTL-006/environment.txt)

The helper finished and removed its machines, volumes and network. A separate outer staging
script reported a trailing shell parse error after cleanup when its temporary file was reused
for status inspection. The final stability and traffic records were present and all helper
assertions succeeded, including the expected rejection. No rerun.

To reproduce from the Linux clone with the three images in `run.sh` cached, run

```sh
export CARGO_TARGET_DIR="$HOME/.cache/nabedra-pr1-target"
d=docs/testing/1.2.10/daemon/helpers/VCTL-006
bash "$d/build.sh"
bash "$d/run.sh" "$PWD/nca-fixture" /tmp/vctl006
```
