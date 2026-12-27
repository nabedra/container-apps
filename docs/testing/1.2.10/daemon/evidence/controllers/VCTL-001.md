# VCTL-001 · PASS

[All 25 observations](assets/VCTL-001/observations.json) came from one local run at
`4c64ad672dce39abd0e96927d9e016423feb1530`. The unoptimized Linux binary with debug
info disabled had SHA-256 `037b43fba29886fd032efb5bf7fd10e621919975d67ced71240a69ce9fdd99fc`.
WSL Ubuntu hosted six `nca-live-machine:1` containers, each with systemd, Docker,
two CPUs and 3 GiB. One issued invitations, four joined and one ran rejection probes.

- Each issue printed one opaque line containing the issuer's address. The three
  automatic invitations warned separately on stderr about controller access and
  cluster secrets. The worker invitation produced no such warning.
- Bare join took a paste followed by Enter on a Linux pseudo-terminal. Both submit
  and Ctrl-C after pasting prompted once, disabled echo and restored the exact
  `stty -g` settings. Cancellation exited 1 before installation.
- Paste, pipe and `--invite-file invitation.txt` needed no peer. The file was mode
  0600 and won over malformed stdin. For legacy `--peer` with `--token-stdin`, the
  check removed peer hints from a real worker invitation, preserving its grant and
  trust fingerprint. Help hid the old flag. Scripted joins prompted zero times.
  The issuer saw five distinct active identities including its own.
- Empty input, malformed input and a missing file exited 1. A secret argument
  and the file combined with the old flag exited 2. All five gave guidance with
  zero prompts, no service unit, configuration, data directory or service journal.
- A local TLS server with an unrelated certificate saw two rejected handshakes,
  zero completed handshakes and zero application bytes. The CLI identified the
  certificate mismatch and exited 1. The original invitation still worked by paste.
- Captured diagnostics, terminal output and 810,417 bytes of system journals across
  all six machines contained no invitation, bearer or embedded bearer secret.

The outer Windows/WSL invocation returned 1 without a diagnostic after exporting
the complete results. The cause was unresolved. A separate read-only check confirmed
identical Linux and Windows results and no remaining fixture containers, volumes
or network. No scenario was rerun.

From a Linux clone with the machine image and the binary at `$NCA_BIN`, run

```sh
bash docs/testing/1.2.10/daemon/helpers/VCTL-001/run.sh "$NCA_BIN" /tmp/vctl001
```
