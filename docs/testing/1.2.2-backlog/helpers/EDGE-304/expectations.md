# EDGE-304: expectations, fixed before the first run

## How the record is read

- The record says "In-process cluster". It is run on a live cluster of four Docker machines with three controllers
  (m1, m2, m4) and one worker (m3), which is the stronger setting.
- `capacity_grace` is shortened by configuration to 10 s: `{"capacity_grace": {"secs": 10, "nanos": 0}}` in
  `/etc/nca/config.json` of every machine before `nca init`; the value committed in the cluster is read back.
- Each scenario is held for 150 s, which is 15 times the shortened grace (more than the five times the record asks, and
  the 150 s it names for the default grace).
- "Zero events" is zero `capacity.needed` events. Other events (pod, app, volume) happen in every scenario and are kept
  in the event log. An event is counted from the start of the scenario's setup to the end of its window.
- "A pod whose slot has a local persistent volume" is a `Volume` of type `local` (the table of the backlog ledger).
- "Volume handler" is a `Job(on=["volume.*"], infrastructure=True)` that exits 0 and answers nothing. The check answers,
  or does not answer, through `POST /v3/volumes/{request_id}:done|:failed` with the admin key. No table covers this.
- A volume pod can only be given a `volume.create` after it is placed (`daemon/src/volumes/mod.rs`, `plan`). So (d) and
  (e) are run twice, and both are reported under their sentence:
  - d1, e1: the pod is placed and waits (for the unanswered create; with the failed volume). Its size is more than half
    of a machine, so no machine has room for a second one.
  - d2, e2: the same pod, stopped, its machine's label removed (so no machine admits it) and started again: it has no
    machine, no machine has room for it, and it waits for the same unanswered create, or has the same failed volume.
  Record, PASS: "no machine has room for any of the pods except in (a)"; SPEC: "a pod waiting for a volume handler
  (create, attach or resize unanswered), and a pod whose volume failed" are not counted.
- "Disks in zones a and b" are persistent volumes whose create was answered `done` (the volume is then `available`), of
  pods first placed on a machine of that zone. Zones come from a fake instance metadata service (`metadata_url`): m1 and m3 `a`, m2 and m4 `b`.
- "An image whose pull fails (unauthorized)": a registry proxy on the cluster's network answers manifests and config
  blobs, so the deploy is accepted, and answers 401 to every layer blob of the repository `locked/`.
- Volume and pull-failure pods have `port=None`, `command sleep infinity` and `stop_timeout 1s`.
- A pod that "no machine has room for" asks for 40 to 44 GiB (machines have 3 GiB), each a different size, so that a
  payload says which pod was counted.
- Size M of the pods that must be placed and leave no room for a second one: 60 % of the smallest allocatable memory of
  the four machines, rounded down to 64 MiB.
- A `503` that names no leader is sent again for up to 30 s; every such retry is counted and reported.

## Expectations

Setup (required):
- S1: the committed `capacity_grace` is 10000 ms on each of the three controllers.
- S2: four machines `active`, zones a, b, a, b.

Each of a, b, c, d1, e1, d2, e2 (required):
- `<s>.state`: the state that defines the scenario holds at every sample of the window (samples every 10 s):
  - a: one pod with a machine, not ready, its message naming the refusal of the pull; the proxy log holds a 401.
  - b: the app is stopped, declares one replica of 41 GiB, and no pod is listed.
  - c: m3 is `unreachable`; the pod placed before the outage (c1) is `pending` on m3 with "unreachable" in its message;
    the slot that got its pod during the outage (c2) has a `pending` pod with no machine.
  - d1: one pod with a machine, `pending`, "volume.create sent"; its volume is `creating`.
  - e1: one pod with a machine, `pending`; its volume is `failed`.
  - d2: one pod with no machine, `pending`; its volume is `creating` (the create unanswered).
  - e2: one pod with no machine, `pending`; its volume is `failed`.
- `<s>.zero`: no `capacity.needed` event.
- `<s>.clean`: after the scenario no pod of it is left and the leader holds no open shortage episode, so that the next
  scenario cannot be masked by an episode of this one.

Recorded, not required: the number of shortage episodes the cluster opened during each window (`shortage_seq` of the
leader's state database): 0 means that nothing was counted at any time, not only that no event came.

f (required): three unfixable pods are pending (the c2 slot with its machine unreachable, a placed pod with an
unanswered create, a placed pod with a failed volume).
- `f.before`: no `capacity.needed` in the 30 s before the fixable pod is deployed.
- `f.one`: exactly one `capacity.needed` from the deploy of the fixable pod (0.375 CPU, 40 GiB) to the end of the window.
- `f.payload`: `pending_pods` 1; `requested` and `largest_pod` are 0.375 CPU, 40 GiB, disk 0; `required_zone` null.
- `f.moment` (this is (g)): `pending_since` lies between the send of that deploy (to the second) and 5 s after it, and
  the event is committed at least 10 s after the deploy.

h (required): pods of 42 GiB with a disk in zone a, 43 GiB with a disk in zone b and 44 GiB with no volume.
- `h.state`: the three pods have no machine; the disks are in zones a and b and their volumes wait for no handler.
- `h.three`: exactly three `capacity.needed`.
- `h.payload`: three different `shortage_id`; `required_zone` "a" on the 42 GiB one, "b" on the 43 GiB one, null on the
  44 GiB one; each `pending_pods` 1.

(g), first half: shown by `a.state` (the pod has a machine from the first sample) and `a.zero`.

## Guards (recorded, not part of the record)

- After a: the proxy lets the layers through, the app is restarted and its pod becomes ready (the image is good).
- After b: the app is started and one `capacity.needed` for 41 GiB follows (the zero of b was not for lack of a channel).

## Negative control

A build of `be1fcf99` whose `pending_pods` (`daemon/src/state/shortage.rs`) also counts every placed app pod that is not
ready (`count-every-pending-pod.patch`), run on scenario a only: `a.state` passes and `a.zero` fails.

## Second attempt (added before any run of it; nothing above is changed)

- Product: `dffcb3e0`, which leaves out of the pods that wait for room every pod whose volume has an unanswered create,
  attach or resize, or has failed. Such a pod's message, when it has no machine, also names the volume it waits for or
  says that the volume failed. A pod whose volume was never asked for still counts.
- The record's "no machine has room for any of the pods except in (a)" makes d2 and e2 the record's scenarios (d) and
  (e). d1 and e1, where the pod holds a machine, stay in the run with the same required checks.
- No line of `check.py`, `run.sh`, `up.sh`, `proxy.py` or `imds.py` changes. The checks that read a pod's message
  (`a.state`, c1 in `c.state`, `d1.state`, the placed create in f) read pods that hold a machine; the new text is added
  only for pods with no machine, and no check reads theirs. Every expectation above stands, including zero events in d2
  and e2.
- The negative control is the same patch, built on `dffcb3e0`, again on scenario a only.
