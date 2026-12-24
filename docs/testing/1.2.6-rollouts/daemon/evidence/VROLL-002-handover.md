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
