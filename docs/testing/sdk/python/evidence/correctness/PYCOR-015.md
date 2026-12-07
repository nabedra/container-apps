# PYCOR-015

## Code and performance review

- Verdict: PASS
- Source: `specs.py#Image.__init__/with_tag/with_digest and handles.py#ImageCollection.resolve/RegistryCollection.test`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The real HTTPS witness at 0118c99 passed 30 image references, checking parsed host/repo/tag/digest, byte-stable str, and that with_tag/with_digest left the original unchanged. Resolve returned reg:5000/app:v1@D and registries.test matched both success and AuthenticationError. The temporary drop-tag mutation failed 21 assertions including resolve. The same positive and negative checks passed at f69d662. [Wire and negative-control job](https://github.com/nabedra/container-apps/actions/runs/47721439398/job/146309769816), [repeat](https://github.com/nabedra/container-apps/actions/runs/47722653977/job/146313647332).
- Outstanding: none
- Performance: No separate performance obligation.
