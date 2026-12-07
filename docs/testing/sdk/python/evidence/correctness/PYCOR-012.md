# PYCOR-012

## Code and performance review

- Verdict: FAIL
- Source: `cluster.py#Cluster.__init__ and handles.py#RegistryCollection.test/CellHandle.drain; daemon/src/api/admin.rs#top_action`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: `sdk/python/tests/review_reference.py` extracts the plan's documented surface. At `5520195` the hosted introspection reported 168 known methods with zero missing methods or reference-parameter mismatches. Hiding `registries.test` caused it to detect that exact omission. In a three-voter fleet, `registries.test` authenticated against the configured HTTPS test registry, rejected a rotated wrong password, omitted credential data and contacted neither the redirect target nor the cross-authority token issuer. The SDK still exposes `cell.drain`, which the server currently answers unavailable. [Runtime and introspection](https://github.com/nabedra/container-apps/actions/runs/47735960649).
- Outstanding: The source plan allows six feature cuts and requires an explicit Not shipped section if they occur. Merged PR 1 describes limitations without recording an authoritative cut, and GitHub Releases and source tags provide no published release inventory to compare. Complete deployed cell drain, then retain branch-level provenance independently of release publication. The registry probe accepts only a same-authority Bearer token endpoint because the configuration cannot name a second trusted issuer. [Merged PR 1](https://github.com/nabedra/container-apps/pull/1).
- Performance: No separate performance obligation.
