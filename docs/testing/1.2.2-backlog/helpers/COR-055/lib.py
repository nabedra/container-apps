"""Readers and watchers for the health test app (COR-055, COR-056). Standard library only, run on the WSL host.

    import lib
    lib.start_collectors(PREFIX, {"m1": ["hlive/main/0"], "m2": ["hlive/main/1"]})   # in-machine log and event followers
    poller = lib.PodPoller(["hlive"]); poller.start()                                # pod state timeline from the admin API
    lib.fetch_collected(PREFIX, "m1", localdir)                                      # copy the followers' files out
    lines = lib.read_logs(localdir, "hlive_main_0")                                  # parsed app log lines of a pod, in order
    procs = lib.processes(lines)                                                     # one entry per process (START line)

Every probe is taken from the app's own log (``PROBE t=<arrival>``), not from the daemon's view.
"""
import glob
import json
import os
import re
import ssl
import subprocess
import threading
import time
import urllib.request

import live

COLLECT = r"""#!/bin/sh
# col.sh OUTDIR ALLOC...: follow the log of every container (any start of it) carrying one of these nca.alloc labels
OUT=$1; shift; mkdir -p "$OUT"; seen=" "
while true; do
  for a in "$@"; do
    for id in $(docker ps -aq --filter "label=nca.alloc=$a"); do
      st=$(docker inspect -f '{{.State.StartedAt}}' $id 2>/dev/null) || continue
      case "$st" in 0001*) continue;; esac
      key="$id@$st"
      case "$seen" in *" $key "*) continue;; esac
      seen="$seen$key "
      f="$OUT/$(echo $a | tr / _).$id.$(date -d "$st" +%s.%N).log"
      docker logs -f --timestamps --since "$st" $id > "$f" 2>&1 &
    done
  done
  sleep 0.2
done
"""
EVENTS = ("docker events --filter type=container --format "
          "'{{.TimeNano}} {{.Action}} {{.Actor.Attributes.name}} signal={{.Actor.Attributes.signal}} "
          "exit={{.Actor.Attributes.exitCode}}' > {out}/events.log 2>&1")
LOAD = "while true; do echo \"$(date +%s.%N) $(cut -d' ' -f1-3 /proc/loadavg)\"; sleep 10; done > {out}/load.log"


def start_collectors(prefix, plan, remote="/root/cor055"):
    """plan: {"m1": ["hlive/main/0", ...], ...}. Starts the log followers, the docker event follower and a load
    sampler inside each machine (in the background, via ``docker exec -d``)."""
    for m, allocs in plan.items():
        c = f"{prefix}-{m}"
        subprocess.run(["docker", "exec", c, "sh", "-c", f"rm -rf {remote}; mkdir -p {remote}"], check=True)
        subprocess.run(["docker", "exec", "-i", c, "sh", "-c", "cat > /root/col.sh"], input=COLLECT.encode(), check=True)
        subprocess.run(["docker", "exec", "-d", c, "sh", "/root/col.sh", remote, *allocs], check=True)
        subprocess.run(["docker", "exec", "-d", c, "sh", "-c", EVENTS.replace("{out}", remote)], check=True)
        subprocess.run(["docker", "exec", "-d", c, "sh", "-c", LOAD.replace("{out}", remote)], check=True)


def fetch_collected(prefix, machine, localdir, remote="/root/cor055"):
    os.makedirs(localdir, exist_ok=True)
    subprocess.run(["docker", "cp", f"{prefix}-{machine}:{remote}/.", localdir], check=True, capture_output=True)


def stop_collectors(prefix, machines):
    for m in machines:
        subprocess.run(["docker", "exec", f"{prefix}-{m}", "sh", "-c",
                        "pkill -f '[c]ol.sh'; pkill -f '[d]ocker logs -f'; pkill -f '[d]ocker events'; pkill -f '[c]or055'; true"],
                       capture_output=True)


LINE = re.compile(r"^(\S+Z) (START|PROBE|GONE|CTL|SIGTERM) (.*)$")


def parse_ts(s):
    """RFC 3339 with up to nanoseconds, to epoch seconds."""
    from datetime import datetime, timezone
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?Z", s)
    t = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    return t + (float("0" + m.group(2)) if m.group(2) else 0.0)


def read_logs(localdir, podkey):
    """All app log lines of the pod ``podkey`` (``hlive_main_0``), from every container start, de-duplicated and
    sorted by the app's own time. Each is a dict: kind, t (the app's own clock), docker (docker's read time), plus
    the line's key=value fields; ``q`` holds the query string of a probe."""
    seen, out = set(), []
    for f in sorted(glob.glob(os.path.join(localdir, podkey + ".*.log"))):
        for raw in open(f, errors="replace"):
            m = LINE.match(raw.rstrip("\n"))
            if not m or raw in seen:
                continue
            seen.add(raw)
            d = {"kind": m.group(2), "docker": parse_ts(m.group(1)), "file": os.path.basename(f)}
            for kv in m.group(3).split(" "):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    d[k] = v
            d["t"] = float(d["t"])
            out.append(d)
    out.sort(key=lambda d: (d["t"], d["docker"]))
    return out


def processes(lines):
    """One dict per process: its START line plus ``lines`` (every line of the log from its START up to the next)."""
    procs = []
    for d in lines:
        if d["kind"] == "START":
            procs.append({**d, "lines": []})
        elif procs:
            procs[-1]["lines"].append(d)
    return procs


EVENT = re.compile(r"^(\d+) (\S+).* (nca-\S+) signal=(.*?) exit=(.*)$")


def docker_events(localdir, name):
    """Container events of the container called ``name``, from events.log: list of (epoch, action, signal, exit)."""
    out = []
    p = os.path.join(localdir, "events.log")
    if not os.path.exists(p):
        return out
    for raw in open(p, errors="replace"):
        m = EVENT.match(raw.strip())  # an exec event has the command (with spaces) in the action
        if m and m.group(3) == name:
            out.append((int(m.group(1)) / 1e9, m.group(2), m.group(4), m.group(5)))
    return out


def stats(xs):
    xs = sorted(xs)
    if not xs:
        return {}
    return {"n": len(xs), "min": round(xs[0], 3), "median": round(xs[len(xs) // 2], 3),
            "mean": round(sum(xs) / len(xs), 3), "max": round(xs[-1], 3)}


def intervals(times):
    return [b - a for a, b in zip(times, times[1:])]


# ----------------------------------------------------------------------------------------------- the admin API

class Api:
    def __init__(self, machine="m1"):
        self.base = f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}"
        self.ctx = ssl.create_default_context(cadata=live.ca_pem())
        self.key = live.api_key()

    def get(self, path, timeout=5):
        req = urllib.request.Request(self.base + path, headers={"Authorization": "Bearer " + self.key})
        return json.load(urllib.request.urlopen(req, context=self.ctx, timeout=timeout))

    def pods(self, app):
        return self.get(f"/v3/apps/{app}/pods")["items"]

    @staticmethod
    def events(cursor=0, limit=500):
        return live.cli("m1", "events", "--cursor", str(cursor), "--limit", str(limit))["items"]

    def last_event(self):
        items = self.events(0, 1000)
        return items[-1]["cursor"] if items else 0

    @staticmethod
    def revision():
        return live.cli("m1", "cluster", "status")["revision"]


class PodPoller(threading.Thread):
    """Polls the pods of some apps every ``every`` seconds and keeps a row for each change of a pod:
    (time, pod id, state, ready, machine, addresses, generation, message)."""

    def __init__(self, apps, every=0.25, machine="m1"):
        super().__init__(daemon=True)
        self.apps, self.every, self.api = apps, every, Api(machine)
        self.rows, self.last, self.stop_flag = [], {}, False

    def run(self):
        while not self.stop_flag:
            t = time.time()
            for app in self.apps:
                try:
                    for p in self.api.pods(app):
                        row = (p["id"], p["state"], p["ready"], p["machine_id"], tuple(p["addresses"]), p["generation"], p["message"])
                        if self.last.get(p["id"]) != row:
                            self.last[p["id"]] = row
                            self.rows.append((t,) + row)
                except Exception as e:  # a controller busy under load; the next poll tries again
                    self.rows.append((t, app, "poll-error", str(e)[:80]))
            time.sleep(max(0.0, self.every - (time.time() - t)))

    def dump(self, path):
        with open(path, "w") as f:
            for r in self.rows:
                f.write(json.dumps(r) + "\n")
