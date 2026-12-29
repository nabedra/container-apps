# Sandbox checks

Each record starts with two attempts. List every affected record before a fix
and count a diagnostic rerun against the same allowance.

| Record | Before first run | Before second run |
| --- | --- | --- |
| VBOX-024 | 2 left on the host runtime at `5aec70129` | 1 left before the converter fix. Both filesystems reached image conversion. The service manager rejected its settings. Rerun only the two failed boots. |

## Host conversion fix

The runtime delivery check VBOX-024 has one attempt left. Its two rejection
controls and app on a machine without virtualization already ran. The same
conversion path also serves the first boot (VBOX-001), custom images (VBOX-013)
and confinement (VBOX-021). Each has two attempts left before this round.
