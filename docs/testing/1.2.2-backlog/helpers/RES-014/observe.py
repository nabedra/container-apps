"""RES-014 observer, run on the host. Usage: observe.py OUT_DIR   (needs LIVE_PREFIX; stops when OUT_DIR/stop exists)

For each machine m1..m3 of the cluster:
  - `docker events` of the machine's inner engine (container and image events, nanosecond times) -> events-<m>.jsonl
  - once a second, every container in any state with its state text and labels, the number of images, and the
    image table (ID|repository|tag|digest) whenever it changed -> ps-<m>.jsonl, one line per tick:
    {"t": epoch seconds at the start of the call, "dur": seconds the call took, "m": machine, "rows": ["ID|NAME|IMAGE|STATE|STATUS|LABELS", ...],
     "nimg": number of images (-a), "img": [...] only when the table differs from the previous tick}
  - the operator's own action: when the daemon has pulled its third `rollapp` image on a machine (the `pull` event of a
    `/live/rollapp@sha256:..` reference), that image is tagged by hand (`docker tag <ref> keep-by-hand:<m>`) and the time
    and reference are written to hand-tags.txt.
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
IMG = "@@I|{{.ID}}|{{.Repository}}|{{.Tag}}|{{.Digest}}"
CMD = "docker ps -a --no-trunc --format '%s'; docker images -a --no-trunc --digests --format '%s'; echo \"@@$(docker images -aq | wc -l)\"" % (FMT, IMG)
tag_lock = threading.Lock()


def sampler(m):
    c = f"{prefix}-{m}"
    last_img = None
    with open(os.path.join(out, f"ps-{m}.jsonl"), "w") as f:
        while not os.path.exists(stop):
            t0 = time.time()
            try:
                r = subprocess.run(["docker", "exec", c, "sh", "-c", CMD], capture_output=True, text=True, timeout=20)
                nimg = None
                rows = []
                img = []
                for line in r.stdout.splitlines():
                    if line.startswith("@@I|"):
                        img.append(line[4:])
                    elif line.startswith("@@"):
                        nimg = int(line[2:])
                    elif line:
                        rows.append(line)
                rec = {"t": t0, "dur": round(time.time() - t0, 3), "m": m, "rows": rows, "nimg": nimg, "rc": r.returncode}
                img.sort()
                if img != last_img and r.returncode == 0:
                    rec["img"] = img
                    last_img = img
            except Exception as e:  # noqa: BLE001
                rec = {"t": t0, "dur": round(time.time() - t0, 3), "m": m, "error": str(e)}
            f.write(json.dumps(rec) + "\n")
            f.flush()
            time.sleep(max(0.0, 1.0 - (time.time() - t0)))


def events(m):
    c = f"{prefix}-{m}"
    pulled = []
    tagged = False
    with open(os.path.join(out, f"events-{m}.jsonl"), "w") as f:
        p = subprocess.Popen(["docker", "exec", c, "docker", "events", "--format", "{{json .}}"], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True)

        def reader():
            nonlocal tagged
            for line in p.stdout:
                f.write(line)
                f.flush()
                if tagged or '"Action":"pull"' not in line or "/live/rollapp@sha256:" not in line:
                    continue
                try:
                    ref = json.loads(line)["Actor"]["ID"]
                except Exception:  # noqa: BLE001
                    continue
                if ref not in pulled:
                    pulled.append(ref)
                if len(pulled) == 3:
                    tagged = True
                    t = time.time()
                    r = subprocess.run(["docker", "exec", c, "docker", "tag", ref, f"keep-by-hand:{m}"], capture_output=True, text=True)
                    with tag_lock, open(os.path.join(out, "hand-tags.txt"), "a") as h:
                        h.write(f"{t:.3f} {m} {ref} keep-by-hand:{m} rc={r.returncode}\n")

        th = threading.Thread(target=reader, daemon=True)
        th.start()
        while not os.path.exists(stop):
            time.sleep(0.5)
        p.terminate()
        th.join(timeout=3)


threads = [threading.Thread(target=fn, args=(m,), daemon=True) for m in machines for fn in (sampler, events)]
for t in threads:
    t.start()
print("observing", time.time(), flush=True)
for t in threads:
    t.join()
