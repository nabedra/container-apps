# PYCOR-006

## Code and performance review

- Verdict: FAIL
- Source: `specs.py#_Validator.run/app and units.py#is_valid_name; daemon/src/state/blueprint.rs#valid_name`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The daemon name admission and SDK name rule now both reject non-DNS-safe names and oversized ordinals. SDK validators distinguish self-contained documents from partial changes that can reference existing resources. The 60-value scripted sender corpus covers names, units, numbers, enums and replica counts. A 60-document laptop run compared local construction and validation with the stock daemon HTTPS plan route. The local validator performed zero socket calls and the two surfaces disagreed on 15 documents. The daemon accepted several locally invalid values. The recorded cases pair each exact path and error message, including duration units, request units and probe values. [Case table](../laptop-2026-12-07/validation-observations.jsonl).
- Outstanding: Align live server validation with the supported SDK spec, verify five independent field diagnostics on a combined invalid blueprint and run the matched duplicate-name regression.
- Performance: Zero network effects of all 60 validation cases unmeasured.

## Beta blocker run (2026-12-07)

- Verdict: FAIL
- Tested commit: `bb/admission` 4978cd6.
- Driver: [pycor006.py](../../../daemon/helpers/../../sdk/python/helpers/correctness/PYCOR-006/pycor006.py) against the live fixture's plan route. [Rows](assets/PYCOR-006/live-compare.jsonl).
- 60-document corpus (20 valid, 40 one-defect): validate() and plan agree on all 60; 0 `socket.connect` or `getaddrinfo` events while validate() ran.
- An extra 25-document set of offline-checkable kinds (duplicate pod/app/volume/route/job names, missing mount volume, `depends_on` missing / self / cycle, route target missing / undeclared port / duplicate claim, cron missing job, connection ends, duplicate port, requests above limits, bounds): validate() and plan agree on all of them. Three differ: a never-occurring cron, an unknown time zone and an unknown field are accepted by validate() and refused by plan (outside the rule list of the rubric).
- FAIL: the message does not name the field path for every problem. Unit errors give `invalid volume size unit` or `invalid health interval unit` without any path, and the five-defect document raised only `invalid health interval unit` (1 problem, 0 of 5 paths); the daemon names all 4 it could parse.
- Missing: the negative control (removing the duplicate-pod check from validate()).

### Retest on beta/launch-blockers 71bfb9f (2026-12-07)

- Verdict: PARTIAL_PASS
- Live plan route: 60-document corpus 0 disagreements; the 25 extra documents (including unknown field, never-occurring cron, unknown zone) 0 disagreements; 0 socket events during validate(). The five-defect document now raises one error listing all 5 paths (`apps[0].volumes[0].size`, `...readiness.interval`, `...jobs[0].timeout`, `...crons[0].job`, `apps[1].pods[0].resources.cpu`). [rows](assets/PYCOR-006/retest-live-compare.jsonl)
- Missing: negative control (removing the duplicate-pod check from validate()).

## Final gap round (2026-12-07)

- Verdict: PASS
- Tested: `beta/launch-blockers` bbb164b (clone `bbt/gap-live`), debug build `cargo build --locked`; SDK from `sdk/python/src`. Host `uptime` at start: `19:13:00 up 1 day, 9:18, load average: 38.58, 15.62, 7.85`.
- Driver: [pycor006.py](../../helpers/correctness/PYCOR-006/pycor006.py) against the live plan route of cluster A, run once. 60-document corpus (20 valid, 40 one-defect) plus the 25 extra offline-checkable documents: `validate()` and `cluster.plan()` agree on all 85; 0 `socket.connect` or `getaddrinfo` events during the `validate()` calls; the five-defect document raises one error listing all 5 paths (`apps[0].volumes[0].size`, `apps[0].pods[0].readiness.interval`, `apps[0].jobs[0].timeout`, `apps[0].crons[0].job`, `apps[1].pods[0].resources.cpu`; the server names the 4 it can parse). [Rows](assets/PYCOR-006/final-gap-live-compare.jsonl).
- Negative control (copy of the SDK in a separate discarded worktree, duplicate-pod-name check removed from `specs.py`, `for entries in (volumes, routes, jobs, crons)`): same driver, 1 disagreement of 85, `B duplicate pod name` (the SDK accepts, the server answers `duplicate pod "fe" in app "web"`). [Rows](assets/PYCOR-006/final-gap-negative-control.jsonl).
