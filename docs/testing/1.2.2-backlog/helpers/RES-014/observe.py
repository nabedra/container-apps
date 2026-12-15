"""RES-014 observer, run on the host. Usage: observe.py OUT_DIR   (needs LIVE_PREFIX; stops when OUT_DIR/stop exists)

For each machine m1..m3 of the cluster:
  - `docker events` of the machine's inner engine (container and image events, nanosecond times) -> events-<m>.jsonl
  - once a second, every container in any state with its state text and labels, and the number of images
    -> ps-<m>.jsonl, one line per tick: {"t": epoch seconds at the start of the call, "dur": seconds the call took,
    "m": machine, "rows": ["ID|NAME|IMAGE|STATE|STATUS|LABELS", ...], "nimg": number of images (-a)}
"""
import json
import os
import subprocess
import sys
import threading
import time

out = sys.argv[1]
prefix = os.environ["LIVE_PREFIX"]
machines = ["m1", "m2", "m3"]
stop = os.path.join(out, "stop")
FMT = "{{.ID}}|{{.Names}}|{{.Image}}|{{.State}}|{{.Status}}|{{.Labels}}"
CMD = "docker ps -a --no-trunc --format '%s'; echo \"@@$(docker images -aq | wc -l)\"" % FMT


def sampler(m):
    c = f"{prefix}-{m}"
    with open(os.path.join(out, f"ps-{m}.jsonl"), "w") as f:
        while not os.path.exists(stop):
            t0 = time.time()
            try:
                r = subprocess.run(["docker", "exec", c, "sh", "-c", CMD], capture_output=True, text=True, timeout=20)
                lines = r.stdout.splitlines()
                nimg = None
                rows = []
                for line in lines:
                    if line.startswith("@@"):
                        nimg = int(line[2:])
                    elif line:
                        rows.append(line)
                rec = {"t": t0, "dur": round(time.time() - t0, 3), "m": m, "rows": rows, "nimg": nimg, "rc": r.returncode}
            except Exception as e:  # noqa: BLE001
                rec = {"t": t0, "dur": round(time.time() - t0, 3), "m": m, "error": str(e)}
            f.write(json.dumps(rec) + "\n")
            f.flush()
            time.sleep(max(0.0, 1.0 - (time.time() - t0)))


def events(m):
    c = f"{prefix}-{m}"
    with open(os.path.join(out, f"events-{m}.jsonl"), "w") as f:
        p = subprocess.Popen(["docker", "exec", c, "docker", "events", "--format", "{{json .}}"], stdout=f, stderr=subprocess.DEVNULL)
        while not os.path.exists(stop):
            time.sleep(0.5)
        p.terminate()


threads = [threading.Thread(target=fn, args=(m,), daemon=True) for m in machines for fn in (sampler, events)]
for t in threads:
    t.start()
print("observing", time.time(), flush=True)
for t in threads:
    t.join()
