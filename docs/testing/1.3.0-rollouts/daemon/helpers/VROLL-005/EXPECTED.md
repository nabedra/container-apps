# VROLL-005: what is observed, and what counts as true

The record is in [rollouts.csv](../../rubrics/rollouts.csv).

```bash
run.sh NCA OUT product        # every case. OUT: a new directory. Docker, about 30 minutes, load below 8
run.sh CONTROL OUT control    # (b), (e) and (i) with a build of control.patch, 5 minutes
python3 others.py OUT         # the control of the judge, on a finished run. run.sh does it too
```

It needs Linux or WSL with Docker, Python 3.11 or newer, `sudo` without a question, and the images `nca-live-machine:1`
(`scripts/live`), `python:3.11-slim-bookworm`, `registry:2.8.3` and `busybox:stable`.

| File | What it does |
| --- | --- |
| [run.sh](run.sh) | Three machines, all controllers, m1 and m2 the ingress |
| [driver.py](driver.py) | Every case is an app of its own. They run beside each other, at most 130 requests a second together, and the last ones wait for their turn. It judges nothing |
| [load.py](load.py) | The visitors. Each request has a number and is one line |
| [pod.py](pod.py) | The app, with one mode for each kind of version |
| [tap.py](tap.py) | The packets between ingress and pods during the whole run, read by [wire.py of VROLL-002](../../../../1.2.12-rollouts/daemon/helpers/VROLL-002/wire.py) |
| [judge.py](judge.py) | The verdict of each sentence, from the files of the run alone |
| [others.py](others.py) | The control of the judge: wrong numbers |

The API calls and what Docker and the pods say come from the
[driver of VROLL-002](../../../../1.2.6-rollouts/daemon/helpers/VROLL-002/driver.py). The control is the
[patch of VROLL-003](../../../../1.2.12-rollouts/daemon/helpers/VROLL-003/control.patch), unchanged.

## Who saw it

| Sentence | Seen by | PASS |
| --- | --- | --- |
| (1), (2) no failed request | Visitors | From the call of the bad deploy until the next good version has taken over. A request fails without a whole `200` from a version within 15 s |
| (3) the old containers | Docker | The same three containers run, with the same start and no restart, and Docker reported no end of one until the next deploy |
| (3) the 60 s | Visitors | Each answer to a request sent in the 60 s after the deploy first read as failed names the old version. In (d), in the 11 min after the call |
| (4) the end | NCA's word, the pods' clock | Deploy and status read `failed`. The time counts from the moment when the last pod passed its ready check, by the pod's own log, or from the call |
| (4) the reason | NCA's word | (a) the ready check or the connection, (b) and (l) the exit, (c) the image, (d) memory, (e) to (h) no answer, (i), (j) and (m) 500 |
| (4) of (d) | NCA's word | From 10 s after the call on, each look at the deploy (one every 0.5 s) says `pending` and names the memory, until 11 min after the call |
| (l), (m) the old version is back | Visitors | Every request sent later than 60 s after the first exit or the first 500, and until somebody else does something, is answered with 200 by the old version. That is at least a minute of requests |
| (l), (m) the file | The volume | The old version writes a random word into a file when it first starts. The same word is there before the deploy and once that version runs again |
| The image that does not exist | NCA's answer | The call gets a 4xx that names the image, and the app reads the same 5 s later |
| (5) the next good version | Visitors, Docker, NCA | The deploy is ready, no older container runs and every request sent from then on is answered by it. At most 5 min |
| (6) to (8) | The same | At most 60 s after the third pod is ready, by the last of these signs |

(l) and (m) have one pod, and what is said above about three containers is about one there.

One deploy that breaks a sentence makes it FAIL. PASS needs every deploy that the record asks for. If the load fell behind, a
packet was dropped or a deploy is missing, it is NOT OBSERVED.

## The minute before

The packets say what the ingress machines asked the old pods in the 60 s before each deploy, and when the answers came. A
deploy counts only if that minute was what its case asks for. Otherwise it is written down, named, and repeated.

| | Each ingress machine saw | How it is made |
| --- | --- | --- |
| (e) | Every answer within 1 s, no refused or lost connection | Nothing is made. If something was slow, the deploy waits until it is a minute old |
| (f) | One answer after 2 s, and nothing else | One visitor's request for it through each ingress machine, about 22 s before the deploy |
| (g) | One SYN answered with RST, and nothing else | The kernel of one old pod refuses the next connection from each address, as when nobody listens. The visitor's request goes to another pod |
| (h) | At least one answer after 4 s, nothing refused | The app waits 4 s in one answer of a hundred, by chance |

The app ends its connection after each answer, so a request to a pod opens a connection. One refused connection is one request.

## Readings, from before the first run that counts

- **Served for 60 s:** counted from the moment when the version before it was gone and it had answered for 5 s.
- **Without a bound:** `(n)` in the output is the good version at one request every 2 s, `(o)` are the good updates of an app with a
  `local` volume. The fourth of these has the image of 200 MB.
- **A good version in (h) and (6) is one that is slow like the one before it.** In (7) it answers 500 to one request in ten.
- **"Has broken every request that it got":** by the packets. The judge prints how many it got and how many broke.
- **(l) and (m), if the old version does not come back:** 5 min after the call the check stops watching. It asks for a `:rollback`
  first, and deploys the old version if that has not helped in 60 s. What came back so is no PASS. (5) comes after it.
- **(4) of (l):** the pod never gets ready, so its time counts from the call, as in (a) to (c).
- **(c):** the registry still names the image, so the call is taken. The file of its last layer is deleted in the registry.

## The controls

| Control | Has to fail |
| --- | --- |
| A build that stops the old containers with SIGKILL as soon as a container of the new version has started | (1) or (3) of (b), (e) and (i), with the old containers ended at most 2 s after that start |
| `others.py OUT` | Every number of the verdict gets a wrong value once, and its sentence is no longer PASS |

`others.py` does this twice. First with files as a program without the gaps would leave them: all 62 sentences are PASS there, so
the check can turn green. Then with the files of the run, for each sentence that is PASS in it.
