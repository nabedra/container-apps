# VBOX-001

One EC2 machine runs the controller, Docker and up to 20 guests. Start it with the
[shared runner](../shared-ec2/README.md), from the root of a clone whose commit is on GitHub:

```bash
h=docs/testing/1.3.0/daemon/helpers
image=ghcr.io/nabedra/nca-sandbox:pyimport-local   # the default image, from scripts/sandbox/image
python3 -I -B -u $h/shared-ec2/run.py "$settings_root" --record VBOX-001 --out "$out" \
    --type m8i.8xlarge --disk 256 --minutes 40 --quiet \
    --image $image --image hello-world:latest --build $h/VBOX-001/build.sh -- \
    bash $h/VBOX-001/run.sh ../build ../proof ../stage $image
```

`--quiet` keeps the machine from sending output while it measures. With `rehearse` as the last
word, two guests run in sequence and three together on any machine size, and their times are not
judged. The run of 2026-12-29 used its own EC2 program, last present at `69dfba54d`.

- **Controller.** The daemon library with the VBOX-023 setup and the VBOX-024 private release
  signing, built with optimization. The app runtime and the ingress proxy are doubles. The private
  network uses an ip-created bridge and the daemon's own LinuxNet policy.
- **Before timing.** The default disk is in the image cache and the policy table is present. The
  check waits for a load below 8.
- **Timing.** The Python SDK creates one guest per call with 1 CPU, 3 GiB RAM and an 8 GiB disk. A
  monotonic clock runs from the create call to the complete reply of a command that prints a
  unique marker, its user and its boot ID. The first group removes each guest before the next.
  Twenty clients start behind a barrier in the second. p95 is the nearest rank.
- **Steps.** For each guest the output lists the milliseconds from the request to its folder, its
  disk, systemd starting and having started the engine, the engine's socket, the virtual machine,
  the guest's kernel, the answer to create and the reply. They come from file times, systemd's
  journal and the guest's uptime. File times can be 4 ms early and the uptime has a resolution of
  10 ms. All are read after the timed part and judge nothing.
- **Contents.** One guest of each group runs the tools after its timed command.
- **Control.** `registry.py` serves BusyBox with an added file and holds back its only layer for two
  seconds. It logs each request with its time. The request and the release of the layer must lie
  inside the timed call, and the command must read the added file.
