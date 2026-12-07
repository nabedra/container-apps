# PYCOR-011

## Code and performance review

- Verdict: UNVERIFIED
- Source: `handles.py#BlueprintCollection.history/diff/rollback`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: History pages Revision values. Diff finds the saved blueprint and requests a plan; rollback posts target revision and reads new revision. T8 and the focused hosted driver exercise the real operations. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: In the installed fleet, the first five revisions were observed in ascending order, rollback from 31 to 13 returned a new revision 32 and recovered the prior app environment marker, and an unknown revision raised NotFoundError. The current native diff wire fixture confirmed one GET. Exact whole-blueprint equality on rollback, both conditional-header wire assertions and the requested-revision mutation remain. [Installed fleet and wire](https://github.com/nabedra/container-apps/actions/runs/47740751649).
- Performance: Wire round trips for diff and rollback still unmeasured.
