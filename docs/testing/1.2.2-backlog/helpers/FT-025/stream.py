#!/usr/bin/env python3
"""FT-025 log streamer, on the WSL host: `stream.py OUT_DIR`. Every 2 s it looks, on the two workers (m3, m5), for
containers of the probe apps (label nca.alloc "cli1/..." or "cli2/...") and follows each one's log from its start with
`docker logs -f` into its own file `q-<app>-<machine>-<container id>.log`. The cluster replaces the pods of a machine it
lost, which removes their containers and logs, so each log is copied while it is written. Stops on SIGTERM."""
import os
import signal
import subprocess
import sys
import time

OUT = sys.argv[1]
PREFIX = os.environ["LIVE_PREFIX"]
os.makedirs(OUT, exist_ok=True)
seen, procs = set(), []
STOP = False


def stop(*_):
    global STOP
    STOP = True


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
idx = open(os.path.join(OUT, "streams.log"), "a")
while not STOP:
    for m in ("m3", "m5"):
        try:
            out = subprocess.run(
                ["docker", "exec", f"{PREFIX}-{m}", "docker", "ps", "-q", "--no-trunc", "--format",
                 '{{.ID}} {{.Label "nca.alloc"}}', "--filter", "label=nca.alloc"],
                capture_output=True, text=True, timeout=30).stdout
        except Exception as e:  # noqa: BLE001
            idx.write(f"{time.time():.3f} {m} ps failed: {e}\n")
            idx.flush()
            continue
        for line in out.splitlines():
            p = line.split()
            if len(p) != 2 or not p[1].startswith(("cli1/", "cli2/")) or p[0] in seen:
                continue
            seen.add(p[0])
            app = p[1].split("/")[0]
            f = open(os.path.join(OUT, f"q-{app}-{m}-{p[0][:12]}.log"), "w")
            procs.append(subprocess.Popen(["docker", "exec", f"{PREFIX}-{m}", "docker", "logs", "-f", p[0]],
                                          stdout=f, stderr=subprocess.STDOUT))
            idx.write(f"{time.time():.3f} {m} {app} {p[0][:12]} {p[1]} started\n")
            idx.flush()
    for _ in range(20):
        if STOP:
            break
        time.sleep(0.1)
time.sleep(2)
for pr in procs:
    if pr.poll() is None:
        pr.terminate()
