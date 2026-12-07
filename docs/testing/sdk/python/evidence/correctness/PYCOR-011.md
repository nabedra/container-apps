# PYCOR-011

## Code and performance review

- Verdict: PASS
- Source: `handles.py#BlueprintCollection.history/diff/rollback`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: History pages Revision values. Diff finds the saved blueprint and requests a plan; rollback posts target revision and reads new revision. T8 and the focused hosted driver exercise the real operations. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540). Both rollback If-Match variants sent one request, returned revision 23 for target 4, and native diff made one GET. Five WSL revisions 78 through 82 appeared in order. Rolling back to 79 returned 83 and the entire blueprint matched the earlier readback. A missing target returned NotFoundError. The rebuilt requested-revision mutant failed the return-value check. [Laptop wire cases](../laptop-2026-12-07/blueprint-wire-exact-observations.jsonl), [live rollback](../laptop-2026-12-07/blueprint-observations.jsonl), [mutant](../laptop-2026-12-07/control-rollback-requested-revision.txt).
- Outstanding: none
- Performance: Wire round trips for diff and rollback still unmeasured.
