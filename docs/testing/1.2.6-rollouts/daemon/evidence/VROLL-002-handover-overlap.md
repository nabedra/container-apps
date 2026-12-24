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

## Corrected overlap run · PASS

On 2026-12-24 the check ran once with the same fixture at
[`deedcfd74b71`](https://github.com/nabedra/container-apps/commit/deedcfd74b7105aec67f71602f91d58890b7183f).
The [GitHub build](https://github.com/nabedra/container-apps/actions/runs/51586887040) checked out
[preview `0fd97afe0d76`](https://github.com/nabedra/container-apps/commit/0fd97afe0d76cec84b36d80cf70103fcea797f96).
Its daemon tree `2b8dced1fbc37e0dc6a4566c4b8cd60af1919f02` matched
[PR #804 head `6c7c8590dd5b`](https://github.com/nabedra/container-apps/commit/6c7c8590dd5b7fe8e8bf6ddc88ade1952a120bae).
The [executable artifact](https://github.com/nabedra/container-apps/actions/runs/51586887040/artifacts/17767994453)
reported `nca 1.2.6`, was 37,414,160 bytes, and had SHA-256
`14edcd0c2f597b45dbfd5dbf923322774ae84299efc06440ed4159ababeba0ec`.
The GitHub ZIP had SHA-256 `7f24ec42e25373e57fe70c6b0a10f5002c98461b5fd5c2475289e83f72e43ecf`.

The WSL Ubuntu fixture used three Docker controllers, one ingress on m1, and three pods per app version.
Host load was 1.21 at startup. In the 60-second baseline the reserves returned HTTP 200 to all
7,199 ordinary A requests (5,999 GET and 1,200 POST) and all 300 ordinary B requests (240 GET and 60 POST).

| Seconds after A's last candidate pod passed readiness | Observation |
| ---: | --- |
| 2.800–3.800 | A's candidate returned HTTP 200 to all 100 GET and 20 POST requests. |
| 4.000–6.009 | The driver requested `nca ingress --switch`. PID 639 served generation 1 while PID 1047 activated. B was deployed at 5.250. All three of its candidate pods were ready by 5.753, and the candidate answered an ingress GET with HTTP 200 at 6.009. |
| 9.001–9.004 | B's candidate received all twelve 1,024-byte prefixes. Generation 1 still served at 9.317 and at 11.763. |
| 10.750–12.250 | B's reserve returned HTTP 200 to all six ordinary GET and one POST requests. |
| 14.500–14.509 | The client sent the suffixes while the switch was still pending. All twelve HTTP 500 responses arrived before B's earliest original deadline at 15.746. Every token had one upstream start, prefix and rejection on one pod, with matching SHA-256 at client and pod for all 26,624 bytes. There were zero commits and zero replays. |
| 14.517–14.701 | The switch command returned 0. The serving generation advanced to 2 with the same successor PID 1047 active. |
| 16.118–21.118 | A's deployment was `ready` and its candidate answered all 500 GET and 100 POST requests with HTTP 200. |
| 17.502–77.502 | B's reserve returned HTTP 200 to all 240 GET and 60 POST requests. The same three reserve pods stayed running, with unchanged start times, zero restarts and zero lifecycle events in the observed trial and recovery. |

B's pod logs and client replies showed 12 rejected uploads and 12 ordinary candidate HTTP 200 replies
through the last held response. The probability of at least 12 failures in 24 requests at the 1% baseline
is about 2.42 × 10⁻¹⁸, below the frozen 1-in-100,000 threshold. B's deployment and app status were `failed`.
They and the single `app.degraded` event reported 12 of 24 requests failed with HTTP 500.

A read-only capture of the ordinary client logs covered the 73.502 seconds from the switch request
through B's recovery window. All 8,820 A replies (7,350 GET and 1,470 POST) and all 368 B replies
(294 GET and 74 POST) were HTTP 200, with zero missing or duplicate request IDs for either client.
The overlap runner exited 0 with all ten assertions passing. Its containers, volumes and network were removed.

To repeat the corrected run, use the fixture commit above, the verified binary and a fresh output directory.

```sh
binary=/absolute/path/to/VERIFIED_CORRECTED_NCA
bash docs/testing/1.2.6-rollouts/daemon/helpers/VROLL-002/handover/run.sh "$binary" .run/overlap-final-observed overlap
```

[Corrected verdict](assets/VROLL-002/handover/overlap-final-result.txt) ·
[Corrected observations](assets/VROLL-002/handover/overlap-final-observations.jsonl)
