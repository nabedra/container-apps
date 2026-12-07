# PYCOR-015

## Code and performance review

- Verdict: UNVERIFIED
- Source: `specs.py#Image.__init__/with_tag/with_digest and handles.py#ImageCollection.resolve/RegistryCollection.test`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Image helpers return new objects. Resolve sends an image reference and attaches the reported digest. Registry test is routed even though the daemon release disables it. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Run 30 reference cases, tag/digest comparison and scripted registry success/auth, then run drop-tag mutation.
- Performance: No separate performance obligation.
