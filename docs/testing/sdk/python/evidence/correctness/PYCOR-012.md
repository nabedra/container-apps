# PYCOR-012

## Code and performance review

- Verdict: FAIL
- Source: `cluster.py#Cluster.__init__ and handles.py#RegistryCollection.test/CellHandle.drain; daemon/src/api/admin.rs#top_action`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The source plan lists six features that may be cut and requires an explicit Not shipped section if any are removed. Merged PR 1 describes unsupported portions of registry, cell and role features but lists no authoritative release cuts. No GitHub releases or local version tags were returned. The SDK still exposes cells.drain and registry.test, which the daemon explicitly answers unavailable. [Merged PR 1](https://github.com/nabedra/container-apps/pull/1).
- Outstanding: Complete the reference extracted method/parameter comparison and establish whether any particular features were formally cut in the release. Preserve the reference methods until that distinction is established. Registry-test removal negative remains.
- Performance: No separate performance obligation.
