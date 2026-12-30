# The check of VROLL-003

```sh
helpers/VROLL-003/run.sh NCA OUT              # three updates, 8 minutes. Exit 0: all five sentences are PASS
helpers/VROLL-003/run.sh CONTROL OUT --control # the same with a build of control.patch. Exit 0: it fails (1) as it has to
python3 helpers/VROLL-003/judge.py OUT        # judges a run again from its files
```

It needs Linux or WSL with Docker, Python 3.11 or newer, `sudo` without a question, and the images `nca-live-machine:1`
(`scripts/live`), `python:3.11-slim-bookworm`, `registry:2.8.3` and `busybox:stable`. Each update waits for a load below 8.

| File | What it does |
| --- | --- |
| [run.sh](run.sh) | Three machines, m1 and m2 the ingress. Two images, v1 and v2. Collects what Docker and the pods say, and cleans up |
| [drive.py](drive.py) | Puts v1 in place, starts the clients, updates to v2 20 s later and stops them 30 s after the end |
| [load.py](load.py) | One client for each ingress machine: 50 requests a second, each on a new connection, 2 s for all of it |
| [pod.py](pod.py) | The app. Writes a line for each request that reaches it, for its first passed ready check and for SIGTERM |
| [judge.py](judge.py) | The verdict of each sentence, from these files alone |

## How each sentence is seen

| Sentence | Who saw it | PASS |
| --- | --- | --- |
| (1) No request fails | Clients | Each of 6,000 or more got a whole `200` within 2 s, from a pod that Docker ran and with the version of that pod |
| (2) Both versions answer | Clients | At least one answer of each to a request sent between the update and the end of the rollout |
| (3) Only v2 afterwards | Clients | Every request of the last 25 s, and every one sent 5 s after the end or later, got v2 |
| (4) Not before the ready check | Pods | On each of the three new pods, the first visitor's request came after its first `200` to `/health?probe=ready` |
| (5) Not after SIGTERM | Pods and Docker | On each of the three old pods, the last visitor's request came before Docker's `kill` event with signal 15 |

- Every request has a name, so an answer is found again in the log of the pod that gave it. If one is missing there, (4) and (5)
  are NOT OBSERVED. The checks of NCA itself ask for `/health` and are not visitors.
- A pod takes connections at once and passes its ready check 3 s later. A request that came too early would be seen by the pod.
  An app that is ready the moment it listens could not show that.
- After SIGTERM a pod gives no answer any more, as a process that is gone, but listens for 1 s and then exits. A request that came
  too late would be seen too, although the ingress sends a failed `GET` again to another pod and the client would not notice.
- All of them are on one computer and read one clock.

## Readings, from before the first run that counts

- "During an update plus 30 s": the load starts 20 s before the update, as in the runs of COR-082. A rollout of 15 s plus 30 s alone
  gives 4,500 requests, not 6,000.
- "The end of the rollout": the program says when a deploy is `ready`, asked every 0.25 s. It ended after the last answer that did not
  say so, and (2) and (3) count from there.

## The control

[control.patch](control.patch) is for `v1.2.12`. As soon as the container of a new pod has started, the machine stops the old
containers of the app with SIGKILL. It waits for no ready check, no trial and no withdrawal from the ingress, and it does not start
them again.

```sh
git worktree add ../control v1.2.12 && cd ../control && git apply .../VROLL-003/control.patch
cd daemon && cargo build --release --locked --bin nca
```

`--control` prints for each old container Docker's signal, its time after the start of the replacement, the time since the last
visitor's request that the pod got, and the exit code. The control holds if (1) fails, and in the same run all three old
containers got signal 9 at most 1 s after that start and at most 0.5 s after a request.

It does not need the 3 s: in a rehearsal with `READY_AFTER=0` it failed 5 of 6,042 requests, and 276 of 6,370 with 3 s.

The patch of COR-082 has had no effect since 1.2.6. It lets the leader retire an old pod early, but a ready old pod now stays for the
trial: `retire_outdated` returns before the changed line, and the stop of the old pods comes from the verdict of the trial.
