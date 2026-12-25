# PYREP-001 — PASS

The frozen record ran once on 2026-12-25. Both phases exited 0.

| Candidate | Value |
| --- | --- |
| Product commit | `07d784e209f3cc64f3cbe2e59a2235d2e5e4b44f` |
| Daemon | nca 1.2.7, dev profile with debug info disabled |
| Daemon SHA-256 | `7c2837e970da758822b37f78d11a0bf1bd6fbe8fb07da297eaac0adb82fab65d` |
| Packaged SDK | nabedra_container_apps-1.2.7-py3-none-any.whl |
| Wheel SHA-256 | `90cddf7df51619fcfd0f40254d28a6289f8163117864f59de4270ddbad43dcbe` |
| Environment | Python 3.14.4 in a virtual environment, separate Ubuntu WSL checkout, one systemd/Docker machine (2 CPUs, 3 GiB), anonymous local registry mirroring public busybox:stable |

## Observations

| Frozen criterion | Observation |
| --- | --- |
| Six successful local replacements | The source used non-default values for all 20 constructor fields, including typed private image, secret references, route, volume and autoscale objects. Each replacement was a distinct App with all 20 field values and types, nested typed values and `to_dict()` equal to an independent constructor call. Omitted field counts were 20, 19, 18, 12, 6 and 12 respectively for no arguments, ID, image/scale, nonempty collections, nullable values, and empty collections with scale 0. Whole maps and sequences matched, including replacement keys, sequence lengths and order. |
| Seven constructor refusals | Both calls produced the same exception class and path, where present. Unknown keyword and version metadata produced TypeError; the other five produced ValidationError with paths `id`, `command`, `scale`, `health` and `max_cpu`. |
| Immutability, no requests, unchanged inputs | Both source and copy refused field assignment (AttributeError) and labels mutation (TypeError). Changing the caller's labels map after replacement affected neither declaration. Independent source values, types, wire snapshots and version were checked after each case, and the input maps and sequences were compared to snapshots. Across 14 local and 3 live replacement calls, the SDK transport and socket audit recorded zero network operations. |
| Live deployment, get and list | The original deployment reached ready. Both retrieved originals matched all 20 fields, types and wire values, with version 1. The three replacements (get with no arguments, list with no arguments, get with changed ID, labels and env) were distinct declarations with all 20 fields, types and wire values matching independent constructor calls. All result versions were None; both retrieved source versions stayed 1. The changed copy deployment reached ready. Readback of both IDs matched their full expected declarations; original version was 1 before and after the copy, and copy version was 2. |
| Negative control | The same declaration comparison rejected an intentionally merged nonempty labels map with `labels: replacement keys differ`. |

All criteria were observed. No containers, volumes or networks with the test prefix remained after cleanup.

Raw output is in [local.txt](assets/PYREP-001/local.txt) and [live.txt](assets/PYREP-001/live.txt).

## Repeat

In the candidate checkout on the Linux filesystem, with the binary and wheel built from that commit, use the same private working directory for both phases. The check installs the wheel into a virtual environment and runs the script against the installed package.

```bash
export LIVE_PREFIX=nca127-pyrep LIVE_SUBNET_PREFIX=172.31.217
check=docs/testing/1.2.7/sdk/python/helpers/PYREP-001/run.sh
bash "$check" local "$NCA_BINARY" "$SDK_WHEEL" "$PRIVATE_WORK"
bash "$check" live "$NCA_BINARY" "$SDK_WHEEL" "$PRIVATE_WORK"
```
