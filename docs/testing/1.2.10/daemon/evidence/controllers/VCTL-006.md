# VCTL-006 · PASS under the documented three-zone policy

The [pre-run reading](../../../README.md#reading-the-zone-requirement) requires
both serving zones to stay ready under enforced placement. The local run covered
the launch race, stale removal, worker limits and disk handoff. AWS closed the
enforcement gap. With min 2 and max 3, both original zones served every request
and promotion waited despite spare capacity. The 409 named the missing ingress
on a drain request. The promotion status reported a placement blocker. With
min 3 and max 4, the same candidate received its reservation 161 ms after the
third zone passed its probe. This was the only successful promotion observed
with placement enforced.

**Automatic promotion waited for healthy ingress in all three AWS zones.** Worker limits held.
The record asks to “Set worker min 2 max 3 across two required zones.” The daemon replied
HTTP 400 at `resources[0].zones` because it requires “three or more distinct AWS availability
zones” ([normalization](../../../../../../daemon/src/contract/normalize.rs#L291)).
The [SDK](../../../../../../sdk/python/src/nabedra_container_apps/specs.py#L2076) also requires three.
Keeping the 1.2.9 placement rule preserves its failure coverage. With a ceiling of three,
three healthy ingress workers leave no slot for a separate automatic promotion candidate.
The exact two-zone declaration remains unsupported. Check that layout if the product
accepts it in future. The three-zone result below covers the supported layout only.

## AWS follow-up · PASS for enforced three-zone promotion

One run at `b2ad2a71e1c6fdc6c9e670b872ed55439fda9d4e`, limited to the promotion gap.
Six Ubuntu 24.04 `m7i.xlarge` Spot instances. The daemon's reported instance and zone on
each host matched its EC2 metadata. The controller used its own instance role for the
live subnet lookup. The [release build](https://github.com/nabedra/container-apps/actions/runs/52036370781)
set only the built-in helper image to pinned BusyBox. The capacity-only job ran zero times.
All six installed binaries matched SHA-256
`09c835c8b9db959b586998523efa089629c3ec9a2250ad1b244922a07fcafb5c`.

| Bounds | Workers + pending | Observations |
| --- | --- | --- |
| 2–3 | 2 + 0 → 2 + 1 → 3 + 0 | Three zones configured. Only m2 in us-east-1b and m3 in us-east-1c had healthy worker ingress. The sole automatic candidate m5 joined without ingress and had no allocations, with 3.75 CPU cores free. It remained a worker for 10.109 s above the minimum. |
| 2–3 | 3 + 0 | Infrastructure drain of m2 returned 403 for baseline ingress. Draining m5 returned 409 with “replacement ingress must be ready in every required zone”. |
| 3–4 | 3 + 0 → 3 + 1 → 4 + 0 | Raising the bounds changed the blocker to “waiting for worker capacity”. With m4 active in us-east-1a at 24.810 s the cluster still waited for safe placement. Only that new zone awaited an initial probe. |
| 3–4 | 4 + 0 → 3 + 0 | The third healthy probe appeared at 26.124 s, m5's reservation at 26.285 s (generation 73), then its claim at 27.196 s (74). The same m5 became a controller. The dedicated controller m6 joined without consuming a worker slot. |

Across 2,496 read-only samples of committed state (largest gap 21.15 ms) and 325 API
samples, no worker bound was crossed and no ready zone was lost. All three controllers
agreed on votes for m1, m5 and m6 across the three zones. Membership remained stable
for 31.234 s after convergence, with six distinct joins and no departures overall.
Every one-second route check returned HTTP 200 with the expected body (51 each via m2
and m3, 36 via m4 once ready). Six other apps deployed at ten-second intervals reached
Ready in 0.945–1.007 s against 90 s. Only m3 hosted allocations.

The runner reported three minutes and $0.03. Its post-run listing showed zero machines.
An independent AWS check confirmed all six instances terminated, zero tagged volumes
remaining and the $120 monthly limit unchanged.
[AWS observations](assets/VCTL-006/aws.jsonl) include the
transition times in `at` on commit rows. [Build inputs](assets/VCTL-006/aws-environment.txt)
give the commit, plain and configured hashes, then the image.

To repeat with the repository's AWS identity and region checks in place, run

```sh
scripts/aws/check run VCTL-006 --ref b2ad2a71e1c6fdc6c9e670b872ed55439fda9d4e
```

## Original local check · PARTIAL_PASS

Promotion ran with two observed ingress zones and no enforced zone policy.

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
