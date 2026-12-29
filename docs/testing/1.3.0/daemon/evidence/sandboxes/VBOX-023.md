# VBOX-023 · PASS

On 2026-12-29 the Python SDK ran the whole record once over HTTPS v3
at `da3428a544948d3b083a6277b68ee23fa8770c98`. A fresh 1.3.0 controller
and its KVM guest shared a WSL x86_64 host with Linux 6.18.58.1,
systemd 259, Docker 29.1.3 and a private 16 GiB XFS volume. The VM had
two CPUs, 2 GiB RAM and a 4 GiB disk. One-minute load was 2.43.

[Run commands and fixture](../../helpers/VBOX-023/README.md) ·
[Output and hashes](assets/VBOX-023/run.txt)

- With `cwd="/fixture"` and `AT_CREATE=created`, stdout carried
  `one=/fixture` and `three`. Stderr carried `two=created` and `four`.
  The stream and retained transcript agreed on one, two, three, four
  and exit 9. The first line arrived in 0.018 s while the command list
  still showed it running. The stream finished at 2.024 s.
- The background service wrote 75 numbered lines. Its last 50 matched
  lines 26 through 75 byte for byte. It answered `refresh` with
  `ack-refresh` and stayed running until stopped, then exited 137.
- The second shell call printed `/fixture`, `kept` and `from-function`
  using the first call's directory, variable and function.
- Python loaded a three-row CSV. The next call returned 42 and a
  22,930-byte PNG. Pillow decoded all 640 × 480 pixels in a separate
  offline container. Division by zero returned a traceback with
  `ZeroDivisionError` and exit 1. The next call read the original
  totals `[10, 12, 20]` from the same table.
- The 30 s command printed `started`. The 2 s timeout returned in
  2.012 s with `timed_out=True` and exit 124. Its final file was
  still absent at 31.017 s. The SDK removed the sandbox.

The test signed a local Python fixture image as the default. The
controller driver linked the daemon library and used the VBOX-024
temporary trust root procedure. The first standalone hash in the
output is the unmodified driver. The `host` hash identifies the
running copy and the last standalone hash identifies the rebuilt guest.
