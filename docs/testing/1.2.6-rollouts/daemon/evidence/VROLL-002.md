# VROLL-002 — PARTIAL_PASS, 2026-12-24

One counted live run verified correction round 2 of 2. No further attempt remains.
The isolated [PR #804](https://github.com/nabedra/container-apps/pull/804) head `a36b9ea99` and release
base `54ee92f87` were tested in merge commit `ff1fd60929f83d86145d8def10083f9b9e8d429c`.
The daemon tree was `6d223c36345d350724f368eb1a83239715b597ca`. The timed `m7i.2xlarge` host
terminated after 37 minutes. The check ran for 2,144 seconds, including fixture setup. The product
judge reported **47 PASS, 0 FAIL, 2 NOT OBSERVED**. The negative control held.

## Six bad versions

| Case | (1) GET losses | (2) POST losses | (3) Old-version replies in 60 s | (5) App, deploy and event agreed | (7) Good version took over in |
|---|---:|---:|---|---|---:|
| (a) All 500 | 0 / 8,690 | 1 / 1,739 | PASS, 7,200 / 7,200 | 5 / 5, HTTP 500 | 12.3 s |
| (b) 30% 500 | 0 / 8,943 | 1 / 1,789 | PASS, 7,201 / 7,201 | 7 / 14, HTTP 500 | 12.8 s |
| (c) Closed connections | 0 / 8,744 | 1 / 1,749 | PASS, 7,200 / 7,200 | 5 / 5, connection closed without an answer | 12.8 s |
| (d) Container exit | 0 / 8,950 | 0 / 1,790 | PASS, 7,200 / 7,200 | Exit code 1, 2 / 144 requests failed | 12.8 s |
| (e) No answer | 0 / 9,043 | 6 / 1,808 | NOT OBSERVED, 7,200 / 7,200 old replies | 6 / 6, no answer within 3 s | 12.8 s |
| (f) Delayed 500 | 0 / 9,241 | 3 / 1,848 | PASS, 7,200 / 7,200 | 17 / 398, HTTP 500 | 12.8 s |

(4) All three old containers kept running in every case, with zero stops or restarts.
(5) Every bad deploy failed, and exactly one `app.degraded` event per generation agreed with the status
and deploy on the cause and counts. (6) Every declaration retained the bad version and mode. (7) Every
good recovery reached `ready`, served its own responses and left no other container running.

In (3)e, the first hanging GET was the only request in the prior-minute sample that exceeded 1 s.
Ingress 1 sent it 0.8 ms before the hanging pod logged receipt, so the frozen send-time selection
included it. The retry returned old version `gd` with 200 after 3.0025 s. The remaining 7,199 requests
all answered within 5 ms. The post-failure window had no late wrong-version headers. The prior-minute
requirement remains NOT OBSERVED.

## Other observations

- **(8) NOT OBSERVED.** All 20 versions took over in 11.9–12.8 s. The frozen window saw 2,335 visible
  500s in 40,119 requests (5.8%), outside the helper's 8–12% band. It saw 1,655/33,432 GET 500s
  (4.950%) and 680/6,687 POST 500s (10.169%). Retried GETs can reduce the client-visible 500 rate.
- **(9) PASS on both ingresses under both faults.** The elected m1 daemon was killed 60 ms after
  startup, stayed down 45.04 s, and m3 succeeded it. The last requests routed to the bad version
  came 0.34 and 0.32 s after the respective first 500s. The cut landed 68 ms after startup.
  Peer probes succeeded both ways before it and timed out both ways immediately after it and at the
  end. Inbound drops rose from 32 to 170 and outbound drops from 37 to 321. The last requests from both
  ingresses reached the bad pods 0.34 s after each first 500. The four observation windows returned
  3,600/3,600, 3,601/3,601, 3,600/3,600 and 3,600/3,600 replies from the old version.
- **(10) PASS.** The third deploy committed 42 ms after readiness and 10 ms after the first 500.
  All 2,755 requests after the commit answered from the old or third version. No old container stopped
  before the third version answered. The third deploy reached `ready`, and no container of (a) remained.
- **Comparison recorded.** In the 60 s from the start of deploy (a), using the same successful-response
  definition in both systems (HTTP 200 with a version), NCA lost 1 of 7,200 requests (0 GET, 1 POST).
  k3s v1.33.6+k3s1 lost 6,775 of 7,201 (5,646 GET, 1,129 POST). This sample starts earlier than
  criterion (3)'s recovery window and carries no pass threshold.
- **Negative control held.** With rejection disabled, (a) reached `ready` with all three pods and no
  rejection event. It failed (1) with 6,625/8,731 GET failures, (2) with 1,345/1,747 POST failures and
  (3) with 6,357/7,200 bad-version replies in the recovery window.

The separate handover risk in [PR #804](https://github.com/nabedra/container-apps/pull/804) came from
static review. A long upload can stall process handover on one ingress while later requests go to the
old version. The trial clock can keep advancing and miss a late failure of the new version. This
scenario was outside the counted run.

Reproduction command for this sample:

```sh
scripts/aws/check run VROLL-002 --ref ff1fd60929f83d86145d8def10083f9b9e8d429c
```

[Product results](assets/VROLL-002/product-result.txt) ·
[Control results](assets/VROLL-002/control-result.txt) ·
[Calculations from saved request traces](assets/VROLL-002/trace-calculations.json)
