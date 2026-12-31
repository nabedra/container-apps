# Updates that fail

A bad update must not turn an app off. 1.2.6 gave a new version a trial beside the old one. Two gaps are left: a new version that hangs or never answers well, and an app whose disk can't take two versions at once. 1.3.1 closes both.

## What happens to visitors and owners

**An app that can run both versions at once**

- No answer for 3 seconds counts as a broken request, at both versions alike, in the minute before the trial and during it. The rule then compares the two.
- Where the old version was quick, such a request ends after 3 seconds, and a `GET` or `HEAD` goes to an old pod. Where it was not, the request goes on. Once the new version has failed, a waiting `GET` or `HEAD` goes to an old pod. No visitor's `GET` fails because of the trial.
- A version that has answered nothing well does not pass. If every request broke when the ten seconds end, the trial goes on until one is answered well or the rule stops it. After 10 minutes with broken answers only, the deploy has failed: `n of n requests failed`. With no request at all in ten seconds, it passes.
- Until its first good answer the new version gets a tenth of the requests, or one a second at each ingress machine if that is more, and never more than the part of its pods that is ready. A `GET` that breaks there is sent once more, to an old pod.

**An app with a `local` or `persistent` volume**

- Its disk takes one version at a time, so a short pause stays.
- The machine with the disk downloads the new image while the old pod serves. The old pod stops only when the image is there. An image that can't be pulled for 10 minutes fails the deploy, and the old pod never stopped.
- The old pod also goes on while the new version has no room: what is free once the old pod is gone, on the machine of a `local` volume or on any other for an external disk. The deploy waits, as it does for an app without a disk, and counts for machine scaling. If the room is lost in between, the new version has 10 minutes to find a place before the old one comes back.
- The old version always gets back in. What its pod reserved on its machine is kept for it until the new version has passed there, so no other pod, job or sandbox takes it. Its quotas count it for as long, so no other app of the group takes that part, and one that was set or lowered meanwhile does not keep it out. `:stop`, going to sleep and removing the app give the room free.
- The deploy has also failed when the new pod's container exits for the third time, is not ready 10 minutes after it was placed, or breaks requests in its first ten seconds. Those are judged by the same rule, against the old version's last minute. With one pod the new one gets all requests at once, and none is sent twice. With several, the others take the part of the old pods in a trial.
- After a failure the new pod stops, and the old version starts in the same slot, with the same disk and the variables, secrets, volumes and image login it had. Nobody has to do anything. Other pods are not touched: those that passed stay on the new version, and the app's status says how many pods run which version, and what failed.
- What was declared stays declared. The next deploy tries again. Stop and start, and `:restart`, bring back the version that worked last in each pod; only a deploy starts the declared one.
- A new value of a secret is a new version for the pods that read it, so it is tried and taken back in the same way.
- Once a pod has passed, a later crash is not the update's any more.
- The data stays as the new version left it. An old version may not be able to read it.

## Design: a slot with a disk has a version of its own

One new table, `disk_slot` (`daemon/src/state/disk_slots.rs`), with a row for each slot that has not passed the declared version yet:

`app, pod, ordinal, runs, phase, at, machine, since, fetched, message, renew, kept, kept_cpu, kept_memory, kept_max_cpu, kept_max_memory`

`runs` is the last version that worked in this slot. The row keeps what `runs` needs: its template, image, image digest, secrets, connections and volumes. Its image counts as in use on the machine of the slot for as long as the row is there, so going back never waits for a download. A slot without a row runs the declared version. `kept` is the machine that keeps the room of `runs` and how much that is, from the entry that stops its pod until the one that places it again. It counts as used on that machine, less what the slot's own pods have there, in the scheduler, in `Allocate`, for jobs and sandboxes and in what the API shows, and in the quotas of the app, there with its maximums and as one pod. The slot itself may use it, also where the machine has given more than it has.

| Phase | The slot belongs to | Ends with |
|---|---|---|
| `waits`: written by the deploy | `runs` | `DiskSlot::Fetch`, one slot at a time |
| `fetch`: the machine downloads | `runs` | `ReplaceSlot`, refused until that machine said that the image is there |
| `try`: the old pod stops, the new one starts | the declared version | `DiskSlot::Passed` deletes the row, or a failure |
| `back`: the new pod stops, `runs` starts | `runs` | the next deploy |

- **Commands.** New: `DiskSlot` with the steps `Fetch` and `Passed`. `SetRolloutState failed` also turns `try` into `back`. `Release`, `Allocate` and `ReplaceSlot` keep their form.
- **Download.** The machine finds the image in a new section of its view, asks for the login with the peer request it uses today, and reports the result as it reports a pod: `starting` when the image is there, `failed` with the reason when a try went wrong. It tries again every 30 seconds.
- **Another deploy** starts at `waits`. A slot without a pod or in which no version has worked, or an app that is stopped or asleep, starts at `try`: nothing serves that the download could protect. `runs` changes only when a version passes. `:rollback` is such a deploy.
- **A slot added by scaling** meanwhile gets a row with the `runs` of the others.
- **`:restart` after a failure** makes no new generation. `renew` is its entry, and each pod that was placed before it starts again.
- **A version that never worked** (no pod of it was ready for 10 seconds) is none to go back to. Its slot goes back to what the other slots run. When no slot has a version that worked, there is no row, as today.
- **Requests in the pause.** While a slot is in `try` or `back` and no pod of the app is ready, the ingress holds a request for up to 15 seconds, in the way of a sleeping app. The held ones then go to the pod a few at a time (`Past::line`), because a crowd that the pause made would break requests at a good version, and the trial would count them.

**One writer.** `Allocate` is refused while the slot has any pod, stopping ones and other versions included, that may mount a disk of the new one. A pod's row goes only when its machine confirms that the container is gone and the disk unmounted, when the machine is removed by force, or when a lost machine's disk was detached by force. A `local` volume binds the slot to its machine. An external disk is attached only after it was detached.

**Older versions in the cluster.** The deploy writes rows only when every machine runs 1.3.1 (committed versions, as 1.2.12 does for its rows). Without rows there is no new command, view section or report, and an update runs as in 1.3.0. From the first row on, no older machine can join.

| Lost | Leader | Machine with the disk |
|---|---|---|
| in `waits`, `fetch` | The next leader reads the phase. The download goes on | The old version stays the slot's. `local`: it waits for the machine. External: it starts where the disk goes, and the download begins there. Time away doesn't count |
| in `try` | The next leader goes on; the clock is in the pod's row | `local`: waits. External: the new version starts where the disk goes, then passes or fails there |
| in `back` | The same | `local`: the old version waits for the machine. External: the lost pod's row goes with the forced detach, then the old version starts elsewhere |

**A limit.** If the machine of an external disk is lost in `try`, the next machine downloads while nothing serves.

A restore from a backup turns every phase into `back`.
