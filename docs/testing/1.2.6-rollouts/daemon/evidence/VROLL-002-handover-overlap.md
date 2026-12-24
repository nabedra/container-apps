# VROLL-002 handover with overlapping app trials

The intermediate PR #804 build promoted a second app's trial after it received 12 genuine HTTP 500 responses during its original 10-second observation window. The healthy first app and the ingress switch both succeeded. This is supplementary evidence for [VROLL-002](VROLL-002.md).

## Intermediate control

The source was [f93c9cce6274](https://github.com/nabedra/container-apps/commit/f93c9cce6274f46e72f32cb572bb820b65d61e0f), daemon tree `02d83cd84adc37ce524831e41f239eb3de1df3a8`. The unmodified control binary reported `nca 1.2.6`, was 37,414,416 bytes, and had SHA-256 `55cebf938f94160e58b3477385d4f5e23e1b255f01a8de492ab49232edd71e2b`.

The WSL Ubuntu fixture ran three Docker controller machines, with ingress on m1 and three pods per app version. Host load was 0.19 at startup. App A received 100 GET and 20 POST requests per second. App B received four GET and one POST per second. Their reserves returned HTTP 200 on all 7,200 A requests and all 300 B requests in the 60-second baseline.

| Seconds after A's last candidate pod passed readiness | Observation |
| ---: | --- |
| 2.800–3.800 | A's candidate answered HTTP 200 to all 100 GET and 20 POST requests. |
| 4.000 | The driver requested `nca ingress --switch`. The incumbent PID was 637 and successor PID 1051 was activating. |
| 5.250–6.477 | The driver requested B's deployment. Its three candidate pods logged readiness by 6.401. B's candidate returned an ingress HTTP 200 at 6.477. |
| 9.001–9.003 | B's candidate received all twelve 1,024-byte prefixes. The incumbent still served at 9.167 and at 11.660. |
| 10.750–12.250 | B's reserve received all eight ordinary requests and answered HTTP 200 to each. |
| 13.024 | PID 1051 logged that ingress generation 2 had started. |
| 14.500–14.508 | The switch had returned when the client sent the suffixes. All twelve candidate 500s arrived before B's earliest original deadline at 16.391. Every token had one upstream start, prefix and rejection, and no commit or replay. The full-body SHA-256 matched at the pod and the client. |
| 15.699–20.699 | A's deploy was ready and its candidate answered HTTP 200 on all 500 GET and 100 POST requests. |
| 17.502–77.502 | B's candidate answered all 300 ordinary requests. All three of B's reserve containers stopped at about 23.9 seconds. B's deploy and app status read `ready` with zero degradation events. |

B logged 16 ordinary candidate replies through the last held response. Even treating all 16 as successes, the chance of at least 12 failures in 28 requests at a 1% baseline rate is about 2.62 × 10⁻¹⁷, below the frozen record's 1-in-100,000 threshold. The check exited 1 because B was promoted, its reserve pods stopped, and the reserve served none of the 60-second recovery responses.

The control ran once. To repeat it from the test checkout, use the same binary and a fresh output directory.

```sh
binary="$PWD/.run/overlap-control-f93c9cce6-nca"
out="$PWD/.run/overlap-control-f93c9cce6-20261224"
bash docs/testing/1.2.6-rollouts/daemon/helpers/VROLL-002/handover/run.sh "$binary" "$out" overlap
```

[Check procedure](../helpers/VROLL-002/handover/README.md) · [Control verdict](assets/VROLL-002/handover/overlap-control-result.txt) · [Control timeline](assets/VROLL-002/handover/overlap-control-timeline.jsonl)
