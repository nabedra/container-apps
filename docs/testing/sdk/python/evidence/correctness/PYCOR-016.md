# PYCOR-016

## Code and performance review

- Verdict: UNVERIFIED
- Source: `handles.py#ResourceHandle._modify and _PodSpan.get; transport.py#seg`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Added a read-only diff route that compares the current and target revisions in one SQLite snapshot, using the existing authenticated read policy. Added a strong ETag captured within the resource PUT transaction and retained in idempotent replay, while leaving HTTP JSON bodies unchanged. SDK consumes this metadata, performs direct cross-app pod lookups and falls back only to a historical route or version-less response. Current/older wire cases and real Raft replay checks are queued.
- Outstanding: Run the new wire and three-voter replay witnesses. The complete method-to-route matrix, 20 counted live methods, 50 no-I/O handle reads and the five-second cached-status mutation remain.
- Performance: Supported diff and known-version updates should issue exactly one public request in the new witnesses. Old daemon fallback retains its historical multi-request behavior.
