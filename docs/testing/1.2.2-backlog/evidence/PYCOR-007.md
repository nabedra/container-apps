# PYCOR-007: specs are independent local values

Python SDK 1.2.2 (admin API v3), `sdk/python/src` of branch `bl/PYCOR-007` after merging `origin/backlog/1.2.2` (PR #134, commit `219aa023`), head `971d3a0c1253a197b3e6c82477d8550ac966b879` when the check ran. sha256 over the relative names and bytes of all `*.py` files of `sdk/python/src/nabedra_container_apps`: `63255f6f84ff5fac805ffe0d95825f668c7a23fb482a63c135ddee07717c7285`. Python 3.14.4, WSL Ubuntu, no cluster, no server. The helpers and this note changed no product file.

Reading table applied: `PodSpec`, `Handler`, `Connection`, `Cron` do not exist on 1.2.2 (fields are flat on `App` and `Job`; `connects_to`, `Job(on=...)`, `Job(schedule=...)` replace them); `PrivateImage`, `Login`, `MachineScale` and `aws.IAM` are in the class list of the brief. 14 classes, 80 constructor parameters. No number of the record changed.

Run: `bash docs/testing/1.2.2-backlog/helpers/PYCOR-007/run.sh` (once on this tree). Logs in `evidence/assets/PYCOR-007/`: `run.log`, `values.tsv`, `collections.tsv`, `defaults.txt`, `audit.txt`. The real run exits 1 (see "Observed false").

## What failed before the fix

On tree `b5d23a00...3543` (parent `6a6555e7`) one sentence was false: `Job(schedule="*/5 * * * *", timezone="Europe/Rome")` imported `zoneinfo` and read the tz database. `zone.py`, in a fresh process with an audit hook on `open`, counted: first Europe/Rome construction 6 open events (five `.pyc` files and `/usr/share/zoneinfo/Europe/Rome`), the same again 0, a new zone `Asia/Tokyo` 1, manual job 0, `0 3 * * *` with the default zone 0. The 13-class audit (D2) recorded those 6. After the fix (PR #134, cron checked in UTC only): the same five `zone.py` rows give 0, 0, 0, 0, 0, and D2 records 0 events over 1,730 constructions. The App audit was 0 events before and after. The pre-fix logs are in commit `daf21932`.

## Observations on the fixed tree

1. Equal, unequal, copy (`values.tsv`): 17 cases over the 14 classes. Equal arguments give equal instances with equal hashes, distinct objects. For all 80 constructor parameters an instance differing in that one parameter is unequal: 81 of 81. `copy.deepcopy(x) == x` and the pickle round trip are equal with the same type: 17 of 17, all 6 pickle protocols.
2. No Cluster: 0 `Cluster`, socket, SSL context, thread, lock or `Popen` objects reachable from the 17 instances (object-graph walk, not entering types, modules, functions).
3. Audit hook (`socket.*`, `open`, `subprocess.Popen`, `os.system`, `_thread.start_new_thread` and `_thread.start_joinable_thread`, which `Thread.start` emits on 3.13+): the every-field `App` built, `to_dict`, `from_dict`, compared, deep-copied and pickled 1,000 times (1,000 of 1,000 equal) plus 200 invalid constructions (200 of 200 `ValidationError`): 0 events, on cold caches. The other 13 classes, 1,730 constructions (130 of 130 invalid refused): 0 events. The hook is alive: probes gave `socket.*` 2, `open` 1, `Popen` 1, `os.system` 1, `start_new_thread` 1, `start_joinable_thread` 1.

## Observed false

4. Collections omitted (`collections.tsv`): 17 collection parameters, 2 instances with the parameter omitted, the first mutated, a third built after. 15 of 17 hold (tuples, read-only mappings, `None`; hidden storage of the 6 remaining mappings was also written; second and third equal the pre-mutation default and share nothing with the first). 2 of 17 fail: `App.labels` and `Job.labels`. `FAIL B App.labels: second equals default False, third equals default False, empty False, shares storage with the first True; accepted mutations ['update', 'setitem']`, same for `Job.labels`.
5. `__defaults__` scan (`defaults.txt`): 652 callables (215 public, 437 private), 3 dict defaults: `specs._Workload.__init__`, `specs.App.__init__` and `specs.Job.__init__` have `labels: Mapping[str, str] = {}`.

Origin: commit `219aa023` (the one that fixed the Job file access) also changed `labels: Mapping[str, str] | None = None` to `= {}` in those three signatures, replaced `labels = _check_labels(labels, "labels")` by a bare `_check_labels(labels, "labels")` call, and stores `labels=labels` instead of `MappingProxyType(<copy>)` (specs.py lines 1424, 1451, 1467, 1540, 1700). Smallest reproduction: `a = App("a", image="registry.example.com/a:1"); a.labels["x"] = "1"; App("b", image="registry.example.com/a:1").labels` gives `{'x': '1'}` (`a.labels is b.labels` is `True`; `Job` has its own shared dict).

## Negative control

The control of the earlier run could not be repeated on this tree: its patch (the same `labels` change as above) is already in the product, so `run.sh` stops with `AssertionError: ('labels: Mapping[str, str] | None = None,', 0)` and the second `check.py` in that log ran on the unpatched tree. `assets/PYCOR-007/control/` therefore holds the control of the pre-fix tree (commit `daf21932`, patched copy tree sha256 `bf411d68487512ba958519af1261b4ce9c613fa1d8ddb66f63dcd46c188294cc`): exit 1 with `FAIL B App.labels: second equals default False ...`, `FAIL B Job.labels ...` and `FAIL C defaults: ... App.__init__: dict {'zz': '1'}`. The product now fails the same checks the control failed, which shows they bite; but there is no passing product run of sections B and C to compare against on this tree.

## Not covered or different from the wording

- `App.command` and `Job.command` stay `None` when omitted, not an empty collection (nothing shared). `Autoscale.rules` omitted becomes `(Metric.cpu(target=70.0),)`, one default rule.
- `handlers` is `Job(on=...)` on 1.2.2 (`()` when omitted). `Webhook.events` and `PriceSheet.rules` are required.
- One Python version (3.14.4). The hook sees only operations that raise an audit event.
