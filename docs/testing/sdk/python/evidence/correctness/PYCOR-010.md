# PYCOR-010 apply returns the committed revision

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/correctness.csv)

## Code and performance review

- Verdict: PASS
- Source: `handles.py#BlueprintCollection.apply and status.py#Revision.from_dict`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Observed PUT to /v1/blueprint with If-Match and unchanged body. The returned SDK revision matched the fixture reply. Hosted driver verifies 20 increments, status and history against the live daemon. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540). The four scripted apply combinations recovered revision 17 and sent matching If-Match and prune values. In WSL the 20 live revisions advanced consecutively and agreed with status and history. The daemon committed a pod with a permanently failing readiness probe within 29 ms while its instance was Pending. The rebuilt stale-return wheel failed the revision-17 wire check. [Wire cases](../laptop-2026-12-07/blueprint-wire-exact-observations.jsonl), [live series](../laptop-2026-12-07/live-observations.jsonl), [unready timing](../laptop-2026-12-07/blueprint-observations.jsonl), [negative](../laptop-2026-12-07/control-apply-old-revision.txt).
- Outstanding: none
- Performance: 5 s bound on apply of a permanently unready pod unmeasured.
