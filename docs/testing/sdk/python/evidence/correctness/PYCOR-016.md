# PYCOR-016

## Code and performance review

- Verdict: UNVERIFIED
- Source: `handles.py#ResourceHandle._modify and _PodSpan.get; transport.py#seg`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: At `ddccc392`, the installed live SDK exercised the native one-request diff, transactional ETag on two successive writes and replay of the exact first ETag, with unchanged committed revision on replay. The actual three-voter fleet checked read access, denied writes, revoked identity and missing bearer. The same SDK session remained usable after the denied write. Wire tests checked current routes and legacy fallback plus conditional version acquisition after the legacy response. [Live and wire](https://github.com/nabedra/container-apps/actions/runs/47731982410).
- Outstanding: The complete method-to-route matrix, 20 counted live methods, 50 no-I/O handle reads and the five-second cached-status mutation remain.
- Performance: Supported diff and known-version updates should issue exactly one public request in the new witnesses. Old daemon fallback retains its historical multi-request behavior.
