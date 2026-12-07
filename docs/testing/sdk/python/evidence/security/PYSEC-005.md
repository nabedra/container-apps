# PYSEC-005

## Code and performance review

- Verdict: UNVERIFIED
- Source: `credentials.py#write_contexts`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The POSIX private temporary creation and atomic replacement tests passed on hosted Linux and macOS for both umasks with 100 saves per umask. Hosted Windows passed icacls and exact owner/SYSTEM/Administrators security identifiers for a newly created protected DACL. The platform suite also exposed a separate snapshot fixture error that was corrected later. [Win32 file security](https://learn.microsoft.com/en-us/windows/win32/fileio/file-security-and-access-rights), [Windows ACL](https://github.com/nabedra/container-apps/actions/runs/47724008599/job/146318069679), [macOS mode watcher](https://github.com/nabedra/container-apps/actions/runs/47724008599/job/146318069715).
- Verification (2026-12-07): The fixed installed wheel saved synthetic WSL profiles at mode `0600` under umasks `000` and `022`, including 100 atomic replacement attempts per umask while a 1 ms watcher saw only valid JSON with that mode. Native CPython 3.14.10 installed the same wheel and saved a profile using the local-only method. `icacls` showed a protected file and the raw Windows access rules contained exactly Owner Rights, SYSTEM and Administrators. The Windows PowerShell ACL module could not load, so the final native observer used the .NET file ACL interface. [WSL mode watcher](../laptop-2026-12-07/final-wire-observations.jsonl), [native ACL](../laptop-2026-12-07/profile-acl-observations.jsonl), [native wheel and run](../laptop-2026-12-07/windows-profile-acl.txt).
- Outstanding: Create-then-chmod altered-build control.
- Performance: WSL watcher sampled every 1 ms during 100 saves per umask. The native ACL check completed in 0.404 s once installed.
