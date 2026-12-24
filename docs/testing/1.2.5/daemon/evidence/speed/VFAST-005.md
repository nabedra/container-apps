# VFAST-005: a ready pod gets traffic at once, on every machine

First check of the record, on the commit that ships. Tester: Sonnet 5.6. No verdict here.

## Reading

The record says "from the arrival of its not-ready event". The API has no event of a pod that only stops being
ready (`pod.failed` is for a container that fails; `docs/api/v2.md` 12.2). A failing readiness check commits
`app.degraded` and nothing else, so **`app.degraded` of the app was taken as the not-ready event** (fixed in
[EXPECTED.md](../../helpers/VFAST-005/EXPECTED.md) before the first run, with the other readings).

## What ran

| Run | What | Commit | Binary | Result |
|---|---|---|---|---|
| [51278315809](https://github.com/nabedra/container-apps/actions/runs/51278315809) | both parts | `0a847a4e` (no file outside `docs/` differs from `982a4fc9`) | `nca 1.2.5`, 38,835,608 bytes, SHA-256 `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd` (the shipping binary's) | recorded |
| [51281157355](https://github.com/nabedra/container-apps/actions/runs/51281157355) | control, part 1 | `release/1.2.4` at `573ac3c5` | `nca 1.2.4`, 43,987,280 bytes, SHA-256 `9bb602195590ed3f94b77c8f4279712ebd62ba95856634c120a6da0b72094c8d` | recorded |
| [51274919328](https://github.com/nabedra/container-apps/actions/runs/51274919328) | check | `2ca46d92` | the shipping binary | harness fault, nothing measured |
| [51274984877](https://github.com/nabedra/container-apps/actions/runs/51274984877) | control | `2ca46d92` | 1.2.4 | harness fault, nothing measured |

GitHub runners: Ubuntu 26.04.1, kernel `7.0.0-1021-aws`, 4 CPUs, 15,700 MiB, Docker 29.4.2. Cluster: the
shared fixture, 3 machine containers (systemd, own Docker), all controllers, m1 from `nca setup` (1.2.4:
`nca install` and `nca init`), leader m1 at the start and the end. `FORWARD` was `DROP` on all three.

## Sentence by sentence

**"Live cluster of 3 Docker machines, release build, 1-minute load below 8 at the start, ingress on machine 1
only."** Observed true. Load at the start of part 1 0.93 (`07:51:01 up 10 min, load average: 0.93, 0.91, 0.56`),
of part 2 0.86 (`07:52:18`); at the end of part 2 0.32 (`08:02:23`). `ingress` was true on m1 alone and only m1
ran `nca-caddy` and `nca-caddy-dns`. The three machines are containers on one virtual machine.

**"40 repetitions: an app with a route whose only pod runs on machine 2 or 3 is deployed; from the arrival of
its Ready event a client asks the ingress every 10 ms until the first 200. The nearest-rank p95 is at most
0.3 s."** Observed true.

| Ready event to first `200`, ms | min | p50 | p95 | max |
|---|---|---|---|---|
| 1.2.5 (40) | 20.8 | 50.3 | **72.2** | 108.2 |

- 0 of 40 over 300 ms; 40 of 40 answered with their own app's body; no repetition without a `200`.
- All 220 requests sent in the part were answered `200`: those sent before the ingress had the pod were held,
  none got `404` or `503`.
- All 40 pods ran on m2. None ran on m3 in this part ("on machine 2 or 3" holds; m3 to m1 was seen in part 2
  only).
- Not judged: deploy call to `pod.ready` 94.0 / 98.9 / 105.1 / 244.0 ms (min / p50 / p95 / max).

**"Then 20 repetitions on an app with 2 pods, one of which starts to fail its health check: from the arrival of
its not-ready event, the last request it receives comes at most 0.3 s later in 19 of 20."** Observed true: 20
of 20.

| `app.degraded` to the failing pod's last request, ms | min | p50 | p95 | max |
|---|---|---|---|---|
| 1.2.5 (20) | 4.2 | 69.7 | **113.8** | 147.2 |

- The two pods (one on m2, one on m3) were made to fail in turn, 10 times each. In all 20 the last request
  came after the event (none before it), and none later than 147.2 ms after it.
- Each failing pod had received 100 or 101 requests in the 2 s before it was made to fail.
- All 43,798 requests of the part were answered `200`. Neither pod was restarted (start time and restart
  count the same at the end as at the start).
- `app.degraded` came 12.7 to 15.0 s after the file was made (three failed checks, 5 s apart), once per
  repetition, with the message `1 of 2 pods ready; pod vf2:0:...: container running: readiness check failing`.
- Not judged: the third failed probe to the event 2.9 to 4.9 ms; the third failed probe to the pod's last
  request 7.7 to 151.1 ms.
- Clock: all 43,798 receipts the pods logged lie between the client's send and its read of the answer.

**"Report minimum, p50, p95 and maximum."** Above.

**"Control: the release build of `release/1.2.4` at `573ac3c5` reports a p95 above 0.3 s in the first part."**
Observed true.

| Ready event to first `200`, ms | min | p50 | p95 | max |
|---|---|---|---|---|
| 1.2.4 (40) | 181.9 | 462.0 | **482.2** | 792.2 |

27 of 40 over 300 ms; none without a `200`. Before the first `200`: 1,505 answers `404` and 79 `503`. All 40 pods
on m2. Load 2.99 at the start (`08:11:52 up 16 min, load average: 2.99, 2.61, 1.37`; the control's build had
just ended), 0.82 at the end (`08:13:56`).

## Product

No defect seen against this record. No `WARN` or `ERROR` line in the three daemons' journals of the 1.2.5 run.
A note on the interface, not a failed sentence: a watcher or webhook has no event for one pod that stops being
ready. It gets `app.degraded` once until the next `app.ready` (`daemon/src/state/lifecycle.rs`, `observe_app`),
so a second pod of the same app going unready sends nothing (read in the code, not tried).

## Harness faults and dispatches

4 of 5 dispatches used. The first two ended during bring-up: `run.sh` invited the controllers with `--label`,
which the product refuses (`--label is only for --role worker`). Fixed in `0a847a4e`: join, then
`nca machine label`. No measurement had been taken, and no expectation or bound changed.

Changes to what the runner and the control need: `/mnt/c` made and `bc` installed for the fixture; for 1.2.4
only, the host's AppArmor profile of `wg` removed (1.2.4 hands `wg` the path of its key file, which Ubuntu
26.04 forbids; `scripts/run/host.sh` does the same for such a product). The 1.2.5 run kept the profile.

## Not covered

Machines on separate hosts or a real network between them (the three share one kernel); a pod on the ingress
machine itself; m3 as the only pod's machine; more than one ingress; a pod that stops being ready by failing its
liveness check, by exiting or by losing its machine; HTTPS routes; part 2 on 1.2.4; load on the cluster beyond
the check's own 100 requests a second.

## Run it again

```bash
H=docs/testing/1.2.5/daemon/helpers/VFAST-005
for mode in check control; do
  gh workflow run record.yml --ref final/VFAST-005 -f record=VFAST-005 -f ref=final/VFAST-005 \
    -f command="bash $H/run.sh $mode \"\$RECORD_OUT\""
done
```

Raw results: [assets/VFAST-005/final/](assets/VFAST-005/final/) (`part1.json.gz` and `part2.json.gz` hold every
sample and request; `pod-vf2-main-*.log.gz` what each pod received).
