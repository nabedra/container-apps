# VRLT-001 One machine serves and accepts changes

**Verdict: PASS.** Attempt 1, 2026-12-26. [Completed runner](https://github.com/nabedra/container-apps/actions/runs/51955826903).

Product and check commit `bca08aca0e4f384064b692ba3a15221f516e986f` (product base `c4f731583`).
Release binary `nca 1.2.9`, SHA-256 `f1f48ab06ec97b6d1875b0c966ada6ae8ceac64b0c750485e4279fe7ef0523eb`.

The runner used one disposable Linux systemd machine with its own Docker engine (outer kernel `7.0.0-1024-azure`, Docker `29.4.2`) and a fixture image registry. The app came from the existing SDK `App` API, serialized to the existing CLI deploy interface. HTTPS used a private test CA and verified the host name and chain.

| Pass criterion | Observation |
| --- | --- |
| Set up one Linux machine | `nca setup` exited 0 and the daemon was active. One machine, ID `0000000000000001`, at `172.31.183.11`. |
| Deploy one replica using a pinned image and HTTPS route | Deploy exited 0, one ready workload, generation 1, same digest `sha256:b7f3d86d6e84fc17718c48bcde1450807faa2d56704205c697b4bd5df7b9e29f`. The verified HTTPS request returned 200 and `version 1`. |
| Deploy a changed copy on the same host and verify the resulting version | Changed the app's `STAMP` environment value from 1 to 2 with the same digest and route. Deploy exited 0, one ready workload, generation 2, verified HTTPS 200 with `version 2`. |
| Controller, ingress and workload run on that host | Both generations reported the sole machine as the active controller, leader, voter with quorum and ingress enabled. `nca-ingress@1.service` was running and TCP 443 was listening locally. The inner Docker engine listed the `nca-single-main-0-g1` then `nca-single-main-0-g2` workload, with the ready pod assigned to that same machine ID. |
| Negative control: stop the sole host and observe lost service | Docker reported `running=false`, and the same HTTPS request returned code 000 with curl exit 28 (timeout). |

[Raw observations](assets/VRLT-001/observations.txt). All sentences were observed and no rerun was needed.

## Rerun

```bash
gh workflow run record.yml -f ref=<ref-with-check> -f record=VRLT-001 \
  -f 'command=bash docs/testing/1.2.9/daemon/helpers/VRLT-001/run.sh "$RECORD_OUT" daemon/target/release/nca'
```
