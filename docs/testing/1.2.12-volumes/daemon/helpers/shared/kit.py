"""One machine with real mounts, its API, its apps and the verdict on each sentence of a record. README.md says more.

    with Kit("v005", binary, out, disks=2, sentences={"1": "...", ...}) as kit:
        kit.deploy(kit.writer("stored", {"/data": disk("data"), "/shared": folder("shared")}))
        kit.check("1", "the file has its SHA-256", ok, measured)

`out` is a new directory: results.jsonl, starts.jsonl, containers.log, mounts.jsonl, journal.txt, events.json.
All times are those of time.time() on this one kernel.
"""
import contextlib
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
WRITER = r'''
up() { cut -d" " -f1 /proc/uptime; }
add() { echo "$2" | dd of="$1" oflag=append conv=notrunc,fsync 2>/dev/null; }
A=$APP-$NCA_SLOT
[ -z "$BAD" ] || SIZE=0
for p in $PATHS; do
  f=$p/$A.log; b=$p/$A.bin
  fs=$(awk -v p="$p" '$2==p{r=$3" "$1} END{print r==""?"none none":r}' /proc/mounts)
  lines=$(awk '$1!=NR{b=1} END{print NR+0, b?"gap":"whole"}' "$f" 2>/dev/null || echo "0 whole")
  sha=none; [ ! -f "$b" ] || sha=$(sha256sum "$b" | cut -c1-64)
  mine=$(cat "$f" 2>/dev/null | cut -d" " -f2 | sort -u | tr "\n" ,)
  echo "START $V $p $fs $lines $sha $(up) by=$mine"
done
[ -z "$BAD" ] || { sleep 1; exit 1; }
for p in $PATHS; do [ -f "$p/$A.bin" ] || { dd if=/dev/urandom of="$p/$A.bin" bs=1M count=$SIZE conv=fsync 2>/dev/null; echo "MADE $V $p $(sha256sum "$p/$A.bin" | cut -c1-64)"; }; done
mkdir -p /www; echo "$V" >/www/index.html; [ -z "$WEB" ] || httpd -p 8080 -h /www
trap "exit 0" TERM
i=0; while :; do
  for p in $PATHS; do n=$(($(wc -l <"$p/$A.log" 2>/dev/null || echo 0) + 1)); l="$n $V $(up)"; add "$p/$A.log" "$l" && echo "W $p $l"; done
  sleep 0.8  # and the writing takes about 0.2
done
'''


def say(*words):
    print(time.strftime("%H:%M:%S"), *words, flush=True)


def disk(name, retain=True, mib=128):
    return {"name": name, "type": "persistent", "size": mib << 20, "retain": retain}


def folder(name):
    return {"name": name, "type": "shared"}


def sh(*argv, check=True, timeout=180, stdin=None):
    r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, input=stdin)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(argv)[:200]}: {r.stderr.strip()[:500]}")
    return r.stdout.strip()


def moment(text):
    """Docker's time, "2026-12-29T06:00:00.123456789Z", as seconds."""
    whole, _, part = text.rstrip("Z").partition(".")
    return datetime.fromisoformat(whole + "+00:00").timestamp() + float("0." + (part or "0"))


def until(what, look, seconds, every=0.3):
    """The first true answer of `look` and the moment it came, or (None, None)."""
    end = time.time() + seconds
    while True:
        got = look()
        if got:
            return got, time.time()
        if time.time() > end:
            say(f"gave up after {seconds:.0f} s: {what}")
            return None, None
        time.sleep(every)


def cgroups(container):
    """Until the systemd in the container has made its cgroups, seen from outside."""
    pid = sh("docker", "inspect", "-f", "{{.State.Pid}}", container)

    def look():
        try:
            path = Path(f"/proc/{pid}/cgroup").read_text().strip().split("::")[1]
        except OSError:
            return False
        root = Path("/sys/fs/cgroup" + path.removesuffix("/init.scope"))
        try:
            return path.endswith("/init.scope") and "pids" in (root / "cgroup.subtree_control").read_text() and (root / "system.slice/docker.service").exists()
        except OSError:
            return False
    if not until(f"the systemd of {container}", look, 60, 0.1)[0]:
        raise RuntimeError(f"the systemd of {container} did not start")


class Start:
    def __init__(self, container, name, line):
        w = line.split()
        self.container, self.name = container, name
        self.version, self.path, self.fs, self.source, self.lines, self.whole, self.sha = w[1:8]
        self.lines, self.at, self.by = int(self.lines), float(w[8]), w[9][3:].strip(",")
        self.app = name.split("-main-")[0].removeprefix("nca-")
        self.slot = name.split("-main-")[1].split("-")[0]

    def dump(self):
        return vars(self)


class Kit:
    def __init__(self, name, binary, out, disks, sentences, control=()):
        self.name, self.binary, self.out, self.disks = name, str(Path(binary).resolve()), Path(out).resolve(), disks
        self.sentences, self.control = sentences, set(control)
        self.p, self.work = f"nca-vol-{name}", self.out / "work"
        self.results = {n: [] for n in sentences}
        self.lock = threading.RLock()
        self.starts, self.wrote, self.made, self.containers = [], {}, {}, {}
        self.spans = []       # of mounts: (time, time of the sample before, {device: [where]})
        self.asked, self.answers = [], {}  # events of the provider, and when each was answered
        self.offset = time.time() - float(Path("/proc/uptime").read_text().split()[0])
        self.absolute = False  # the times of Docker instead of the clock of this kernel, for machines elsewhere
        self.stop, self.threads, self.procs, self.api_process = False, [], {}, None
        self.attached, self.disk_of, self.provided = {}, {}, False  # external id -> loop device; volume -> both
        self.kinds, self.names = {}, {}  # (app, version, path) -> type of volume, and its name
        self.began, self.loads = time.time(), []
        self.up = threading.Event()  # nobody enters the machine before its systemd has made its cgroups

    # ── the machine ────────────────────────────────────────────────────────────────────────────────────────────────
    def __enter__(self):
        self.out.mkdir(parents=True)
        self.work.mkdir()
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            if signal.getsignal(s) != signal.SIG_IGN:  # nohup
                signal.signal(s, lambda *_: sys.exit(130))
        try:
            self.began = time.time()
            version = sh(self.binary, "version", check=False)
            sha = hashlib.sha256(Path(self.binary).read_bytes()).hexdigest()
            (self.out / "version.txt").write_text(f"{version}\nsha256 {sha}\nload {os.getloadavg()[0]:.1f}\n")
            say(f"{self.p}: {version}, sha256 {sha[:12]}, load {os.getloadavg()[0]:.1f}")
            self.ip = sh("bash", str(HERE / "machine.sh"), "up", self.name, self.binary, str(self.work),
                         str(self.disks), timeout=600).splitlines()[-1]
            self.free = [l.split() for l in (self.work / "loops").read_text().splitlines()]
            self._cgroups()
            for what, take in (("logs", self._log), ("mounts", self._mount)):
                t = threading.Thread(target=self._follow, args=(what, take), daemon=True)
                t.start()
                self.threads.append(t)
            self.answering()
            t = threading.Thread(target=self._provide, daemon=True)
            t.start()
            self.threads.append(t)
            if not until("the provider is declared", lambda: self.provided, 60)[0]:
                raise RuntimeError("no provider")
            return self
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise

    def __exit__(self, kind, error, trace):
        if error is not None and not isinstance(error, SystemExit):
            say(f"stopped by {kind.__name__}: {error}")
        self.stop = True
        with contextlib.suppress(Exception):
            (self.out / "journal.txt").write_text(sh("docker", "exec", self.p + "-m1", "journalctl", "-u", "nca",
                                                      "--no-pager", "-o", "short-unix", check=False))
        with contextlib.suppress(Exception):
            (self.out / "events.json").write_text(json.dumps(self.asked, indent=1))
        (self.out / "starts.jsonl").write_text("".join(json.dumps(s.dump()) + "\n" for s in self.starts))
        for p in self.procs.values():
            p.kill()
        subprocess.run(["bash", str(HERE / "machine.sh"), "down", self.name, str(self.work)], timeout=400)
        self.report(error)
        return False

    def m(self, *argv, check=True, timeout=180):
        return sh("docker", "exec", self.p + "-m1", *argv, check=check, timeout=timeout)

    def power(self, how):
        """`stop` or `kill`: the machine goes down. What the last lines were is known from the log."""
        time.sleep(1)
        self.up.clear()
        sh("docker", *(["kill"] if how == "kill" else ["stop", "-t", "25"]), self.p + "-m1")

    def boot(self):
        """Starts the machine and returns the moments of the start and of the first answer of its API."""
        t = time.time()
        sh("docker", "start", self.p + "-m1")
        self._cgroups()
        return t, self.answering()

    def _cgroups(self):
        """Waits for the machine's systemd. A `docker exec` before it leaves a process in the root cgroup of the machine: then
        systemd can't turn on the controllers there, and no container of the machine starts until the next boot."""
        cgroups(self.p + "-m1")
        self.up.set()

    def answering(self, seconds=120):
        def look():
            return self.request("GET", "/v3/machines", timeout=3)[0] == 200
        got, at = until("the machine answers", look, seconds)
        if not got:
            raise RuntimeError("the machine does not answer")
        return at

    # ── its API ────────────────────────────────────────────────────────────────────────────────────────────────────
    def request(self, method, path, body=None, timeout=60):
        if not self.up.wait(timeout):
            return 0, "the machine is off"
        q = {"method": method, "path": path, "body": body, "timeout": timeout, "key": uuid.uuid4().hex}
        with self.lock:
            for again in (True, False):
                if self.api_process is None or self.api_process.poll() is not None:
                    self.api_process = subprocess.Popen(
                        ["docker", "exec", "-i", self.p + "-m1", "python3", "/kit/inside.py", "api"],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                    self.procs["api"] = self.api_process
                try:
                    self.api_process.stdin.write(json.dumps(q) + "\n")
                    self.api_process.stdin.flush()
                    line = self.api_process.stdout.readline()
                    if line:
                        a = json.loads(line)
                        return a["status"], a["text"]
                except (OSError, ValueError):
                    pass
                self.api_process.kill()
                self.api_process.wait()
                if not again:
                    return 0, "the machine is off"

    def call(self, method, path, body=None, ok=True, timeout=60):
        status, text = self.request(method, path, body, timeout)
        if ok and not 200 <= status < 300:
            raise RuntimeError(f"{method} {path}: {status} {text[:600]}")
        try:
            return json.loads(text)
        except ValueError:
            return {}

    def deploy(self, *apps, **more):
        for a in apps:
            self.know(a)
        return self.call("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": a} for a in apps], **more})

    def writer(self, app, volumes, version="v1", size=16, scale=1, web=False, bad=False, **more):
        """An app that says at each start what is behind each of its paths, and then writes a numbered line a second."""
        env = {"APP": app, "V": version, "PATHS": " ".join(sorted(volumes)), "SIZE": str(size),
               "WEB": "1" if web else "", "BAD": "1" if bad else ""}
        return {"id": app, "image": "busybox:stable", "reserved_cpu": 0.02, "reserved_memory": 24 << 20, "scale": scale,
                "stop_timeout": 3000, "port": 8080 if web else None, "env": env,
                **({"health": "/"} if web else {}), "command": ["sh", "-c", WRITER], "volumes": volumes, **more}

    def pods(self, app):
        return self.call("GET", f"/v3/apps/{app}/pods", ok=False, timeout=5).get("items", [])

    def ready(self, app, count=1):
        return sum(bool(p["ready"]) for p in self.pods(app)) >= count

    def started(self):
        """{app: [when each of its running containers started]}. After a restart the API may still say `ready` from before."""
        text = self.m("sh", "-c", "docker ps -q --filter name=^nca- | xargs -r docker inspect --format '{{.Name}} {{.State.StartedAt}}'", check=False)
        got = {}
        for line in text.splitlines():
            name, at = line.split()
            got.setdefault(name.split("-main-")[0].removeprefix("/nca-"), []).append(moment(at))
        return got

    def wait_ready(self, apps, seconds, since=None, fresh=0):
        """{app: seconds after `since` until it was ready, or None}. With `fresh` in a container started after that moment."""
        since, left, got = since or time.time(), set(apps), {}
        end = time.time() + seconds
        while left and time.time() < end:
            started = self.started() if fresh else {}
            for a in sorted(left):
                if (not fresh or max(started.get(a, [0])) > fresh) and self.ready(a):
                    got[a] = time.time() - since
                    left.discard(a)
            time.sleep(0.2)
        return {**got, **dict.fromkeys(left)}

    def running(self):
        """The containers that run: {id: name}."""
        lines = self.m("docker", "ps", "--format", "{{.ID}} {{.Names}}", check=False).splitlines()
        return dict(l.split() for l in lines)

    def of(self, app, everything=False):
        """[(id, name, version, started at)] of the app's containers, those that run unless `everything`."""
        ids = self.m("docker", "ps", "-q", "--no-trunc", *(["-a"] if everything else []), "--filter",
                     f"name=^nca-{app}-main-", check=False).split()
        if not ids:
            return []
        found = json.loads(self.m("docker", "inspect", *ids, check=False) or "[]")
        return [(c["Id"][:12], c["Name"].strip("/"), dict(e.split("=", 1) for e in c["Config"]["Env"]).get("V"),
                 c["State"]["StartedAt"]) for c in found]

    # ── its volumes ────────────────────────────────────────────────────────────────────────────────────────────────
    def volumes(self, app):
        return [v for v in self.call("GET", f"/v3/volumes?app_id={app}", ok=False).get("items", [])]

    def folder_of(self, volume):
        return f"/var/lib/nca/volumes/_mounts/{volume['volume_id']}"

    def attach(self):
        text = "".join(f"{i} {d}\n" for i, d in self.attached.items())
        (self.work / "kit/disks").write_text(text)
        self.m("/kit/udev", check=False)

    def beneath(self):
        """How many files are on the machine's own disk in the folders where volumes are mounted."""
        text = self.m("sh", "-c", "mkdir -p /tmp/root && mount --bind / /tmp/root && find /tmp/root/var/lib/nca/volumes/_mounts"
                      " -mindepth 2 -type f; umount /tmp/root", check=False)
        return len([l for l in text.splitlines() if l.startswith("/")])

    def server(self, how):
        """The file server is `silent`, `answers`, or `refuses` this machine."""
        n = self.p + "-nfs"
        if how == "silent":
            sh("docker", "exec", n, "iptables", "-A", "INPUT", "-s", self.ip + ".11", "-p", "tcp", "--dport", "2049", "-j", "DROP")
        else:
            who = "10.9.9.9" if how == "refuses" else "*"
            sh("docker", "exec", n, "sh", "-c", f'iptables -F INPUT; echo "/export {who}(rw,fsid=0,no_subtree_check,'
               f'no_root_squash,insecure,sync)" >/etc/exports; exportfs -ra; exportfs -f')

    def _provide(self):
        """Answers the requests for volumes as a provider would. A detach ends when the disk is mounted nowhere."""
        known, waiting = set(), {}
        declared = False
        while not self.stop:
            self.loads.append(os.getloadavg()[0])
            if not declared:
                s, text = self.request("POST", "/v3/deploy", {"resources": [{"kind": "job", "spec": {
                    "id": "provider", "infrastructure": True, "on": ["volume.*"], "image": "busybox:stable", "reserved_cpu": 0.01,
                    "reserved_memory": 16 << 20, "command": ["true"], "timeout": 600000}}]})
                declared = 200 <= s < 300
                if not declared:
                    say("the provider was refused:", text[:300])
                    time.sleep(1)
                    continue
                self.provided = True
            got = self.call("GET", "/v3/events?types=volume.create,volume.attach,volume.detach,volume.delete&limit=500",
                            ok=False, timeout=5).get("items", [])
            for e in got:
                d = e["data"]
                if d.get("request_id") and d["request_id"] not in known:
                    known.add(d["request_id"])
                    waiting[d["request_id"]] = e
                    self.asked.append({"type": e["type"], "at": e["timestamp"] / 1000, "seen": time.time(), **{
                        k: d.get(k) for k in ("request_id", "volume_id", "app_id", "name", "external_id", "force")}})
            for r, e in list(waiting.items()):
                body = self._answer(e)
                if body is None:
                    continue
                s, text = self.request("POST", f"/v3/volumes/{r}:done", body)
                if s == 0 or s >= 500:
                    continue
                if s >= 300:
                    say(f"{e['type']} {e['data'].get('name')}: {s} {text[:200]}")
                self.answers[r] = time.time()
                del waiting[r]
            time.sleep(0.2)

    def _answer(self, e):
        d, kind = e["data"], e["type"]
        if kind == "volume.create" and "shared" in (d.get("volume_type"), d.get("type")):
            return {"external_id": "fs-" + d["volume_id"], "nfs": f"{self.ip}.40:/apps/{d['volume_id']}"}
        if kind == "volume.create":
            external, dev = self.free.pop(0)
            self.disk_of[d["volume_id"]] = (external, dev)
        elif d["volume_id"] not in self.disk_of:
            return {}
        external, dev = self.disk_of[d["volume_id"]]
        if kind in ("volume.create", "volume.attach"):
            self.attached[external] = dev
            self.attach()
            return {"external_id": external}
        if kind == "volume.detach":
            if self.mounted_now(dev):
                return None
            self.attached.pop(external, None)
            self.attach()
        return {}

    # ── what was seen ──────────────────────────────────────────────────────────────────────────────────────────────
    def _follow(self, what, take):
        seen = set()
        with open(self.out / ("containers.log" if what == "logs" else "mounts.jsonl"), "w") as raw:
            while not self.stop:
                if not self.up.wait(0.3):
                    continue
                p = subprocess.Popen(["docker", "exec", self.p + "-m1", "python3", "/kit/inside.py", what],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                self.procs[what] = p
                for line in p.stdout:
                    try:
                        take(json.loads(line), raw, seen)
                    except ValueError:
                        continue
                p.wait()
                if what == "mounts":
                    self.spans.append((time.time(), time.time(), {}))  # the machine is off
                time.sleep(0.3)

    def _log(self, e, raw, seen):
        if (e["c"], e["at"]) in seen:
            return
        seen.add((e["c"], e["at"]))
        line, name = e["line"], e["name"]
        raw.write(f"{e['c']} {name} {line}\n")
        raw.flush()
        self.containers[e["c"]] = name
        w = line.split()
        app = name.split("-main-")[0].removeprefix("nca-")
        slot = name.split("-main-")[1].split("-")[0] if "-main-" in name else "0"
        try:
            if w and w[0] == "START":
                self.starts.append(Start(e["c"], name, line))
                self.starts[-1].time = moment(e["time"])
            elif w and w[0] == "MADE":
                self.made.setdefault((app, slot, w[2]), {})[w[1]] = w[3]
            elif w and w[0] == "W":
                at = moment(e["time"]) if self.absolute else float(w[4]) + self.offset
                self.wrote.setdefault((app, slot, w[1]), []).append((int(w[2]), w[3], at, e["c"]))
        except (IndexError, ValueError):
            pass

    def _mount(self, e, raw, _):
        raw.write(json.dumps(e) + "\n")
        self.spans.append((e["t"], e["before"], e["on"]))

    @staticmethod
    def _dev(dev):
        return "7:" + dev.removeprefix("/dev/loop")

    def mounted_now(self, dev):
        return bool(self.spans) and self._dev(dev) in self.spans[-1][2]

    def left_at(self, dev, where=None):
        """When the disk was last seen mounted: anywhere, or in a container (`where="pods"`). None: still."""
        last = 0
        k = self._dev(dev)
        on = lambda s: [w for w in s[2].get(k, []) if where is None or w.startswith("mnt:")]
        for i, s in enumerate(self.spans):
            if on(s):
                last = self.spans[i + 1][1] if i + 1 < len(self.spans) else None
        return last

    def last(self, app, path, slot="0"):
        """The highest number that the app said it had written there."""
        return max((n for n, *_ in self.wrote.get((app, slot, path), [])), default=0)

    def gap(self, app, path, slot="0", since=0, to=1e12):
        times = [t for _, _, t, _ in self.wrote.get((app, slot, path), []) if since <= t <= to]
        return max((b - a for a, b in zip(times, times[1:])), default=1e9)

    def mark(self):
        """What each volume has by now, for `after`: call it when the machine is off or the containers are gone."""
        said = {}
        for (app, slot, path), lines in self.wrote.items():
            for n, version, *_ in lines:
                k = app, slot, path, self.names.get((app, version, path))
                said[k] = max(n, said.get(k, 0))
        return len(self.starts), said, time.time()

    def after(self, mark, app, version=None):
        """The starts of the app since `mark`."""
        return [s for s in self.starts[mark[0]:] if s.app == app and version in (None, s.version)]

    def good(self, s, mark=None):
        """Why a start is not on its volumes with everything before, or None."""
        want = {"persistent": "ext4", "shared": "nfs4"}
        key = s.app, s.version, s.path
        kind, name = self.kinds.get(key), self.names.get(key)
        if s.fs != want.get(kind):
            return f"{s.name} {s.path} is on {s.fs} {s.source}"
        if s.whole != "whole":
            return f"{s.name} {s.path} has a gap in its {s.lines} lines"
        had = mark[1].get((s.app, s.slot, s.path, name), 0) if mark else 0
        if s.lines < had:
            return f"{s.name} {s.path} has {s.lines} of {had} lines"
        shas = [sha for v, sha in self.made.get((s.app, s.slot, s.path), {}).items() if self.names.get((s.app, v, s.path)) == name]
        if had and shas and s.sha not in shas:
            return f"{s.name} {s.path}: SHA-256 {s.sha[:12]}"
        return None

    def know(self, spec):
        for path, v in spec["volumes"].items():
            self.kinds[spec["id"], spec["env"]["V"], path] = v["type"]
            self.names[spec["id"], spec["env"]["V"], path] = v["name"]
        return spec

    # ── the verdict ────────────────────────────────────────────────────────────────────────────────────────────────
    def check(self, n, what, ok, measured=""):
        self.results[n].append(bool(ok))
        with open(self.out / "results.jsonl", "a") as f:
            f.write(json.dumps({"sentence": n, "what": what, "ok": bool(ok), "measured": str(measured)}) + "\n")
        say(f"({n}) {'ok  ' if ok else 'FAIL'} {what}: {measured}")
        return bool(ok)

    def report(self, error=None):
        lines, state = [], {}
        for n, text in self.sentences.items():
            r = self.results[n]
            state[n] = "NOT OBSERVED" if not r else "PASS" if all(r) else "FAIL"
            if error is not None and state[n] == "PASS":
                state[n] = "NOT OBSERVED"
            lines.append(f"({n}) {state[n]:12} {sum(r)}/{len(r)} {text}")
        if self.control:
            good = all(state[n] == "FAIL" for n in self.control)
            lines.append(f"CONTROL {'failed as it must' if good else 'DID NOT FAIL: the check is wrong'}: "
                         + ", ".join(f"({n}) {state[n]}" for n in sorted(self.control)))
        else:
            good = all(s == "PASS" for s in state.values())
            lines.append("ALL PASS" if good else "NOT PASSED")
        lines.append(f"took {time.time() - self.began:.0f} s, load up to {max(self.loads, default=0):.1f}, half of the time over {sorted(self.loads or [0])[len(self.loads) // 2]:.1f}")
        (self.out / "summary.txt").write_text("\n".join(lines) + "\n")
        print("\n".join(lines), flush=True)
        self.passed = good


def main(run, sentences, control, disks, name):
    """`check.py BINARY OUT [--control]`: 0 when every sentence passed, or the control failed what it has to."""
    args = [a for a in sys.argv[1:] if a != "--control"]
    if len(args) != 2:
        sys.exit(f"usage: {sys.argv[0]} BINARY OUT [--control]")
    controls = "--control" in sys.argv
    kit = Kit(name + ("c" if controls else ""), args[0], args[1], disks, sentences, control if controls else ())
    with kit:
        run(kit, controls)
    sys.exit(0 if kit.passed else 1)
