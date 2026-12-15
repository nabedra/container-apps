# PYCOR-007: specs are independent local values

Python SDK 1.2.2 (admin API v3), `sdk/python/src` of branch `bl/PYCOR-007` with `origin/backlog/1.2.2` merged (PRs #134 and #135), commit `62d47b899746071e59fdc5b44ffb5a75a202b53f` when the check ran. sha256 over the relative names and bytes of all `*.py` files of `sdk/python/src/nabedra_container_apps`: `179808de8d7f53f39511820af2a11cc0c253199672596d842a0525f6b264be96`. Python 3.14.4, WSL Ubuntu, no cluster, no server. The helpers and this note changed no product file.

Reading table applied: `PodSpec`, `Handler`, `Connection`, `Cron` do not exist on 1.2.2 (fields are flat on `App` and `Job`; `connects_to`, `Job(on=...)`, `Job(schedule=...)` replace them); `PrivateImage`, `Login`, `MachineScale` and `aws.IAM` are in the class list of the brief. 14 classes, 80 constructor parameters. No number of the record changed.

Run: `bash docs/testing/1.2.2-backlog/helpers/PYCOR-007/run.sh`, once on this tree. Logs in `evidence/assets/PYCOR-007/`: `run.log`, `values.tsv`, `collections.tsv`, `defaults.txt`, `audit.txt`, and the same under `control/`.

## History of the record on this branch

The first run found that `Job(schedule="*/5 * * * *", timezone="Europe/Rome")` imported `zoneinfo` and read the tz database: 6 `open` events on the first construction, 1 for each further zone. PR #134 fixed that (the cron check is UTC only): the same rows of `zone.py` now give 0, 0, 0, 0, 0 and the 13-class audit 0 events. The fix of #134 also made `labels` a shared `{}` default on `App` and `Job`, which this check reported (`FAIL B App.labels`, 3 dict defaults); PR #135 gave every instance its own mapping again. The earlier logs are in commits `daf21932` and `cab8b1f9`.

## Observations on the final tree

1. Equal, unequal, copy (`values.tsv`): 17 cases over the 14 classes. Equal arguments give equal instances with equal hashes and distinct objects. For all 80 constructor parameters an instance differing in that one parameter is unequal: 81 of 81. `copy.deepcopy(x) == x` and the pickle round trip are equal with the same type: 17 of 17, on all 6 pickle protocols.
2. No Cluster: 0 `Cluster`, socket, SSL context, thread, lock or `Popen` objects are reachable from the 17 instances (object-graph walk, not entering types, modules or functions).
3. Collections omitted (`collections.tsv`): 17 collection parameters of `App`, `Job`, `Autoscale` and `Price`. For each, 2 instances omitted it, the first was mutated (public mutation refused 6 of 6 in every case; the hidden dict of the 8 read-only mappings was also written), and a third was built after. The second and the third equal the default taken before the mutation, share no object with the first and equal each other: 17 of 17.
4. Defaults scan (`defaults.txt`): 652 callables in 26 modules (215 public, 437 private): 0 list, dict or set defaults.
5. Audit hook (`socket.*`, `open`, `subprocess.Popen`, `os.system`, `_thread.start_new_thread`, and `_thread.start_joinable_thread`, which `Thread.start` emits on 3.13+): the every-field `App` built, `to_dict`, `from_dict`, compared, deep-copied and pickled 1,000 times (1,000 of 1,000 equal) plus 200 invalid constructions (200 of 200 `ValidationError`): 0 events, on cold caches. The other 13 classes, 1,730 constructions (130 of 130 invalid refused): 0 events. The hook is alive: probes gave `socket.*` 2, `open` 1, `Popen` 1, `os.system` 1, `start_new_thread` 1, `start_joinable_thread` 1. `zone.py` (one fresh process): manual job 0, `0 3 * * *` 0, `*/5 * * * *` with Europe/Rome 0 then 0, with Asia/Tokyo 0.

`check.py` ends `PASS: 0 failures`, exit 0.

## Negative control

`run.sh` copies the package (`cp -rL`, so the copy is real files) and patches the copy: `labels: Mapping[str, str] | None = None` becomes `= {}` in `_Workload`, `App` and `Job`, and the constructor stores the caller's object (validates, no copy, no `MappingProxyType`); the diff is at the top of `control/run.log`. The same `check.py` on the patched copy (tree sha256 `63255f6f84ff5fac805ffe0d95825f668c7a23fb482a63c135ddee07717c7285`) exits 1 with 5 failures: `FAIL B App.labels: second equals default False, third equals default False, empty False, shares storage with the first True; accepted mutations ['update', 'setitem']`, the same for `Job.labels`, and `FAIL C defaults: ... _Workload.__init__: dict {}`, `App.__init__: dict {'zz': '1'}`, `Job.__init__: dict {'zz': '1'}` (the mutation of the first instance shows in the default itself). Sections A and 5 still pass on the copy, so the control fails only the checks it should. These are the checks the real tree passes.

## Not covered or different from the wording

- The record says parameters that default to `None` "become fresh empty collections". `App.command` and `Job.command` stay `None` when omitted (`None` in `to_dict`), not an empty collection; nothing is shared. `Autoscale.rules` omitted becomes `(Metric.cpu(target=70.0),)`, one default rule, not an empty one; the second and third instance equal that default and share no object.
- `handlers` of the record is `Job(on=...)` on 1.2.2 (`()` when omitted, checked). `Webhook.events` and `PriceSheet.rules` are required, so they have no omitted case.
- One Python version (3.14.4). The hook sees only operations that raise an audit event; `open` events of the import machinery would count, and a process that had imported `zoneinfo` before would hide such imports.
