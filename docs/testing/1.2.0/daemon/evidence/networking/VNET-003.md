# VNET-003 ingress and release continuity

The local candidate was `f28603f8c986beddb718dd0e1f5e03803b69aea42438a9a90533cbee97ddde1a`. Ingress ran on m1 and m2. The app replicas could run on m1, m2, and m3. Both ingress listeners served all 200 path requests from the expected app and forwarded the original path. This included `/apix` going to the root app. All 20 connections to port 80 on m3 were refused, and a local listener inventory on m3 was empty for that port.

| Three-replica rollout | Requests at 50/s per ingress | Failures |
|---|---:|---:|
| 0 to 1 | 5,174 | 0 |
| 1 to 2 | 5,268 | 0 |
| 2 to 3 | 5,160 | 0 |

Both ingress listeners returned both releases in each trial. The maximum measured delay from a scheduled request to its send was 7.991 ms.

Slot 0 was withdrawn 11.255 s after the readiness fault. It kept the same start time and received zero requests among the 84 sent from 20 s after the readiness fault until the liveness fault was enabled. The separate liveness failure caused an observed restart after 50.667 s. The health phase served all 1,622 requests.

The always-unready revision 450 reached terminal failure after 600.812 s. The three release 3 backends handled all 6,030 requests during this phase. The live observer read revision 450 as the latest desired revision through terminal failure. When the fixture deliberately removed the API app and its healthy backends, both ingress listeners lost the API service and all 40 control requests failed the route check.

The failing declaration used the cached image and selected permanent HTTP 503 readiness through its release environment.

The original driver reached the terminal result and used an incorrect SDK field for its final history check. The independent observer read the correct field on the same live deployment and measured the removal control. The driver now uses the correct SDK field.

```bash
export PYTHONPATH=sdk/python/src PYTHONDONTWRITEBYTECODE=1
base=docs/testing/1.2.0/daemon
output="$base/evidence/networking/assets/VNET-003"
bash "$base/helpers/networking/prepare-image.sh"
python3 "$base/helpers/networking/VNET-003/live.py" "$output" | tee "$output/stages.jsonl"
python3 "$base/helpers/networking/VNET-003/compare.py" "$output"
```

- [Scenario trace](assets/VNET-003/stages.jsonl)
- [Requests, responses and backend identities](assets/VNET-003/requests.jsonl.gz)
- [Revision retention and removal observation](assets/VNET-003/retention-control-stages.jsonl)
- [Retained revision samples and control requests](assets/VNET-003/retention-control.jsonl.gz)
- [Request replay](assets/VNET-003/request-checks.json)
