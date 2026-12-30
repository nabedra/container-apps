# VROLL-002: what is observed, and what counts as true

The record is in [rollouts.csv](../../../../1.2.6-rollouts/daemon/rubrics/rollouts.csv) and stays as it is. So does its check of
1.2.6, with one exception: the numbers in sentence (5). `driver.py` and `judge.py` here load
[the ones of 1.2.6](../../../../1.2.6-rollouts/daemon/helpers/VROLL-002/EXPECTED.md) and replace only that. Since the run on 1.2.12 there is a
second one: [a good version that is stopped](#a-good-version-that-is-stopped-in-8).

```bash
run.sh NCA OUT product        # NCA: the program. OUT: a new directory. Docker, 35 minutes, load below 8
run.sh CONTROL OUT control    # CONTROL: the same source with control.patch
python3 judge.py OUT others   # the control of (5), on a finished run
```

## The numbers in (5): "how many of how many requests broke"

| | Before | After | Why |
| --- | --- | --- | --- |
| Where the truth comes from | The requests that the pods wrote down | The packets on the wire of each ingress machine | A pod cannot write down a request that never reached it |
| Requests that found no pod | Up to 3 were allowed, unseen | Each is seen: a SYN with RST as the answer, or with none for 1 s | 3 was a guess from another machine. Here it was 6, and the program was right |
| When the numbers have to be true | At any time | At the moment of the message, less what a machine had not said yet | The old rule took any smaller number too, such as 3 of 20 when 7 of 20 broke |
| The kind of failure in (d) | Only "exited with code" | Also "no connection" or "connection closed", if the wire shows it | The record has two rules, and either can come first: 3 broken requests that chance does not explain, or the exit |

## What the wire shows

`tcpdump` runs in the network namespace of all three machines from before a bad version is deployed until 6 s after its
verdict. An `nft` set in each machine notes the connections that the user of the ingress opens, because the daemon's own ready
checks go to the same port. A pod's address belongs to the version that the pod names in its answers. No log and no counter of
NCA is read. The kernel must not have dropped a packet, and each request that a pod wrote down has to be on the wire too.
Otherwise (5) is NOT OBSERVED.

| A request is over | Broke |
| --- | --- |
| when the head of its answer arrives | if it is 500 to 599 |
| when the pod ends the connection without an answer | yes |
| when RST answers the SYN | yes |
| 1 s after a SYN without an answer, when the ingress gives up | yes |
| 3 s after it was sent, without an answer | yes |

A request that is not over is in neither number.

## What may be missing in the message

The message adds up what two machines said, and each said what was over when it spoke. `judge.py` looks for a moment for each
machine at which its requests, in the order in which they ended, add up to both numbers. No number of requests is
allowed on top. How far back the moments may lie:

| | At most | Reason | Needed in 22 tries on 1.2.12, at loads of 1 to 12 |
| --- | --- | --- | --- |
| A request that broke | 0.35 s | A machine waits 0.03 s for more of them and 0.25 s between two reports. 0.07 s are for the way to the leader and for its message | 0.195 s |
| Any other request | 1.35 s | It is no news, and a machine without news speaks each second | 0.345 s |

After an exit the program waits 0.5 s before it writes the message. So in the six tries of (d) that ended by the exit, all that it
counts was over 0.5 s before, and one pair of numbers was right and no other. In (f) requests break until the last moment, and
several hundred pairs are possible. The judge prints how many there are.

At one machine at least 3 requests broke, unless the pod exited: each machine judges for itself, and 3 is the number in the
record. A request counts between its last packet and the answer at the visitor, which the load measures for each request: at
most 15 ms apart. The time of the message is the one of its event. A look at the deploy each 0.05 s has to confirm it: the
event may not be later than the first look that says "failed", nor more than 1 s earlier than the last look that does not, or (5)
is NOT OBSERVED. The program stamps an event before it writes it to disk. That took 0.002 s in the tries and once, on a busy
disk, 0.3 s. A stamp that is too early can only make (5) stricter.

## It needs a calm computer

(1) to (3) of (d) are judged only if Docker reports the exit 3 to 4 s after the pod was ready, as in 1.2.6. At a load of 10 it
reported later, and they were NOT OBSERVED. The rule about 3 broken requests then ended the trial first.

## The controls

| Control | Has to fail |
| --- | --- |
| `control.patch`: neither answers nor an exit end a trial | (1), (2) and (3) of (a) |
| `judge.py OUT others`: the finished run once more, with other numbers in the deploy, the status and the event: one more broken or one more asked than the wire has, 3 more broken, 12 more asked, none broken, all twice, and in (d) the broken ones not among the asked | (5) of every case |

The last one is for (d) only. (a), (b), (c) and (e) ask 5 to 10 times in all. There "3 of 6" can have been true a second before
"3 of 9", when one machine last spoke then, and so it is no wrong number.

## A good version that is stopped, in (8)

Changed on 2026-12-30, after [the run on 1.2.12](../../evidence/VROLL-002.md). Its output stays as it was.

| Before | After | Why |
| --- | --- | --- |
| NOT OBSERVED, because the version has no answers to compare with those of the next one | FAIL, with its name | The record asks for 20 of 20. The deploy was seen to fail, so nothing is missing |

## How long the capture goes on, in (5)

Changed on 2026-12-30, after [the first run on 1.3.0](../../evidence/VROLL-002-1.3.0.md). Its output stays as it was.

| Before | After | Why |
| --- | --- | --- |
| 3.5 s after the verdict | 6 s | A request without an answer is over 3 s after it was sent, and the packets of one machine ended after 2.6 s. A request sent 0.2 s before the message had no end, so (5) of (e) was NOT OBSERVED |

The capture runs beside the case, which measures 60 s after the verdict. The judge and its limits are the same.

## Everything else

(1) to (4) and (6) to (10), k3s and their readings are in the
[EXPECTED of 1.2.6](../../../../1.2.6-rollouts/daemon/helpers/VROLL-002/EXPECTED.md). `run.sh` differs in this: it takes images that are
here instead of pulling them, waits for a load below 8, and uses names of its own.
