# Two machines without a session when an app starts: 1.2.12 against 1.2.11

A measurement on 2026-12-29, 20:15 to 20:45 UTC. No record and no verdict. The fault, found
[after VSTEP-007](../rollouts/VSTEP-007.md#after-the-run): machines are WireGuard peers only while an app needs it. When an app
starts and none ran before, two machines can send each other their first message at the same moment. Then neither has a
session, and WireGuard tries again only after 5 s.

**Not decidable with these numbers whether 1.2.12 made it worse. Nothing says so:** the counts are as good as equal, and
1.2.11 has the fault too. A small difference would not show in so few starts.

| | 1.2.12 | 1.2.11 | |
| --- | --- | --- | --- |
| **One pod**, on m1, and m2 is asked: starts with a gap | **0 of 100** (95%: up to 3.7%) | **0 of 100** (up to 3.7%) | p = 1 |
| **Four pods**, on all machines: starts with a gap between m1 and m2 | **4 of 60** (2.6 to 15.9%) | **3 of 60** (1.7 to 13.7%) | p = 1 |
| How long those gaps were | 5.2, 5.3 and 10.6 s, and one that outlasted its app | 5.1 s, and two that outlasted their app | |
| One pod: what the visitors got from the moment the app was ready | 500 of 500 with 200, in 0.11 s at most | 500 of 500 with 200, in 0.06 s at most | |
| Four pods, in the starts with a gap | 65 of 65 with 200, 24 of them after 1 to 2 s | 53 of 53 with 200, 21 of them after 1 s | |
| **One pod, a gap of 4 to 5 s made by hand**, 4 starts each | **58 of 178 failed: 502 after 3 s.** First answer 4.2 to 4.7 s after the app was ready | **48 of 169 failed: 502 after 3 s.** First answer 3.7 to 4.4 s after it | |

So the gap harms a visitor when the only pod is on the other machine. That did not happen by itself in 200 starts: the
machine without the pod became a peer some 0.9 s after the other, so the messages did not cross. With pods on both, they
were 2 to 5 ms apart (median), and in all 7 gaps at most 1.2 ms.

## Conditions

- **Programs:** `nca 1.2.12` of `ffa9b08fa`, SHA-256 `67cc0ab08277a47509c333392b6ae950f4ef4e74b84affb6e064fec1a3831f69`, and the
  release build of 1.2.11, SHA-256 `ec294cb5c63893152e46e16b4df12dd4263a0c1080b3d10fac1f2f6fb8d02506`.
- **Both the same:** three Docker machines on one laptop, m1 and m2 ingress, m1 the leader. An app without a rollout. Before
  each start no app was there and m1 and m2 were no peers. The kinds of starts were mixed evenly.
- **The visitor** asked m2 every 0.1 s, from the moment the deployment was ready until 5 answers in a row were 200.
- **A gap by hand:** m1 dropped each handshake message for 4.5 s from the deploy on. Those starts are in no rate.

| Block | Version | Load before | Highest | Starts above 8, of 82 |
| --- | --- | --- | --- | --- |
| 1 | 1.2.12 | 4.0 | 8.2 | 1 |
| 2 | 1.2.11 | 6.1 | **15.5** | **33** |
| 3 | 1.2.12 | 4.8 | 7.2 | 0 |
| 4 | 1.2.11 | 5.1 | 8.8 | 11 |

Other work compiled on the laptop meanwhile, so 1.2.11 had more load ([laptop.tsv](assets/OVERLAY/laptop.tsv)).

## What to know before relying on it

- **The count was corrected after the run.** By the rule set before it, four pods gave 3 and 2 gaps. That rule missed an app
  that was gone before WireGuard tried again, once for each version. p is 1 either way.
- **The first messages were closer together on 1.2.12:** below 2 ms in 29 of 60 starts with four pods, against 14 of 60
  (p = 0.007, looked at only after the run). With a load below 6 it was 19 of 43 against 10 of 26 (p = 0.8), so the load
  explains it at least in part.
- [The first count](../rollouts/VSTEP-007.md#after-the-run), 8 of 119 against 1 of 153, had other conditions for each version
  and is not added to this one.
- `overlay.rs` and `wireguard.rs` are the same in both versions.
- **Not observed:** gaps between m3 and the others, real machines, and a real network, where messages travel longer and so
  can cross more easily.

**Raw:** [every start](assets/OVERLAY/table.tsv), [the messages of each gap](assets/OVERLAY/gaps.txt),
[all numbers](assets/OVERLAY/summary.txt), and [every request and message](assets/OVERLAY/raw.tar.xz).

## Again

```bash
cd docs/testing/1.2.12/daemon/helpers/recheck
python3 overlay.py NCA NCA_1.2.11 "$(mktemp -d)/run"     # 30 minutes, needs Docker
raw=$(mktemp -d) && tar xJf ../../evidence/recheck/assets/OVERLAY/raw.tar.xz -C "$raw" && python3 overlay.py - - "$raw" --read
```
