# VROLL-002 ingress process handover

This supplementary check exercises a trial and an ingress process switch on the same host. The full VROLL-002 check runs separately. Use the Docker machine, registry and Python 3.11 images already cached for the rollout helper.

```sh
bash docs/testing/1.2.6-rollouts/daemon/helpers/VROLL-002/handover/run.sh BINARY EMPTY_OUTPUT_DIR control
bash docs/testing/1.2.6-rollouts/daemon/helpers/VROLL-002/handover/run.sh BINARY EMPTY_OUTPUT_DIR product
```

The fixture uses three disposable controller machines, one ingress, and three app pods. The load sends 100 GET and 20 POST requests per second to the ingress. Another ingress could reject the bad version independently and hide the race on the process being replaced.

Each trial starts after 65 seconds of stable traffic. The client sends the first 1,024 bytes of a single POST three seconds after the last candidate pod passed readiness. The candidate must log receipt of those bytes. The driver invokes the real `nca ingress --switch` command at four seconds and records the incumbent and successor process IDs while the client is still holding the remainder of the body. The late-failing candidate starts answering 500 to ordinary requests five seconds after each pod passed readiness. At 14 seconds the client sends the rest of the POST. The upload handler records each attempted write and each commit. It allows an open POST to finish during the app's configured stop timeout.

- Both modes require that the handover starts with the upload pending, that the successor takes over, and that one HTTP 200 confirms one complete commit with the expected SHA-256 and no replay.
- `control` runs the late-failing trial on the old PR candidate. A direct request must get an actual HTTP 500 from a candidate pod while ordinary traffic still goes to the reserve. The deploy must then reach `ready` and serve candidate 500s under sustained ingress load.
- `product` runs a healthy and a late-failing trial on the corrected candidate. The healthy deployment must reach `ready` and serve five seconds of sustained load. The late-failing deployment must sample actual 500s from ingress traffic while the upload is pending, end failed with HTTP 500 as the reason, and leave the three old containers running. The check must observe 60 seconds of old-version replies starting three seconds after the first observed candidate 500.

`result.txt` is the verdict. `handover.jsonl` captures the timed milestones and counts. `pods.jsonl` records the application observations. `events.jsonl` records container lifecycle events and `ingress.log` shows when systemd started each ingress process.

## A second trial starts during the switch

```sh
bash docs/testing/1.2.6-rollouts/daemon/helpers/VROLL-002/handover/run.sh BINARY EMPTY_OUTPUT_DIR overlap
```

This mode uses the same three controllers and single ingress with two apps, three pods per version, and a distinct Docker network. App A (`web.test`) gets 100 GET and 20 POST requests per second. App B (`writer.test`) gets four GET and one POST per second, keeping the successful sample small enough for a burst of 12 failures to exceed the frozen threshold. Both reserve versions must serve healthy traffic for 60 seconds before the trial.

The driver starts A's healthy trial and requests `nca ingress --switch` about 4 seconds after its last new pod passed readiness. It verifies the incumbent is still serving and the successor is activating, then deploys B at about 5.25 seconds. After a successful ingress response from B's candidate, the driver starts 12 POSTs around second 9 and verifies B's candidate received every prefix. At second 14.5 the client sends the rest of each body. This leaves time to respond within B's original 10-second window. The release time is fixed so the switch can still be pending on a corrected binary.

The same assertions run on the control and product binaries. Each token must have one upstream start, prefix, and rejection, with matching body and response digests and no replay or commit. The count of observed B candidate answers must put the rejection burst below the one-in-100,000 chance threshold at the 1% baseline rate. A must become ready and the successor must complete the switch. B must fail with one HTTP 500 degradation. Its three reserve pods must remain up and serve every reply for 60 seconds starting three seconds after the first rejection.
