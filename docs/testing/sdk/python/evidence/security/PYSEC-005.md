# PYSEC-005

## Code and performance review

- Verdict: FAIL
- Source: `credentials.py#write_contexts`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The POSIX repair creates the temp atomically with unique name and owner-only mode before writing, tightens a group/world-writable parent, and retains atomic replace. No explicit Windows ACL creation is implemented.
- Outstanding: Linux/macOS both umasks with 100-save watcher, loose-file replacement, laptop Windows icacls and create-then-chmod mutation.
- Performance: Watcher interval 1 ms over 100 saves unmeasured.
