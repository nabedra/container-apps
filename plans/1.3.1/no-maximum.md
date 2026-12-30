# A maximum that can be taken away

**Today.** A pod may take at most `max_cpu` and `max_memory`. Whoever sets neither gets what the pod reserves, and there was no way to say "no maximum".

**From 1.3.1 on**

| `max_cpu`, `max_memory` | In the SDK | In the API |
|---|---|---|
| What the pod reserves | not given, `"reserved"` | missing, `null` |
| A number | the number | the number |
| No maximum | `None` | `"unlimited"` |

- The default stays. An app that sets nothing keeps its maximum, also when an older SDK deploys it, and `app.max_cpu` is the number it gets.
- **CPU:** the pod takes what is free. Busy pods share by what they reserve.
- **Memory:** when the machine runs out, the pod furthest over what it reserves is stopped and starts again. Pods within what they reserve, Docker and the daemon go on.
- Scaling rules on CPU and memory measure against 2 cores and 1 GiB, or what the pod reserves if that is more.
- A quota that limits CPU or memory counts maximums, so a pod without one waits and says so.

## Design

The template of the pod has the limit 0, which the machines already read as "none". `docker.rs` then leaves out only the limit. The memory reservation and the order in which the kernel stops processes are set for every pod.

**Lists.** An older SDK expects a number for each pod. It gets all that the pod's machine has, which is the most the pod can take. Two new fields, `unlimited_cpu` and `unlimited_memory`, tell a newer SDK that there is no maximum, and it shows `None`.

**Older versions in the cluster.** Until every machine runs 1.3.1 such a deploy is refused. After the first one, no older machine can join.

## For the release notes

- Set `max_cpu=None` or `max_memory=None` to take a pod's maximum away. Without a memory maximum, a program that leaks memory takes what its machine has free before it is stopped.
- Update every client of this cluster to 1.3.1 before you use it. An older SDK fails when it reads or lists an app or job without a maximum.
