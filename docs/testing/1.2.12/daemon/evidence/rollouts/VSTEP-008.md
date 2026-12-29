# VSTEP-008 · PASS

First attempt, one run of 15 minutes, on `nca` 1.2.12 built from `ffa9b08fafbd8503a9463bea1ec1395dcbc9b2fd` of
`release/1.2.12`, SHA-256 `67cc0ab08277a47509c333392b6ae950f4ef4e74b84affb6e064fec1a3831f69`, with the
[check](../../helpers/VSTEP-008/check.py) of `f1e63c939`. The verdict rests on the four readings
[below](#how-it-was-read), agreed before the run. Read by the letter, (1) and (4) could be judged otherwise.

Three machines, each a container with its own systemd, daemon and Docker, on one laptop. All three are controllers,
m1 and m2 are ingress. One app with 4 pods, steps 5, 20 and 50 of 45 s, and 200 `GET` a second from 2,000 visitors
with a cookie jar, in turn over both ingress machines. Each part is a rollout of its own, on the same cluster. The
client that deployed was a process that ended after 0.18 to 0.23 s. [environment.txt](assets/VSTEP-008/environment.txt)
has versions, times and load.

| | What | Limit | Observed |
| --- | --- | --- | --- |
| 1 | Leader killed in each step, off for 20.0 s | 10 s into the step | **10.5 s** each time: m1, m2, m1. Another led after 2.8 to 3.4 s |
| 1 | Steps reached, skipped | every one, none | **5, 20, 50, 100**, each once |
| 1 | Committed share goes down | never | **never** |
| 1 | Later than undisturbed | at most 60 s | **0.44 s** (137.11 s and 136.67 s until everybody had it) |
| 2 | m1 cut off from both other controllers in the second step | 90 s | **90.3 s**, m2 led |
| 2 | Share meanwhile | stays at 20% | **20%** in all 801 answers of the API; visitors had 20.2% at m1 and 20.4% at m2 |
| 2 | Both ingress machines answer with both versions | all the time | **in each 10 s of the cut**, 18,054 requests, 0 failed |
| 2 | Deploy fails | no | **no**, it ended `ready` |
| 2 | Third step after the machine is back | within 30 s | **2.0 s** |
| 3 | Daemon restarted, then the ingress process replaced | in a step | **m1 in the second step, m2, which led, in the third** |
| 3 | Visitors who changed version in the step | 0 | **0 of 2,000**, twice |
| 3 | Requests counted for the new version go down | never | **never**, in 1,386 answers of the API |
| 4 | Failed in (1) to (3), of 114,692 requests | 0, apart from those in flight at a killed machine | **0**, and 85 at a killed machine |

`result.json`, `changes.json` (the committed events), `status.jsonl` and `by-second.tsv` of each part:
[undisturbed](assets/VSTEP-008/undisturbed), [(1)](assets/VSTEP-008/leaders), [(2)](assets/VSTEP-008/cut),
[(3)](assets/VSTEP-008/replaced), [control](assets/VSTEP-008/control).

## Negative control

The daemons of m2, which led, and m3 were stopped 10.1 s into the first step and started 60.0 s after its end. The
share stayed: visitors had 4.7% of the new version in each 10 s, and none of 26,247 requests failed. The API gives no
answer without a majority, so in that time only the visitors show the share. It moved to 20% **0.9 s** after the
daemons were back (limit 30 s).

## How it was read

1. **"The share never goes down"** is judged by what the cluster has committed: the `app.rollout` events and the
   status. What visitors really had did go down in (1). In the first step the only new pod was on the killed machine,
   and the new version answered **0%** of the requests for 22 s, until that machine was back. In the third step it was
   28% and 40% for two seconds. 150 visitors went back to the version before in that part. The
   [plan](../../../../../../plans/1.2.12/gradual-rollouts.md) says why: "Whoever gets no connection to the new version
   is served by the version before". By the share of the visitors this sentence does not hold.
2. **"In flight at a killed machine"** counts what was sent to that machine until the visitors left it, 0.3 to 0.4 s
   after it was dead, as behind a load balancer. Of the 85 requests 10 had begun before the machine was dead and
   **75 after**, the last one 0.28 s after. If only what was open at the kill is in flight, 75 requests failed. All 85
   went to the killed machine itself. At the other ingress machine none failed, and the slowest took 1.0 s.
3. **"Cut off from every controller":** all three machines are controllers, so m1 lost port 7400, TCP and UDP, to the
   two others. That is the API, the calls between machines and the membership. The network of the pods stayed.
4. **(3)** happened in two steps instead of one, so that both the ingress machine that leads and the other one had it.

## Seen besides

- In (1) the requests counted for the new version went down three times after a kill: 139 to 82, 3,052 to 2,944, and
  4,818 to 2,927, the last for 16 s. At the end the status said 8,253, and visitors had got 8,650 by then
  (9,013 and 9,110 undisturbed). The record asks for counts only in (3), so this decides nothing.
  [The API document](../../../../../api/v3.md) names it: a controller that started while an ingress machine was down,
  or together with it, does not know what that machine had counted.
- While the machine of the only new pod was dead, the status went on for 21 s with one ready pod and "5% of visitors
  have the new version". Visitors had 0%.
- The pods of a killed machine started again on it. None was placed elsewhere in the 20 s.

## Not observed

- Whether the counts can still go down after a restart in a rare case. The build of the tries, `ee663e560`, showed
  that in 5 of 9 rollouts, for 0.1 to 0.6 s where it was timed. Here it is one rollout with two restarts, read about
  8 times a second: a shorter dip, or a rarer one, would not be seen.
- `POST`, which is not sent a second time when a pod dies. HTTP/2 and TLS at the ingress.
- A machine that is lost for good, a killed machine that is no ingress, and a cut of the machine that leads
  (that held in a try with the older build).
- Real machines and a real network between them. Machines share one kernel, one disk and one clock here.

## Before the run

Ten tries with `ee663e560` and shorter steps, no attempts. They found the counts of (3) going down after a restart, since
fixed in #973. The check changed after them:

- It waits while an election has no leader yet, and gives rollouts numbers as names.
- A machine whose systemd ends at once is booted again. The laptop allows 128 inotify instances, which the containers
  of several testers used up. It did not happen in this run.
- The share of the visitors is listed and decides nothing (reading 1), and every request under way is listed.

Right before the run, under the same lock, a try of the undisturbed part with one step of 10 s showed that this build
starts. The check did not change after that.

## Again

```bash
python3 docs/testing/1.2.12/daemon/helpers/VSTEP-008/check.py NCA "$(mktemp -d)/run"
```

`NCA` is the program. It needs Docker, 16 minutes and a laptop with a load below 8.
