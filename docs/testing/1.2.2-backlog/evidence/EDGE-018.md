# EDGE-018 Zero pods and back

Tree: branch `bl/EDGE-018` on `7b0a9d6d` (`backlog/1.2.2` with PYEDGE-007 merged). Product binary `~/nca123/rel/nca-7b0a9d6d`, `nca 1.2.2 (admin API v3)`, sha256 `5ee5a38aa90a82be09c54eb9844fa70567b29054f3e1c89c0d758673baa08b87` (release build; the same file was installed on all machines, checked against `live-nca-bl-edge018/nca`). Cluster: 4 Docker machines (controllers m1, m2, m4, worker m3; m1 and m2 are the ingress machines), SDK of this clone on the WSL host against `m2`. Host load average (`uptime`) during the product run: 16.13 at the start, 12.37 at the end; during the control run 13.65 and 20.06.

Reading table applied: a connection is the calling app's `connects_to` entry (checked in its declaration and in `apps.sources` of the target); `nca connections` does not exist in 1.2. "Persistent volume that is local to a machine" is a `Volume` of type `local`. Redeploy is `cluster.deploy(db)` of the one app. `nca cluster resources` was read through the CLI (`live cli m1 cluster resources`, JSON) and through `cluster.resources()`; both gave equal numbers every time. Nothing else of the table was needed. The record says "3 VMs"; the fixture has 4 machines.

## What was run

`db`: busybox httpd serving `/data` (a `local` volume of 64 MiB), `scale=2`, `port` 8080, `health` `/marker`, a plain-HTTP route `edge018.test`, `reserved_cpu` 0.1, `reserved_memory` 32Mi, default `stop_timeout` (30 s). The process writes `/data/marker` as `marker-slot-<NCA_SLOT>-<8 random bytes in hex>` only if the file does not exist, and appends a line to `/data/boots` on every start. `cl`: the calling app, `connects_to=("db",)`, a `sleep`. Steps, all in one run: deploy `db` and `cl`; `cluster.deploy(db(scale=0))` (only `db`, `cl` is never redeployed); poll every 1.4 s on average until no container of `db` exists on any machine; `cluster.deploy(db(scale=2))`; deploy of a fresh app `fz` with `scale=0` and a route `fresh.edge018.test`. At each stage (`before`, `zero`, `back`) one snapshot of: `docker ps -a` on all four machines (label `nca.alloc`), `apps.pods`, `apps.status`, `volumes.list`, resources, the calling app's declaration, version and container, `nslookup` (A and AAAA, three names) run inside the calling app's pod, the route from both ingress machines (`curl -H "Host: edge018.test" http://<ingress>/marker` on that machine), and `wget` from inside the calling pod to `0.db.internal`, `1.db.internal` and `db.internal` on port 8080.

## Sentences of the criteria

- Precondition, both pods ready and markers written before the scale-down: observed true. Pods `db:0:48` on m1 and `db:1:48` on m2, both `ready`, status desired 2, ready 2, running 2, pending 0. Markers read in the containers: slot 0 `marker-slot-0-5bedc0b49c9e9668`, slot 1 `marker-slot-1-bb69f8661031f49a`, each on a bind mount of its own volume at `/data`. Route 200 on m1 and m2. The calling app's `connects_to` is `["db"]`, `apps.sources("db")` lists `cl` tcp, and `wget` from `cl` to `0.db.internal` and `1.db.internal` returned slot 0's and slot 1's marker. `db.internal` answered the two pod addresses `100.64.0.3` and `100.64.1.2`.
- Within the 30 s stop grace plus 30 s no container of the app remains: observed true. The deploy call returned after 0.07 s. The pods were `draining` at once; the containers (httpd as process 1 does not act on SIGTERM) stayed `running` until the 30 s grace ran out, and none existed on any machine 32.68 s after the request (the poll's sample before that, at 30.0 s, still showed both). The 60 s bound is met with 27.3 s to spare. A final `docker ps -a` on all four machines showed only `cl/main/0` (the calling app).
- `nca cluster resources` shows the reservation released: observed true for CPU and memory, with the exact numbers. Allocated before: cpu 0.3, memory 100,663,296, disk 134,217,728. At zero: cpu 0.1, memory 33,554,432, disk 134,217,728. After scale 2: cpu 0.3, memory 100,663,296, disk 134,217,728. The fall is exactly 2 x (0.1 cpu, 33,554,432 bytes) and `cl` keeps its own. The sample taken when the containers were gone (32.7 s) already shows the lower numbers; the one at 30.0 s shows the higher. The disk figure does not fall: it is the two 64 MiB volumes (2 x 67,108,864 = 134,217,728), which stay allocated while detached, because the record also demands that their data is kept. "Holds no reservation" is read as the pods' CPU and memory; the volumes' disk reservation is reported as it is, not hidden (see the last section).
- DNS returns no address record: observed true. In the pod of `cl`, `nslookup -type=A` and `-type=AAAA` of `db.internal`, `0.db.internal` and `1.db.internal` all answered `** server can't find <name>: NXDOMAIN` (6 of 6). In all 17 samples taken from the request on, `db.internal` returned no address, also during the 30 s while the containers were still stopping, so an address of a stopped pod was never returned. Before: two addresses. The fresh app `fz.internal` also gave NXDOMAIN (A and AAAA).
- The route answers 503 from the ingress proxy: observed true. m1 and m2 both answered `HTTP/1.1 503 Service Unavailable`, `Retry-After: 5`, `Via: 1.1 Caddy`, body `no ready upstream` (17 bytes, as `docs/api/v3.md` says for a fixed scale of 0; the raw response is in `raw.json.gz` under `route[].raw`). The route also answered 503 in the poll samples from 0.2 s on and in all 4 samples after the containers were gone.
- `nca connections` still lists the connection (read as: the calling app's declaration still has it): observed true. At zero `cl` still has `connects_to ["db"]`, `apps.sources("db")` still lists `cl` tcp, the app's `version` is 1 before, at zero and after, and its container id `236411d04bd9` and `StartedAt` `2026-12-15T18:12:56.835661065Z` are unchanged through all stages. The calling app was never redeployed or restarted. The two volumes are kept (`v-5dd5cad6b5269973` slot 0 on m1, `v-46acff59edb5d6c0` slot 1 on m2, state `detached`).
- Redeploy with `scale=2` starts slots 0 and 1 on their volumes' home machines: observed true. The deployment was `ready` 6.0 s after the request. Pods `db:0:94` on m1 and `db:1:94` on m2 (same slots, new allocation `94`, new addresses `100.64.0.4`, `100.64.1.3`). The volume ids and their machine ids are the same before and after (slot 0 on m1, slot 1 on m2, state `available` again), each pod and each container is on the machine of its volume.
- They read their own markers: observed true. After the scale-up the markers read in the containers are exactly `marker-slot-0-5bedc0b49c9e9668` and `marker-slot-1-bb69f8661031f49a`. Each `/data/boots` has two lines: the first one is the first start's line, unchanged, the second the new start (`start 1797358377 slot 0`, `start 1797358459 slot 0`, and the same for slot 1), so the volume was attached again with its data and not re-created.
- They accept the other app's connections with no redeploy of it: observed true. `wget` from the unchanged `cl` container to `0.db.internal:8080` and `1.db.internal:8080` returned the same markers; `db.internal` answered the two new addresses and the route answered 200 on m1 and m2.
- A fresh deploy with `scale=0` applies with 0 pods: observed true. `fz`: `cluster.deploy` returned and the deployment was `ready` within the 60 s wait; status desired 0, ready 0, running 0, pending 0, `state` `ready`; `pods` empty; its declaration reads `scale` 0; no container on any machine; allocated unchanged (cpu 0.3, memory 100,663,296, disk 134,217,728); DNS NXDOMAIN; route 503 on m1 and m2.
- Negative control: observed failing, two ways (below).

The analysis (`analyze.py`) has 30 checks; the product run passes 30 of 30 (`assets/EDGE-018/product/analyze.log`).

## Negative control

The record names none. The same `collect.py` and `analyze.py`, unchanged, were run with `EDGE018_CONTROL=scale1`, on a fresh cluster with the same binary: every "scale=0" of the run is deployed as `scale=1` (the one fact that is wrong: the app is left at 1 pod). Result: 12 of 30 checks fail (`assets/EDGE-018/control-scale1/analyze.log`):

- no container of the app within 60 s: the poll ran 120 s and `db/main/0` was still running (`gone_after_s` null);
- no pods and desired 0: desired 1, ready 1;
- reservation released: allocated fell to cpu 0.2, memory 67,108,864 instead of 0.1 and 33,554,432; and the sample check on the same numbers;
- DNS: the A lookups of `db.internal` and `0.db.internal` answered `100.64.0.3` (only `1.db.internal` gave NXDOMAIN), and 79 of 79 poll samples (0.2 s to 119.3 s) contained an address;
- route 503: 200 on both ingress machines, and 200 in 79 of 79 poll samples;
- the boots line count after "back": slot 0 has 1 line, because it never stopped;
- fresh app: desired 1, 1 pod, scale 1, allocated cpu 0.4 and memory 134,217,728, DNS answered, route 200 (3 checks).

The checks that depend on the app really coming back (home machines, markers, traffic after the scale-up, caller untouched) still pass in the control, which is right: with slot 1 alone stopped and restarted they hold.

Second control, offline, on the product run's data: `analyze.py --swap-markers` exchanges the markers recorded for slot 0 and slot 1 before judging, as if the setup had swapped them. 4 checks fail (`assets/EDGE-018/control-swap/analyze.log`): the precondition marker check (the marker names the other slot), the precondition traffic check (the caller reads `marker-slot-0-...` from slot 0, not the swapped value), "slot 0 and slot 1 each read their own marker" (before `{"0": "marker-slot-1-bb69...", "1": "marker-slot-0-5bed..."}` against after `{"0": "marker-slot-0-5bed...", "1": "marker-slot-1-bb69..."}`), and the traffic-after check. This control changes the recorded data, not the cluster, and is labelled so.

## Not observed or not as asked

- The record says "3 VMs"; the fixture is 4 machines, and no worker-only or ingress-only restart was tried.
- The reservation: only CPU and memory fall at zero. Disk allocated stays 134,217,728 bytes for the two detached volumes. If "holds no reservation" is meant to include a volume's disk, the product does not do that, and it follows from keeping the volumes. The record does not say which; the numbers are above.
- `nca connections` is read as the calling app's declaration plus `apps.sources`; the CLI has no such command in 1.2.
- DNS was asked from inside the pod of the calling app (resolver 127.0.0.11); not from a pod of another machine than m1 and not from a host.
- The stop grace: the app has no SIGTERM handler, so the containers lasted the full 30 s `stop_timeout`; an app that exits at once was not measured. The 60 s bound was measured from the request, as the record words it ("within the 30 s stop grace plus 30 s").
- Exact numbers for `nca cluster resources` were taken with `reserved_cpu` 0.1 and 2 replicas; the `analyze.py` constants (100 millicores, 33,554,432 bytes per pod) belong to this setup.
- A pilot of the check against `nca-a725db55` (one deploy of `db` and `cl`, then `scale=0`, to see the output formats; it also showed the first marker command did not work in busybox: `date +%s%N` prints `%N`) preceded the run. It was on another binary and its data is not used. The run recorded here is the first full run of the final check on `nca-7b0a9d6d`; the control is its only other run.
- The `body` field of the route record in `checks.json` is empty because the parser splits on `\r\n\r\n` and the answer comes with `\n`; the `raw` field holds the full response, and the 503 checks use the status line only.

## Rerun

    export LIVE_PREFIX=nca-bl-edge018 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t14 NCA_BIN=~/nca123/rel/nca-7b0a9d6d
    ~/nca123/bin/live prepare && ~/nca123/bin/live enroll
    bash docs/testing/1.2.2-backlog/helpers/EDGE-018/run.sh OUT_DIR        # collect.py, then analyze.py
    # control: `live clean`, prepare and enroll again, then EDGE018_CONTROL=scale1 bash .../run.sh OUT_DIR2   (analyze.py exits 1)
    # offline control: gunzip -k assets/EDGE-018/product/raw.json.gz; python3 .../analyze.py <dir holding that raw.json> --swap-markers

Raw data and tables: `assets/EDGE-018/product/` (`raw.json.gz`, `checks.json`, `analyze.log`, `collect.log`, `uptime.txt`), `assets/EDGE-018/control-scale1/`, `assets/EDGE-018/control-swap/`. `raw.json.gz` holds every stage snapshot and the poll series (containers, pods, allocated, DNS, route per sample).

## Verdict

PASS. "Holds no reservation" is judged on the CPU and memory of the pods, which fell by exactly two pods' worth. The 128 MiB of disk that stays allocated belongs to the two local volumes, which the record requires to be kept. RES-301 of the same rubric defines allocated disk as "the declared size of every local volume stored there", so it stays allocated until the volumes are deleted.
