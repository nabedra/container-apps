# PERF-010 — SDK apply round trip from a laptop

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Server apply reaches the same blueprint commit through a plain-member relay. SDK `cluster.py` builds and sends the wire document. [api/client.rs](../../../../../daemon/src/api/client.rs)
- Verification: Hosted live SDK passed its end-to-end operations. Benchmark prescribes a specific native laptop client; remote runs exercise a substitute client only. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: Warm SDK p50 ≤40 ms/p99 ≤80 ms, first apply ≤300 ms.
- The hosted workflow checked 20 warm-ups, 300 timed alternating applies and ten fresh processes with every returned revision previous+1. The 10-app payload was 20,474 serialized bytes. CPython 3.13.5 was recorded on Linux x86_64 with nca 1.0.0. Four machines through the standby measured 8.384042/25.787253 ms warm p50/p99 and 25.554853 ms cold max. Six machines through the plain endpoint measured 12.239303/28.040875 ms and 35.331247 ms. [Four nodes](https://github.com/nabedra/container-apps/actions/runs/47734826120/job/146352317457) · [Six nodes](https://github.com/nabedra/container-apps/actions/runs/47734826120/job/146352317392)
- Outstanding: Complete the native 20 warm-up, 300 timed and ten fresh-process applies through the four-machine fleet. The native preflight below stopped at TLS before the workload began.

## Native laptop preflight

The December 7 laptop fixture used the release binary built from `773aa1b6068120b966e78ffa87f97745f909cc19` plus six commit-driven dispatch runtime files (`b07d01847a3d7997d8404a22a2cb138c7156f84190c94a73c30b593cf178b410`). Each live machine had a four-CPU quota and exactly 4 GiB memory. The stock voter task filled both standby slots during enrollment. After the sixth node became reachable, it was cordoned while plain, and the two standbys left through the normal CLI. Both standby containers were stopped after their machine rows disappeared. The resulting list had four enrolled reachable machines, three active voters and the cordoned plain member. The member's Unix status reported `voter=false`. Cordon blocks placement and standby selection, while the proof of reachability used the ordinary HTTPS endpoint. [Provisioning, machine roles and verified WSL TLS](assets/PERF-010/laptop-topology.txt) · [Runtime sources](../shared/laptop-review-results/runtime-inputs.json)

On Windows 11 the pinned native CPython 3.13.5 read the fixture CA and reached the public endpoint. The leaf delivered to that process was issued by Avast Web/Mail Shield's Untrusted Root. WSL curl to the same address received the enrolled daemon certificate and completed CA verification. Native `Cluster.connect` rejected the issuer in 0.150 s for the logged preflight including certificate inspection. The latency series had zero samples. [Native TLS preflight](assets/PERF-010/windows-tls-preflight.txt)
