# VROLL-002 supplementary ingress handover check

The original PR candidate promoted a version that answered HTTP 500 while an ingress handover overlapped a slow write. The corrected build still needs the same check. This supplements the [frozen VROLL-002 record](VROLL-002.md) and its counted results.

## Original PR candidate

The WSL Ubuntu test used three isolated Docker machines as controllers, with ingress on m1 and three app pods. The load on m1 was 100 GET and 20 POST requests per second. One-minute host load was 0.20 at the start. The daemon came from [PR #804](https://github.com/nabedra/container-apps/pull/804) at merge commit `ff1fd60929f83d86145d8def10083f9b9e8d429c`, daemon tree `6d223c36345d350724f368eb1a83239715b597ca`. Its SHA-256 was `6d930dab41a34241325239878bee6654c920d1208c70136f01a16d3e241aeb51`. The local copy matched artifact `17761860339` from workflow run `51567471954`.

| Seconds after the last new pod passed readiness | Observation |
|---:|---|
| 3.004 | A candidate pod received the first 1,024 bytes of the POST. |
| 4.000 | The driver requested `nca ingress --switch`. |
| 4.645 | Ingress process 1, PID 641, still served. Process 2, PID 987, was activating. |
| 7.012 | A direct GET to a candidate pod returned HTTP 500. All 840 ingress replies between 5.5 and 12.5 seconds came from the old version with HTTP 200. |
| 13.029 | Process 2 started serving. The incumbent began finishing open connections. |
| 13.044 | A candidate pod first logged HTTP 500 for a request routed through ingress. |
| 13.127 | The controller began stopping the old pods. All three stopped. |
| 14.002 | The original connection returned HTTP 200. Across the old and new pods, the write started once and committed once. The committed 26,624 bytes and the client's response had the same expected SHA-256. |
| 14.189 | The deployment API read `ready`. No degradation event was emitted. |

Every request in the five-second sample after promotion returned candidate HTTP 500, 500 GET and 100 POST. Before deployment, all 7,200 requests in the 60-second baseline had returned HTTP 200 from the old version.

```sh
bash docs/testing/1.2.6-rollouts/daemon/helpers/VROLL-002/handover/run.sh OLD_BINARY EMPTY_OUTPUT_DIR control
```

[Check procedure](../helpers/VROLL-002/handover/README.md) · [Control verdict](assets/VROLL-002/handover/control-result.txt) · [Control timeline](assets/VROLL-002/handover/control-timeline.jsonl) · [Ingress process journal](assets/VROLL-002/handover/control-ingress.txt)

## Corrected PR candidate

**PASS for this supplementary check.** The healthy version took over during an ingress handover. The late-failing version produced HTTP 500 under real traffic during the handover and the rollout failed. Both uploads committed once.

The executable from [GitHub Actions run 51586887040](https://github.com/nabedra/container-apps/actions/runs/51586887040), [artifact 17767994453](https://github.com/nabedra/container-apps/actions/runs/51586887040/artifacts/17767994453), reported `nca 1.2.6`. The executable SHA-256 was `14edcd0c2f597b45dbfd5dbf923322774ae84299efc06440ed4159ababeba0ec`. The artifact archive SHA-256 was `7f24ec42e25373e57fe70c6b0a10f5002c98461b5fd5c2475289e83f72e43ecf`. The workflow checked out preview `0fd97afe0d76cec84b36d80cf70103fcea797f96`. Its daemon tree `2b8dced1fbc37e0dc6a4566c4b8cd60af1919f02` matched corrected PR commit `6c7c8590dd5b7fe8e8bf6ddc88ade1952a120bae`.

The check ran once on December 24, 2026, from 12:50:30 to 12:55:06 UTC, including teardown. It used the fixture from [test checkout `96988a1`](https://github.com/nabedra/container-apps/tree/96988a1f646d9e9372cb40852be41a89dc68ef97), which was also used for the original control. Three isolated Docker machines ran as controllers, with ingress on m1, three app pods, and 100 GET and 20 POST requests per second. One-minute host load was 0.16 at the start.

| Seconds after the last new pod passed readiness | Healthy trial | Late-failing trial |
|---|---|---|
| Candidate received the first 1,024 bytes | 3.001 | 3.001 |
| Driver requested `nca ingress --switch` | 4.000 | 4.000 |
| Incumbent still served, successor was activating | 4.880, PID 637 → 966 | 4.638, PID 966 → 1242 |
| Candidate first answered an ingress-routed request with HTTP 500 | — | 4.987 |
| Same successor began serving | 13.035, PID 966 | 13.028, PID 1242 |
| Candidate committed the complete upload | 14.001 | 14.001 |
| Client received HTTP 200 on the original connection | 14.002 | 14.002 |
| Deployment API returned its final state | 14.236, `ready` | 14.161, `failed` |

For each trial, the client opened one POST and the pods recorded one start and one commit. Each commit contained 26,624 bytes. The committed body and the client's response both matched SHA-256 `e6c62f300c10976e1f78a584c5f12eb89317234c0ba6563859d4c8bc763bf52f`.

The healthy version returned HTTP 200 to all 500 GET and 100 POST requests in the five-second sample after promotion. In the late trial, candidate pods recorded 10 GET and 2 POST responses with HTTP 500. The deployment and app API reported `the new version failed 12 of 393 requests (500), the version before keeps serving`, and exactly one `app.degraded` event carried the same message. The same three old containers kept running with no lifecycle events. From 7.987 to 67.987 seconds after the last new pod passed readiness, every reply came from the old version with HTTP 200, 6,000 GET and 1,200 POST.

The command below uses the same fixture when run from checkout `96988a1f646d9e9372cb40852be41a89dc68ef97` in an isolated tester clone.

```sh
bash docs/testing/1.2.6-rollouts/daemon/helpers/VROLL-002/handover/run.sh VERIFIED_BINARY EMPTY_OUTPUT_DIR product
```

[Product verdict](assets/VROLL-002/handover/product-result.txt) · [Product timeline](assets/VROLL-002/handover/product-timeline.jsonl) · [Ingress process journal](assets/VROLL-002/handover/product-ingress.txt)
