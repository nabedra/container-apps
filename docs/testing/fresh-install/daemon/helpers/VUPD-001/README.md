# VUPD-001 forward leg

This repeats the local, manually triggered update from a fresh 1.2.6 install to
the same code marked 1.2.7. It excludes the retired 1.2.5 import and does not
test the automatic discovery schedule. The negative control uses the existing
patch that allows controllers to restart together.

Use an empty directory on the Linux filesystem in WSL Ubuntu with Docker
available to the current user. The Docker machines require privileged mode.
Preload the repository's `nca-live-machine:1` image and the fixture images
`python:3.11-slim-bookworm`, `registry:2.8.3` and `busybox:stable`. Have the
locked Cargo dependencies cached, Rust 1.94.1, OpenSSL 3, Python 3 and bc.
Use a local Git source containing the commit below and the directory holding
these scripts. Set `SOURCE` and `HELPERS` to those absolute paths. Save the
following as a Linux script and invoke it with `bash -l`.

```bash
set -euo pipefail
umask 077
mkdir "$HOME/nca-forward-check"
cd "$HOME/nca-forward-check"
mkdir upd-tools
cp "$HELPERS"/{env.sh,build.sh,run.sh,metrics.py} upd-tools/
git init -q upd
git -C upd fetch -q --no-tags --depth=1 "$SOURCE" 6cf60e53558dfb696d79b3867cedaa0dafb395d3
git -C upd switch --detach FETCH_HEAD
export CARGO_INCREMENTAL=0
bash upd-tools/build.sh fast
until awk '{exit !($1 < 8)}' /proc/loadavg; do sleep 15; done
bash upd-tools/run.sh
HOME="$PWD/upd-home" python3 -I upd-tools/metrics.py
```

Run one timed check at a time. The runner uses a private home, one shared
Cargo cache, a fresh signing key, Docker prefix `nca-forward-check-upd` and
`172.31.201.0/24`. It refuses pre-existing resources. It uses
`shared-older/vupd.py VUPD-001 to127` and invokes the generated record
directly. The two-leg wrapper and its global cleanup are never called.

Local changes limit host diagnostics to counts and load, wait below load 8,
count active machine clusters, and guard against overwriting a registry tag.
The copied fixture adjusts its relative root for its new directory. It uses
the candidate's BusyBox-only image list. The request and deploy schedules,
analyzer, version patch and negative control are unchanged. The fast release
profile disables cross-crate LTO and sets 16 codegen units. This copy renames
the local directory and Docker prefix, omits a redundant image substitution
and formats the summary reader. Its output matched the original byte for byte.

Inspect the printed measurements. Main assertions should all be true, and
the control should show overlapping controller restarts. Keep the private
home, including test keys and logs, out of source control.
