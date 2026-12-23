# RES-301: what is expected, written before the counted run

Product: `nca` built from `dffcb3e0`. API v3. The record's text is binding; this file fixes how it is read and measured.

## Cluster

| Record | Run |
|---|---|
| in-process cluster, 3 workers, 1 controller running workloads | 4 Docker machines: `m1` the only controller (it runs pods), `m2`, `m3`, `m4` workers |
| injected host sizes | container limits and filesystem size, which the daemon measures: 2 CPUs, 3 GiB, a tmpfs of 100 GiB at `/var/lib/nca` |
| fake runtime, its start and stop counters | each machine's own Docker; its event stream |
| the fake runtime delays container removal by 2 s | `proxy.py` on the daemon's Docker socket holds every `DELETE /containers/{id}` for 2 s (release part only), and logs each |
| 5 simulated minutes | 300 real seconds |
| `GET /v2/cluster/resources` | `GET /v3/cluster/resources` |
| `machines.resources()` | `resources` of each item of `cluster.machines.list()` (1.2 removed the machine resource subroute), and `nca machine get` |

## Fixtures

| Record | Declaration | Allocated disk expected |
|---|---|---|
| local persistent 10Gi | `Volume("loc", type="local", size="10Gi")` | 10 GiB on the machine that stores it, until deleted |
| ephemeral 2Gi | `Volume("eph", size="2Gi")` | 2 GiB per pod that mounts it, while the pod is listed |
| volume without size | `Volume("tmp")` | 0 |
| external disk 50Gi | `Volume("ext", type="persistent", size="50Gi")`, answered by a fake handler with a 64 MiB loop device | 0 |
| shared NFS volume | `Volume("shr", type="shared", size="20Gi")`, a real NFSv4 export | 0 |

One pod with all five therefore makes exactly 12 GiB (12,884,901,888 bytes) on its machine.

## Readings settled before the run

1. **Handler runs.** Record: allocated is the sum of "every pod placed there (... and handler runs while they run; the
   room reserved for handlers is taken off `allocatable` on controllers and is not counted in allocated)". API v3:
   "`responder_reserved` is the pool held outside ordinary allocatable capacity. `responder_allocated` is the part
   currently assigned to active and stopping attempts." In 1.2 a handler is a job with `on`. Read as: an attempt of an
   ordinary event job (run id `r-...`) is in `allocated`; an attempt of an infrastructure responder (run id `hr-...`,
   the volume handler among them) is in `responder_allocated`, against `responder_reserved`, and not in `allocated`.
2. **The shrink.** Record: "restart one daemon with half its memory and disk". `docker update --memory 1536m` on
   `m3`, `mount -o remount,size=50g /var/lib/nca`, `systemctl restart nca`. The machine is not rebooted and its
   container is not made again, so its state survives in the tmpfs. It is not kept on a disk: the daemon measures the
   size of the filesystem of `/var/lib/nca`, and of the filesystems to hand only a tmpfs can be made smaller while its
   files are in use (ext4 does not shrink while mounted). What a reboot of a resized host does to containers is not
   observed.
3. **"A new pod stays pending rather than landing there."** The new pod is pinned to `m3` (`requires`), so `m3` is
   the only machine that could take it.
4. **A read while a release is in progress** is a stable reading (below) in which a pod is listed `draining` or
   `stopped` in the pod lists both before and after the figures are read.

## A reading

`nca cluster resources`, `nca machine get` of the 4 machines and `nca cluster resources` again; the pod lists and the
volume list; `GET /v3/cluster/resources`, `cluster.resources()`, `cluster.machines.list()`; then the lists and the
`nca` reads again. It is **stable** when the `nca` figures, the pod set (id, machine, reservation, generation) and the
volume set are the same at both ends; only stable readings are compared across surfaces (the others are counted).
`available == allocatable - allocated` is checked on every single answer, stable or not.

All figures are compared as integers: millicores (a float that is not a whole number of millicores fails) and bytes.

On every stable reading:

- every field (`capacity`, `allocatable`, `allocated`, `available`, `responder_reserved`, `responder_allocated`; CPU,
  memory, disk) of the cluster equals the sum of the 4 machines;
- the raw route and the SDK give the figures of `nca`;
- per machine, allocated CPU and memory equal the reservations of the listed pods that are not responder attempts, and
  `responder_allocated` those of the responder attempts;
- per machine, allocated disk equals the sizes of the listed non-ephemeral local volumes stored there plus 2 GiB for
  every listed pod whose generation mounts the ephemeral 2Gi volume;
- every pod's reservation is the one its app declares.

## Parts and counts

- `fixtures`: one app with all five volumes (disk 12 GiB on one machine, 0 elsewhere), stopped (10 GiB), started
  (12 GiB), removed with the local volume retained (10 GiB), volume deleted (0); the controller's handler pool taken
  off `allocatable`; a responder attempt and an event-job attempt while they run.
- `main`: seeds 0 to 19, 30 operations each, chosen from deploy (or redeploy at 4 apps), scale (0 to 3), stop, remove,
  volume add. A reading right after each operation and one when the cluster is at rest (90 s at most). At the end of a
  seed everything is removed and nothing stays allocated.
- `release`: seeds 0 to 99, 30 deploys, scales and removals each, removal delayed 2 s; at least one stable reading
  after every step and up to three while a release is in progress. A seed must have at least 10 readings during a
  release within its 30 steps.
- `shrink`: four pods of 200 MiB and four of 64 MiB with 12 GiB local + 2 GiB ephemeral on `m3`; then the shrink.
  Expected: memory and disk `available` negative and `allocatable - allocated`; the 8 containers keep id, start time
  and restart count for 300 s; new pods pinned to `m3` (32 MiB with a 2 GiB volume; 16 MiB with none) stay pending.
  Then one 200 MiB pod is removed (memory fits, disk still negative): the specification says `m3` "receives no new
  pods" until `available` is not negative, so **both** new pods must still be pending. Then one disk pod is removed:
  the new pod with the volume is placed on `m3` and ready.

## Controls

- `clamp-available.patch`: the `shrink` part must fail its negative check.
- `leave-stopping-out.patch`: the `release` part (seeds 0 and 1) must fail.
