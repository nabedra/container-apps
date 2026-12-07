# PYSEC-005

## Code and performance review

- Verdict: UNVERIFIED
- Source: `credentials.py#write_contexts`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The POSIX private temporary creation and atomic replacement tests passed on hosted Linux and macOS for both umasks with 100 saves per umask. Hosted Windows passed icacls and exact owner/SYSTEM/Administrators security identifiers for a newly created protected DACL. The platform suite also exposed a separate snapshot fixture error that was corrected later. [Win32 file security](https://learn.microsoft.com/en-us/windows/win32/fileio/file-security-and-access-rights), [Windows ACL](https://github.com/nabedra/container-apps/actions/runs/47724008599/job/146318069679), [macOS mode watcher](https://github.com/nabedra/container-apps/actions/runs/47724008599/job/146318069715).
- Outstanding: Laptop Windows ACL confirmation and the create-then-chmod mutation remain.
- Performance: Watcher interval 1 ms over 100 saves unmeasured.
