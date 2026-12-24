# VING-002: PASS (2026-12-24)

Nothing a cluster does to itself loses a request.

**Read this first.** The run itself ended as `failed`. Every line of the product passed. What failed is a condition
the check puts on the control: its quiet cluster loses nothing. That line reads `NOT OBSERVED` because the mark
that ends the quiet phase was stamped about half a second late, so the first route change of (1) was counted as
quiet ([the flaw](#the-flaw-in-the-check)). The row asks that 1.2.5 fails (1), (3) or (5). It failed all three.

| | |
| --- | --- |
| Product | `71880554a` |
| Check | `5e6cf496a`, [helpers/VING-002](../../helpers/VING-002/EXPECTED.md) |
| Machine | AWS `m7i.2xlarge` (8 CPUs, 30 GB), Ubuntu 26.04, Linux 7.0.0-1021-aws. 3 cluster machines on it, 1 ingress |
| Negative control | release build of 1.2.5, `5deee38c`, same run |
| Attempts | 1 of 2 |

## Sentences

Load all the time: 500 requests a second on new connections and 500 on kept ones (HTTP/1.1, HTTP/1.1 over TLS,
HTTP/2), and 20 WebSockets. Full lines: [product](assets/VING-002/product-result.txt).

| Sentence | Done | Requests | Failed, refused, reset or cut | Echoes | Verdict |
| --- | --- | --- | --- | --- | --- |
| Harness on a quiet cluster | 240 s | 239,833 | 0 | 4,780 of 4,780 | PASS |
| (1) routes added and removed | 60 and 60 | 96,002 | 0 | 1,920 of 1,920 | PASS |
| (2) rollouts of the app under load | 10 | 161,000 | 0 | 3,220 of 3,220 | PASS |
| (3) certificate uploads | 10 | 43,000 | 0 | 860 of 860 | PASS |
| (4) 3 restarts, daemon down 60 s | 3 and 1 | 143,000 | 0 | 2,860 of 2,860 | PASS |
| (5) ingress replaced, 1.2.6 and 1.2.7 in turn | 4 | 104,999 | 0 | 2,100 of 2,100 | PASS |
| (1) to (5) together | | 548,001 | 0 | 10,960 of 10,960 | PASS |
| (6) `SIGKILL`: no new connection refused, answer within 2 s | 3 kills | | 0 refused; slowest answer on a new connection 655 ms | | PASS |

In (2) the WebSockets are on an app that is not rolled out.

## (6): what was lost with the killed process

62 requests and 413 kept connections. **Reading taken** (written in `EXPECTED.md` before the run): "a new
connection" is one made after the kill; one the killed process already had goes with it.

- 37 of the 62 requests were on kept connections, 25 on a connection opened for that request.
- All 25 were opened before the process died: the latest 20, 4 and 5 ms before the first loss of its kill. Their
  ages go up to 159 ms: the load keeps requests of 150 ms in flight.
- All losses of one kill ended within 4 ms of each other. The [journal](assets/VING-002/product-ingress-journal.txt)
  has the kills at the same seconds as the check's stamps.
- None of the 20 WebSockets was on a killed process, so (6) says nothing about WebSockets.

## Negative control

1.2.5, [full lines](assets/VING-002/control-result.txt). (2), (4) and (6) are not part of it.

| Sentence | Failed requests | Cut without notice | WebSocket events |
| --- | --- | --- | --- |
| (1) | 86 | 11,199 | 1,720 |
| (3) | 12 | 929 | 200 |
| (5) | 2,908 (2,906 refused) | 380 | 103 |

## The flaw in the check

The `date` of Ubuntu 26.04 (uutils 0.10.0) drops the leading zeros of `%3N`, so about 1 stamp in 10 is up to
0.9 s late ([shown on the laptop](assets/VING-002/date-3N.txt): 63 of 600).

- The control's mark for (1) says `...713626`. The first route change began at `...713551` by the driver's own clock
  (Python). The 93 cuts counted as quiet are all at `...713609`, and the control's load file has no event before
  them. So 1.2.5's quiet cluster lost nothing, and its (1) is 93 cuts more than printed.
- The product cannot be affected: its load file has no failed request, cut, WebSocket event or resend at all before
  the first kill, wherever the phase marks fall.
- After the run, `now` in `run.sh` was changed to read bash's own clock. It has not run on AWS since. The judge and
  its rules are unchanged, and the result files here are as the run wrote them.
- `now_ms` in `scripts/live/lib.sh` has the same flaw.

## Files

| | Product | Control |
| --- | --- | --- |
| Every lost request, cut and WebSocket event, and a count each second | [load](assets/VING-002/product-load.jsonl.gz) | [load](assets/VING-002/control-load.jsonl.gz) |
| What was done to the cluster, with its time | [actions](assets/VING-002/product-actions.jsonl.gz) | [actions](assets/VING-002/control-actions.jsonl.gz) |
| Phase marks | [phases](assets/VING-002/product-phases.jsonl) | [phases](assets/VING-002/control-phases.jsonl) |

## Run it again

`scripts/aws/check run VING-002 --ref <branch with the check>` (about 25 minutes).
