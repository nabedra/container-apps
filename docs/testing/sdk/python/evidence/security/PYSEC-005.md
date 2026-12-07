# PYSEC-005

## Code and performance review

- Verdict: UNVERIFIED
- Source: `credentials.py#write_contexts`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The original POSIX helper used a predictable temporary path and no protected Windows descriptor. POSIX now creates private unique temps and tightens the parent; Windows now creates the file with a protected DACL allowing only OWNER RIGHTS, SYSTEM and Administrators. The new fixture watches 100 POSIX saves per umask and validates all Windows ACL SIDs using the standard tools. [Win32 file security](https://learn.microsoft.com/en-us/windows/win32/fileio/file-security-and-access-rights).
- Outstanding: Run the new three-platform tests and capture published ACL/mode results. Actual laptop Windows icacls and create-then-chmod mutation remain.
- Performance: Watcher interval 1 ms over 100 saves unmeasured.
