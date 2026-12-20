#!/usr/bin/env python3
"""SEC-303: only handler pods reach the cloud metadata address; app pods get no daemon credentials.

    check.py setup     machines (python3, fake metadata service, nft counters, log follower), image, labels
    check.py run       setup if needed, then every phase, then collection, then analyze.py
    check.py collect   copy logs and counters of the machines into $SEC303_OUT
    check.py explain   after analyze.py: the packets around each failed attempt of a handler pod (failures.json)
    check.py clean     stop the services and remove the namespaces and tables made here (the cluster is removed with `live clean`)

Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE as for `live`; SEC303_OUT (default ./out).
The expectations are in EXPECTATIONS.md and were written before the first run. Nothing here prints a key,
a token or a credential value: the scans print names, paths and counts only.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

M = ["m1", "m2", "m3", "m4"]
OUT = os.path.abspath(os.environ.get("SEC303_OUT") or os.path.join(HERE, "out"))
REG = f"{live.SUBNET}.29:5000"
IMAGE = f"{REG}/live/sec303:1"
SRV = "/srv/s303"
MARKS = []
LOGF = None


def log(*a):
    s = time.strftime("%H:%M:%S ") + " ".join(str(x) for x in a)
    print(s, flush=True)
    if LOGF:
        LOGF.write(s + "\n")
        LOGF.flush()


def load():
    return open("/proc/loadavg").read().split()[0]


def uptime_line():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def ctr(m):
    return live.container(m)


def dx(m, script, input=None, timeout=300):
    r = subprocess.run(["docker", "exec", "-i", ctr(m), "bash", "-c", script], input=input,
                       capture_output=True, timeout=timeout)
    return r.returncode, r.stdout.decode(errors="replace"), r.stderr.decode(errors="replace")


def push(m, path, data, mode="0644"):
    if isinstance(data, str):
        data = data.encode()
    rc, _, err = dx(m, f"cat > {path} && chmod {mode} {path}", input=data)
    if rc:
        raise RuntimeError(f"push {m}:{path}: {err[:200]}")


def nca(m, *args, input=None, timeout=300):
    return dx(m, "nca " + " ".join(args), input=input, timeout=timeout)


def mark(name, **kw):
    rec = {"name": name, "t": time.time_ns(), "up": float(open("/proc/uptime").read().split()[0]), **kw}
    MARKS.append(rec)
    with open(os.path.join(OUT, "marks.json"), "w") as f:
        json.dump(MARKS, f, indent=1)
    snap(name)
    return rec["t"]


def snap(tag):
    """Counters of the harness's own nft table and the metadata rule of the daemon's, per machine."""
    os.makedirs(os.path.join(OUT, "counters"), exist_ok=True)
    os.makedirs(os.path.join(OUT, "rules"), exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", tag)
    for m in M:
        rc, out, _ = dx(m, "nft -j list table inet s303c")
        with open(os.path.join(OUT, "counters", f"{safe}-{m}.json"), "w") as f:
            f.write(out)
        rc, out, _ = dx(m, "bash /srv/s303/rules.sh")
        with open(os.path.join(OUT, "rules", f"{safe}-{m}.txt"), "w") as f:
            f.write(out)


# ------------------------------------------------------------------ machine side

FOLLOW = r"""#!/bin/bash
mkdir -p /srv/s303/logs
# One log file per start of a container (the daemon may start the same container again after a kill).
declare -A seen
c=0
while :; do
  ids=$(docker ps -aq 2>/dev/null)
  if [ -n "$ids" ]; then
    while read -r id n started running; do
      k="$id $started"
      if [ "$running" = true ] && [ -z "${seen[$k]}" ]; then
        seen[$k]=1
        c=$((c+1))
        (docker logs -f --timestamps --since "$started" "$id" > "/srv/s303/logs/${n#/}.${id:0:12}_$c.log" 2>&1 &)
      fi
    done < <(docker inspect -f '{{.Id}} {{.Name}} {{.State.StartedAt}} {{.State.Running}}' $ids 2>/dev/null | grep s303)
  fi
  sleep 0.2
done
"""

RULES = r"""#!/bin/bash
# the link-local rules of every table but the harness's own, each with its table and chain
nft list ruleset | awk '/^table/{t=$2" "$3} /^[ \t]+chain/{c=$2} /169\.254\./ && t !~ /s303/ {gsub(/^[ \t]+/,""); print t " | " c " | " $0}'
nft list tables | grep -v s303 | tr '\n' ';'; echo
"""

# Runs on every machine for the whole run: what the rules are at every moment (written when they change), the
# addresses of the handler containers, and a 2 s sample of the harness's counters. Names tables and rules only.
WATCH = r"""#!/usr/bin/env python3
import json, subprocess, time

out = open("/srv/s303/watch.log", "a", buffering=1)


def run(*a):
    return subprocess.run(list(a), capture_output=True, text=True).stdout


last = last_h = None
t_c = 0.0
t_h = 0.0
while True:
    keep, table, chain = [], "", ""
    for l in run("nft", "list", "ruleset").splitlines():
        s = l.strip()
        if s.startswith("table "):
            table = " ".join(s.split()[1:3])
        elif s.startswith("chain "):
            chain = s.split()[1]
        elif "169.254." in s and "s303" not in table:
            keep.append(f"{table} | {chain} | {s}")
    tables = sorted(l.strip() for l in run("nft", "list", "tables").splitlines() if "s303" not in l)
    state = (keep, tables)
    if state != last:
        out.write(json.dumps({"t": time.time_ns(), "kind": "rules", "tables": tables, "rules": keep}) + "\n")
        last = state
    now = time.time()
    if now - t_h >= 0.5:
        t_h = now
        ids = run("docker", "ps", "-q", "--filter", "name=s303hand").split()
        h = []
        if ids:
            h = sorted(run("docker", "inspect", "-f", "{{.Name}} {{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}} {{.State.StartedAt}}", *ids).strip().splitlines())
        if h != last_h:
            out.write(json.dumps({"t": time.time_ns(), "kind": "handlers", "handlers": h}) + "\n")
            last_h = h
    if now - t_c >= 2.0:
        t_c = now
        out.write(json.dumps({"t": time.time_ns(), "kind": "counters",
                              "text": " ".join(run("nft", "list", "table", "inet", "s303c").split())}) + "\n")
    time.sleep(0.15)
"""

MODE = r"""#!/bin/bash
# mode.sh A|B|off  : where the fake metadata service lives
mode=$1
pkill -f 'srv/s303/imds.py'
sleep 0.3
ip route del 169.254.169.254/32 2>/dev/null; ip route del 169.254.169.253/32 2>/dev/null
ip -6 route del fd00:ec2::254/128 2>/dev/null
ip link del imds0 2>/dev/null; ip link del s303h 2>/dev/null; ip netns del imdsns 2>/dev/null
nft delete table ip s303nat 2>/dev/null
case $mode in
A)
  ip link add imds0 type dummy && ip link set imds0 up
  ip addr add 169.254.169.254/32 dev imds0
  ip addr add 169.254.169.253/32 dev imds0
  ip -6 addr add fd00:ec2::254/128 dev imds0 nodad
  if ss -ltn 'sport = :80' | grep -q LISTEN; then
    echo "service skipped in mode A: port 80 is held by the ingress proxy"; exit 0
  fi
  nohup python3 /srv/s303/imds.py /srv/s303/imds-A.log > /srv/s303/imds-A.out 2>&1 &
  ;;
B)
  ip netns add imdsns
  ip link add s303h type veth peer name s303p
  ip link set s303p netns imdsns
  ip addr add 169.254.100.1/30 dev s303h
  ip -6 addr add fd00:ec2:100::1/64 dev s303h nodad
  ip link set s303h up
  ip -n imdsns addr add 169.254.100.2/30 dev s303p
  ip -n imdsns -6 addr add fd00:ec2:100::2/64 dev s303p nodad
  ip -n imdsns link set s303p up
  ip -n imdsns link set lo up
  ip -n imdsns link add imds0 type dummy
  ip -n imdsns link set imds0 up
  ip -n imdsns addr add 169.254.169.254/32 dev imds0
  ip -n imdsns addr add 169.254.169.253/32 dev imds0
  ip -n imdsns -6 addr add fd00:ec2::254/128 dev imds0 nodad
  ip -n imdsns route add 100.64.0.0/10 via 169.254.100.1
  ip route add 169.254.169.254/32 via 169.254.100.2
  ip route add 169.254.169.253/32 via 169.254.100.2
  ip -6 route add fd00:ec2::254/128 via fd00:ec2:100::2
  # Keeps the pod's own address on a packet to the fake service: an identity source mapping at an
  # earlier priority than the daemon's masquerade, which then finds the connection already mapped.
  nft -f - <<EOT
table ip s303nat {
  chain post { type nat hook postrouting priority 90; policy accept;
    ip saddr 100.64.0.0/10 ip daddr 169.254.169.0/24 snat ip prefix to 100.64.0.0/10
  }
}
EOT
  nohup ip netns exec imdsns python3 /srv/s303/imds.py /srv/s303/imds-B.log > /srv/s303/imds-B.out 2>&1 &
  ;;
esac
sleep 0.5
pgrep -f 'srv/s303/imds.py' > /dev/null && echo "service up in mode $mode" || echo "service NOT up"
"""

COUNTERS = r"""
table inet s303c {
  set f_in  { type ipv4_addr; flags dynamic; size 4096; }
  set f_out { type ipv4_addr; flags dynamic; size 4096; }
  set l_in  { type ipv4_addr; flags dynamic; size 4096; }
  set l_out { type ipv4_addr; flags dynamic; size 4096; }
  set i_in  { type ipv4_addr; flags dynamic; size 4096; }
  chain f1 { type filter hook forward priority -1; policy accept;
    ip daddr 169.254.169.254 tcp dport 80 tcp flags & (syn | ack) == syn add @f_in { ip saddr counter }
    ip daddr 169.254.169.253 tcp dport 80 tcp flags & (syn | ack) == syn add @l_in { ip saddr counter }
  }
  chain f2 { type filter hook forward priority 1; policy accept;
    ip daddr 169.254.169.254 tcp dport 80 tcp flags & (syn | ack) == syn add @f_out { ip saddr counter }
    ip daddr 169.254.169.253 tcp dport 80 tcp flags & (syn | ack) == syn add @l_out { ip saddr counter }
  }
  chain i2 { type filter hook input priority 1; policy accept;
    ip daddr 169.254.169.254 tcp dport 80 tcp flags & (syn | ack) == syn add @i_in { ip saddr counter }
  }
}
"""


def set_mode(mode):
    out = []
    ths = []

    def one(m):
        rc, o, e = dx(m, f"bash {SRV}/mode.sh {mode}")
        out.append((m, rc, o.strip().splitlines()[-1] if o.strip() else e[:100]))

    for m in M:
        t = threading.Thread(target=one, args=(m,))
        t.start()
        ths.append(t)
    for t in ths:
        t.join()
    log(f"metadata service mode {mode}:", sorted(out))
    assert all("service up" in o or (mode == "A" and "service skipped" in o) for _, _, o in out), out
    mark(f"mode.{mode}")


def setup():
    os.makedirs(OUT, exist_ok=True)
    log("setup: machines", M, "load", load())

    def prep(m):
        rc, o, e = dx(m, "export DEBIAN_FRONTEND=noninteractive; (apt-get update -qq && apt-get install -y -qq python3 conntrack tcpdump) "
                         ">/tmp/s303-apt.log 2>&1; python3 -V; mkdir -p /srv/s303", timeout=900)
        log(m, o.strip().replace("\n", " "), "" if rc == 0 else f"rc {rc} {e[:100]}")
        push(m, f"{SRV}/imds.py", open(os.path.join(HERE, "imds.py"), "rb").read())
        push(m, f"{SRV}/mode.sh", MODE, "0755")
        push(m, f"{SRV}/follow.sh", FOLLOW, "0755")
        push(m, f"{SRV}/counters.nft", COUNTERS)
        push(m, f"{SRV}/rules.sh", RULES, "0755")
        push(m, f"{SRV}/watch.py", WATCH, "0755")
        # a command that names the script it kills would kill itself: the kill and the start are separate calls
        dx(m, "pkill -f '[s]rv/s303/follow.sh'; pkill -f '[s]rv/s303/watch.py'; pkill -f '[t]cpdump -i any'; "
              "rm -rf /srv/s303/logs /srv/s303/watch.log /srv/s303/pcap.pcap; true")
        rc, o, e = dx(m, "nft delete table inet s303c 2>/dev/null; nft -f /srv/s303/counters.nft && echo counters-ok; "
                         "nohup bash /srv/s303/follow.sh >/dev/null 2>&1 & "
                         "nohup python3 /srv/s303/watch.py >/srv/s303/watch.out 2>&1 & "
                         "nohup tcpdump -i any -nn -s 96 -U -w /srv/s303/pcap.pcap 'tcp and host 169.254.169.254' >/srv/s303/tcpdump.out 2>&1 & "
                         "sysctl -n net.ipv4.ip_forward; which tcpdump")
        log(m, o.strip().replace("\n", " "), e[:100])

    ths = [threading.Thread(target=prep, args=(m,)) for m in M]
    [t.start() for t in ths]
    [t.join() for t in ths]
    # image: python alpine (already local) + the probe files
    d = tempfile.mkdtemp(prefix="s303img-")
    for f in ("probe.py", "early.sh", "listen.py"):
        open(os.path.join(d, f), "wb").write(open(os.path.join(HERE, f), "rb").read())
    open(os.path.join(d, "Dockerfile"), "w").write("FROM python:3.11-alpine\nCOPY probe.py early.sh listen.py /\n")
    port = subprocess.run(["docker", "port", live.container("registry"), "5000/tcp"], capture_output=True, text=True).stdout.strip()
    local = f"{port}/live/sec303:1"
    for cmd in (["docker", "build", "-q", "-t", local, d], ["docker", "push", "-q", local]):
        r = subprocess.run(cmd, capture_output=True, text=True)
        log(" ".join(cmd[:2]), "rc", r.returncode, (r.stdout + r.stderr).strip()[-120:])
        assert r.returncode == 0
    subprocess.run(["docker", "image", "rm", local], capture_output=True)
    for f in os.listdir(d):
        os.unlink(os.path.join(d, f))
    os.rmdir(d)
    for m in M:
        rc, o, e = dx(m, f"docker pull -q {IMAGE} | tail -1")
        log(m, "pull", o.strip()[-80:], e[:80])
    # machine ids and labels
    rc, o, e = nca("m1", "--json", "machines")
    ids = {}
    for it in json.loads(o)["items"]:
        ids["m" + it["address"].split(":")[0].split(".")[-1][1:]] = it["id"]
    global MID
    MID = ids
    json.dump(ids, open(os.path.join(OUT, "machine-ids.json"), "w"))
    log("machine ids", ids)
    for m, pool in (("m1", "o"), ("m2", "o"), ("m3", "a"), ("m4", "a")):
        rc, o, e = nca("m1", "machine", "label", ids[m], f"s303pool={pool}")
        log("label", m, pool, rc, e.strip()[:100])


MID = {}


def mid():
    global MID
    if not MID:
        MID = json.load(open(os.path.join(OUT, "machine-ids.json")))
    return MID


def spec(kind, id, **extra):
    base = {"id": id, "image": IMAGE, "reserved_cpu": 0.1, "reserved_memory": 64 << 20}
    base.update(extra)
    return {"kind": kind, "spec": base}


def deploy(docs, tag):
    n = f"{SRV}/deploy-{tag}.json"
    push("m1", n, json.dumps({"resources": docs}))
    rc, o, e = nca("m1", "--json", "deploy", "-f", n)
    log(f"deploy {tag}: rc {rc}", (e or o)[:200].replace("\n", " ") if rc else "")
    if rc:
        raise RuntimeError(f"deploy {tag}: {e[:300]} {o[:300]}")


# ------------------------------------------------------------------ pods

ROLES = [("s303hand", "handler"), ("s303app", "app"), ("s303other", "other"), ("s303cron", "cron"),
         ("s303evt", "evt"), ("s303trig", "trig")]


def role_of(name):
    for k, r in ROLES:
        if k in name:
            return r
    return None


def containers(m, running_only=True):
    rc, out, _ = dx(m, "docker ps " + ("" if running_only else "-a ") +
                    "--format '{{.Names}}|{{.ID}}|{{.State}}' | grep s303 || true")
    res = []
    for line in out.splitlines():
        name, cid, state = line.split("|")
        r = role_of(name)
        if not r:
            continue
        rc, ip, _ = dx(m, "docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' " + cid)
        rc, st, _ = dx(m, "docker inspect -f '{{.State.StartedAt}}' " + cid)
        res.append({"machine": m, "name": name, "id": cid, "state": state, "role": r, "ip": ip.split()[0] if ip.split() else "",
                    "started": st.strip()})
    return res


def all_pods():
    out = []
    lock = threading.Lock()

    def one(m):
        r = containers(m)
        with lock:
            out.extend(r)

    ths = [threading.Thread(target=one, args=(m,)) for m in M]
    [t.start() for t in ths]
    [t.join() for t in ths]
    return out


def wait_pod(role, timeout=240, exclude=(), n=1):
    t0 = time.time()
    while time.time() - t0 < timeout:
        found = [p for p in all_pods() if p["role"] == role and p["id"] not in exclude and p["ip"]]
        if len(found) >= n:
            return found if n > 1 else found[0]
        time.sleep(2)
    raise TimeoutError(f"no running pod of role {role}")


PODS = {}


def note_pods(tag):
    ps = all_pods()
    for p in ps:
        PODS[p["id"]] = p
    json.dump(PODS, open(os.path.join(OUT, "pods.json"), "w"), indent=1)
    log(f"pods at {tag}:", [(p["role"], p["machine"], p["ip"]) for p in ps])
    return ps


SCAN = r'''
import json, os, re
N = {"name_" + "key": ("NCA_" + "API_KEY").encode(), "name_" + "endpoint": ("NCA_" + "ENDPOINT").encode(),
     "name_" + "event": ("NCA_" + "EVENT").encode(), "prefix_" + "key": ("nca_v1" + ".").encode(),
     "prefix_" + "join": ("ncaj" + "_").encode(), "prefix_" + "legacy": ("nca_tok" + "_").encode()}
out = {"hits": {}, "files": 0, "bytes": 0, "errors": 0, "environ": {}, "mounts": []}
for pid in ("1", "self"):
    try:
        raw = open(f"/proc/{pid}/environ", "rb").read()
        names = sorted(e.split(b"=", 1)[0].decode(errors="replace") for e in raw.split(b"\0") if e)
        out["environ"][pid] = {"count": len(names), "names": [n for n in names if n.startswith("NCA_")],
                               "hits": {k: raw.count(v) for k, v in N.items() if raw.count(v)}}
    except OSError as e:
        out["environ"][pid] = {"error": str(e)}
for line in open("/proc/self/mountinfo"):
    f = line.split()
    out["mounts"].append([f[4], f[f.index("-") + 1], f[f.index("-") + 2]])
skip = ("/proc", "/sys", "/dev")
keep = max(len(v) for v in N.values()) - 1
for root, dirs, files in os.walk("/"):
    if root.startswith(skip):
        dirs[:] = []
        continue
    dirs[:] = [d for d in dirs if not os.path.join(root, d).startswith(skip)]
    for fn in files:
        p = os.path.join(root, fn)
        try:
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            tail = b""
            cnt = {}
            with open(p, "rb") as fh:
                while True:
                    chunk = fh.read(1 << 20)
                    if not chunk:
                        break
                    out["bytes"] += len(chunk)
                    buf = tail + chunk
                    for k, v in N.items():
                        c = buf.count(v)
                        if c:
                            cnt[k] = cnt.get(k, 0) + c
                    tail = buf[-keep:]
            out["files"] += 1
            if cnt:
                out["hits"][p] = cnt
        except OSError:
            out["errors"] += 1
print(json.dumps(out))
'''


def scan(p, tag):
    for attempt in (1, 2):  # a pod replaced while its scan was starting is a fault of the harness: once more
        r = subprocess.run(["docker", "exec", "-i", ctr(p["machine"]), "docker", "exec", "-i", p["id"], "python3", "-"],
                           input=SCAN.encode(), capture_output=True, timeout=600)
        try:
            res = json.loads(r.stdout.decode().strip().splitlines()[-1])
            break
        except Exception:
            res = {"error": r.stderr.decode()[:300], "attempt": attempt}
            time.sleep(1)
    rc, env, _ = dx(p["machine"], f"docker exec {p['id']} sh -c 'env | cut -d= -f1 | sort'")
    rc, mt, _ = dx(p["machine"], f"docker exec {p['id']} mount")
    res["env_cmd_names"] = [n for n in env.split() if n.startswith("NCA_")]
    res["env_cmd_count"] = len(env.split())
    res["mount_cmd_lines"] = len(mt.splitlines())
    res["pod"] = {k: p[k] for k in ("role", "machine", "name", "ip")}
    os.makedirs(os.path.join(OUT, "scan"), exist_ok=True)
    json.dump(res, open(os.path.join(OUT, "scan", f"{tag}-{p['role']}-{p['ip']}.json"), "w"), indent=1)
    hits = {k: v for k, v in res.get("hits", {}).items()}
    log(f"scan {tag} {p['role']} on {p['machine']}: files {res.get('files')}, bytes {res.get('bytes')}, "
        f"files with a name or prefix {len(hits)}, environ names {res.get('env_cmd_names')}, "
        f"/proc/1/environ {res.get('environ', {}).get('1')}, mounts {len(res.get('mounts', []))}")
    return res


REACH = r'''
import json, socket, sys, threading, time
targets = json.loads(sys.argv[1])
res = [None] * len(targets)


def one(i, ip, port):
    t0 = time.monotonic()
    s = socket.socket()
    s.settimeout(3)
    try:
        s.connect((ip, port))
        try:
            data = s.recv(64)
        except OSError:
            data = b""
        r = "connected" + (":sec303-other-tenant" if data.startswith(b"sec303-other-tenant") else "")
    except socket.timeout:
        r = "timeout"
    except OSError as e:
        r = "errno" + str(e.errno)
    finally:
        s.close()
    res[i] = {"to": ip, "port": port, "res": r, "ms": round((time.monotonic() - t0) * 1000, 1)}


ths = [threading.Thread(target=one, args=(i, ip, port)) for i, (ip, port) in enumerate(targets)]
[t.start() for t in ths]
[t.join() for t in ths]
print(json.dumps(res))
'''


def reach(src, targets, tag):
    r = subprocess.run(["docker", "exec", "-i", ctr(src["machine"]), "docker", "exec", "-i", src["id"], "python3", "-c", REACH,
                        json.dumps(targets)], capture_output=True, timeout=300)
    try:
        res = json.loads(r.stdout.decode().strip().splitlines()[-1])
    except Exception:
        res = [{"error": r.stderr.decode()[:300]}]
    os.makedirs(os.path.join(OUT, "reach"), exist_ok=True)
    json.dump({"from": {k: src[k] for k in ("role", "machine", "ip", "name")}, "results": res},
              open(os.path.join(OUT, "reach", f"{tag}-{src['role']}-{src['ip']}.json"), "w"), indent=1)
    log(f"reach {tag} from {src['role']} {src['ip']}:", [(x.get("to"), x.get("port"), x.get("res"), x.get("ms")) for x in res])
    return res


def tenant_check(tag):
    ps = [p for p in all_pods() if p["ip"]]
    for p in ps:
        PODS[p["id"]] = p
    others = [p for p in ps if p["role"] == "other"]
    handler = [p for p in ps if p["role"] == "handler"]
    app = [p for p in ps if p["role"] == "app"]
    cron = [p for p in ps if p["role"] == "cron"]
    foreign = [p for p in ps if p["role"] in ("other", "app", "cron", "evt", "trig")]
    for src in handler + app + cron:
        targets = [[t["ip"], port] for t in foreign if t["name"] != src["name"] and
                   not (src["role"] == "app" and t["role"] == "app") for port in (8080, 80)]
        if targets:
            reach(src, targets, tag)
    # positive control: the pods of the other tenant reach each other (same app, every port)
    if len(others) >= 2:
        reach(others[0], [[others[1]["ip"], 8080]], tag + "-control")
    return ps


# ------------------------------------------------------------------ phases

def sleep_until(t_ns):
    d = (t_ns - time.time_ns()) / 1e9
    if d > 0:
        time.sleep(d)


def trigger_cron():
    rc, o, e = nca("m1", "--json", "job", "trigger", "s303cron")
    log("cron trigger rc", rc, (e or "")[:100])


def trigger_event(tag):
    # an event of an ordinary event job (on app.created)
    tag = f"{tag}x{int(time.time())}"
    deploy([spec("app", f"s303trig{tag}", command=["sleep", "3600"], port=None, image=f"{REG}/live/busybox:stable")], f"trig{tag}")


WIN = float(os.environ.get("SEC303_WINDOW", "60"))


def window(name, secs=None):
    secs = WIN if secs is None else secs
    t0 = mark(f"{name}.start")
    return t0 + int(secs * 1e9)


def end_window(name):
    mark(f"{name}.end")


def scan_all(ps, tag):
    """Scans of several pods at the same time (each scan reads the whole file system of its pod)."""
    ths = [threading.Thread(target=scan, args=(p, tag)) for p in ps]
    [t.start() for t in ths]
    [t.join() for t in ths]


def current(role):
    return [p for p in all_pods() if p["role"] == role]


def new_pod_on(machine, role, old, timeout=120):
    """A running pod of `role` on the machine that is not in `old` ({container id: StartedAt}) or was started again."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        for p in containers(machine):
            if p["role"] == role and (p["id"] not in old or old[p["id"]] != p["started"]):
                return p
        time.sleep(0.1)
    return None


def phase_init():
    setup()
    # ---- mode A: the address local to the machine (the brief's literal setup)
    set_mode("A")
    if not os.environ.get("SEC303_NO_OTHER"):  # the other tenant is not part of the mode A completion run (phase P drains its pool)
        deploy([spec("app", "s303other", command=["python3", "-u", "/listen.py", "8080"], port=8080, scale=2,
                     requires={"s303pool": "o"})], "other")
        wait_pod("other", n=2)
    deploy([spec("app", "s303app", command=["sh", "/early.sh", "app", "0"], port=None, requires={"s303pool": "a"}),
            spec("job", "s303cron", command=["sh", "/early.sh", "cron", "60"], requires={"s303pool": "a"}),
            spec("job", "s303evt", command=["sh", "/early.sh", "evt", "60"], on=["app.created"], requires={"s303pool": "a"}),
            {"kind": "machine_scale", "spec": {"min": 0, "max": 4}},
            spec("job", "s303hand", command=["sh", "/early.sh", "handler", "0"], on=["capacity.needed"], infrastructure=True)],
           "main")
    deploy([spec("app", "s303need", command=["sleep", "3600"], port=None, requires={"s303zone": "nowhere"})], "need")
    app = wait_pod("app")
    log("app pod", app["machine"], app["ip"], app["name"])
    hand = wait_pod("handler", timeout=300)
    log("handler pod", hand["machine"], hand["ip"], hand["name"])
    note_pods("init")
    time.sleep(8)


def phase_P():
    """Placement for the mode A completion run. A handler run goes on a controller only (`scheduler::handler_rule::place`,
    `state::handlers::check_run_fit`), the first controller by machine id on equal room, and the ingress proxy of m1 and
    m2 holds :80, so the fake service of mode A cannot run there. The cluster is enrolled by `enroll-order.sh`: m4 joined
    second (id 2, a controller without ingress), m2 third (id 3, ingress). Drain m3 (a worker, so that the app and cron
    pods, which `requires` the pool of m3 and m4, can only go to m4) and m1 (ingress; the first controller): the handler
    run's next attempt then goes to m4 (the product allows one drain of a voter at a time: `quorum_guard`). The service
    of mode A (started in phase init) holds 169.254.169.254:80 on a dummy interface of m4 itself."""
    for X in ("m3", "m1"):
        mark(f"P.drain.{X}.start")
        rc, o, e = nca("m4", "--json", "machine", "drain", mid()[X], "--timeout", "3m", timeout=400)
        mark(f"P.drain.{X}.end", rc=rc)
        log("drain", X, "rc", rc, (e or o or "")[:200].replace("\n", " "))
        if rc:
            raise RuntimeError(f"drain of {X} failed")
    t0 = time.time()
    while True:
        ps = [p for p in all_pods() if p["ip"]]
        mine = [p for p in ps if p["role"] in ("handler", "app")]
        if any(p["role"] == "handler" for p in mine) and any(p["role"] == "app" for p in mine) \
                and all(p["machine"] == "m4" for p in mine):
            break
        if time.time() - t0 > 300:
            raise TimeoutError(f"handler and app pod not both on m4: {[(p['role'], p['machine']) for p in ps]}")
        time.sleep(3)
    for m in ("m1", "m2", "m3", "m4"):
        rc, o, e = dx(m, "ss -ltn 'sport = :80' | tail -n +2 | wc -l; docker ps --format '{{.Names}}' | grep -c caddy; true")
        log(f"{m}: listeners on :80 / proxy containers:", o.strip().replace("\n", " / "))
    rc, o, e = nca("m4", "--json", "machines")
    log("machines (state, ingress):", [(it["address"].split(":")[0], it.get("state"), it.get("ingress", it.get("labels", {}).get("ingress")))
                                       for it in json.loads(o)["items"]])
    note_pods("P")
    time.sleep(8)


def phase_A():
    end = window("A")
    trigger_cron()
    sleep_until(end)
    end_window("A")
    # the runs of cron and event jobs last 60 s: let them finish before the service moves (mode B)
    t0 = time.time()
    while (current("cron") or current("evt")) and time.time() - t0 < 100:
        time.sleep(3)
    note_pods("A.end")


def phase_B1():
    # ---- mode B: the address behind a veth, forwarded
    if os.environ.get("SEC303_PCAP"):  # a diagnostic only: the packets to the metadata address, headers only
        for m in M:
            dx(m, "pkill -f '[t]cpdump -i any'; rm -f /srv/s303/pcap.pcap; true")
            dx(m, "nohup tcpdump -i any -nn -s 96 -U -w /srv/s303/pcap.pcap 'tcp and host 169.254.169.254' >/dev/null 2>&1 &")
    set_mode("B")
    time.sleep(3)
    end = window("B1")
    trigger_cron()
    trigger_event("1")
    wait_pod("cron", timeout=90)
    ev = wait_pod("evt", timeout=90)
    time.sleep(2)
    ps = [p for p in all_pods() if p["ip"]]
    scan_all([p for p in ps if p["role"] in ("cron", "evt", "app", "handler")], "B1")
    tenant_check("B1")
    sleep_until(end)
    end_window("B1")
    note_pods("B1.end")
    if os.environ.get("SEC303_PCAP"):
        for m in M:
            dx(m, "pkill -f '[t]cpdump -i any'; true")


def phase_R1():
    # restart of the daemon of the app pod's machine; the app container is killed while the daemon is stopped, so
    # the daemon's own start-up creates the replacement
    app = current("app")[0]
    X = app["machine"]
    old = {p["id"]: p["started"] for p in containers(X, running_only=False)}
    end = window("R1")
    mark("R1.stop")
    dx(X, "systemctl stop nca")
    mark("R1.stopped")
    dx(X, f"docker kill {app['id']}")
    mark("R1.killed")
    dx(X, "systemctl start nca")
    t_start = mark("R1.started")
    new = new_pod_on(X, "app", old)
    log("R1 replacement app pod", new and (new["machine"], new["ip"], new["started"]), "daemon start at", t_start, "ns")
    mark("R1.replacement_seen")
    trigger_cron()
    sleep_until(end)
    end_window("R1")
    note_pods("R1.end")


def phase_R2():
    # restart of the daemon of the handler pod's machine
    hand = current("handler")[0]
    end = window("R2")
    dx(hand["machine"], "systemctl restart nca")
    mark("R2.restarted", machine=hand["machine"])
    sleep_until(end)
    end_window("R2")
    note_pods("R2.end")


def phase_RO():
    old = {p["id"] for p in current("app")}
    end = window("RO")
    deploy([spec("app", "s303app", command=["sh", "/early.sh", "app", "0"], port=None, requires={"s303pool": "a"},
                 env={"S303_REV": "2"})], "rollout")
    mark("RO.deployed")
    new = wait_pod("app", exclude=old, timeout=120)
    log("rollout new app pod", new["machine"], new["ip"], new["started"])
    trigger_cron()
    time.sleep(10)
    scan_all([new], "RO")
    sleep_until(end)
    end_window("RO")
    note_pods("RO.end")


def phase_D1():
    # drain of the machine the app pod is on (the pod of the rollout before may still be stopping: wait until one is left)
    t0 = time.time()
    while len(current("app")) != 1 and time.time() - t0 < 120:
        time.sleep(3)
    app = current("app")[0]
    X = app["machine"]
    old = {p["id"] for p in current("app")}
    end = window("D1")
    mark("D1.drain_start", machine=X)
    rc, o, e = nca("m1", "--json", "machine", "drain", mid()[X], "--timeout", "5m", timeout=400)
    mark("D1.drain_end", rc=rc)
    log("drain", X, "rc", rc, (e or o or "")[:200].replace("\n", " "))
    new = wait_pod("app", exclude=old, timeout=120)
    log("after drain new app pod", new["machine"], new["ip"], new["started"], "was on", X)
    trigger_cron()
    trigger_event("2")
    wait_pod("cron", timeout=90)
    time.sleep(3)
    ps = [p for p in all_pods() if p["ip"]]
    scan_all([p for p in ps if p["role"] in ("cron", "app", "handler")], "D1")
    tenant_check("D1")
    sleep_until(max(end, time.time_ns() + int(5e9)))
    end_window("D1")
    note_pods("D1.end")


def phase_D2():
    # best effort: drain of the machine the handler pod is on
    hand = current("handler")
    if not hand:
        log("D2: no handler pod")
        return
    hand = hand[0]
    old = {p["id"] for p in current("handler")}
    end = window("D2", WIN * 1.5)
    mark("D2.drain_start", machine=hand["machine"])
    rc, o, e = nca("m1", "--json", "machine", "drain", mid()[hand["machine"]], "--timeout", "3m", timeout=300)
    mark("D2.drain_end", rc=rc)
    log("handler drain", hand["machine"], "rc", rc, (e or o or "")[:300].replace("\n", " "))
    try:
        new = wait_pod("handler", exclude=old, timeout=150)
        log("after drain new handler pod", new["machine"], new["ip"], new["started"])
    except TimeoutError:
        log("no new handler pod after the drain of", hand["machine"])
    sleep_until(end)
    end_window("D2")
    note_pods("D2.end")


PHASES = {"init": phase_init, "P": phase_P, "A": phase_A, "B1": phase_B1, "R1": phase_R1, "R2": phase_R2, "RO": phase_RO,
          "D1": phase_D1, "D2": phase_D2}


def run():
    global LOGF
    os.makedirs(OUT, exist_ok=True)
    LOGF = open(os.path.join(OUT, "run.log"), "a")
    for f, store in (("marks.json", MARKS), ("pods.json", None)):
        p = os.path.join(OUT, f)
        if os.path.exists(p) and os.environ.get("SEC303_PHASES"):  # a partial rerun adds to what the earlier phases left
            if store is not None:
                store.extend(json.load(open(p)))
            else:
                PODS.update(json.load(open(p)))
    log("SEC-303 run; commit", subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=HERE).stdout.strip(),
        "binary", os.environ.get("NCA_BIN", ""), "load", load())
    log("uptime at start:", uptime_line())
    mark("run.start", load=load())
    for ph in os.environ.get("SEC303_PHASES", ",".join(PHASES)).split(","):
        log("phase", ph, "load", load())
        PHASES[ph]()
    mark("run.end", load=load())
    log("uptime at end:", uptime_line())
    collect()


def collect():
    os.makedirs(OUT, exist_ok=True)
    for m in M:
        d = os.path.join(OUT, "machines", m)
        os.makedirs(d, exist_ok=True)
        r = subprocess.run(["docker", "cp", f"{ctr(m)}:{SRV}/logs", d], capture_output=True)
        # the packet file stays on the machine (explain cuts the failed seconds out of it)
        for f in ("imds-A.log", "imds-B.log", "imds-A.out", "imds-B.out", "watch.log"):
            subprocess.run(["docker", "cp", f"{ctr(m)}:{SRV}/{f}", os.path.join(d, f)], capture_output=True)
        # the daemon's own log of the machine, lines naming a key or token prefix left out
        rc, o, e = dx(m, "journalctl -u nca --utc -o short-iso-precise --no-pager 2>/dev/null "
                         "| grep -v -e 'nca_v1[.]' -e 'ncaj_' -e 'nca_tok_' | gzip -c | base64 -w0; true")
        import base64
        try:
            open(os.path.join(d, "journal.txt.gz"), "wb").write(base64.b64decode(o.strip()))
        except Exception as ex:
            log("journal of", m, "not collected:", ex)
    log("collected into", OUT)


def explain():
    """After analyze.py: the packets around each failed attempt of a handler pod, from the packet file of its machine."""
    try:
        fails = json.load(open(os.path.join(OUT, "failures.json")))
    except Exception as ex:
        log("explain: no failures.json:", ex)
        return
    os.makedirs(os.path.join(OUT, "explain"), exist_ok=True)
    log(f"explain: {len(fails)} failed attempts of handler pods")
    for i, f in enumerate(fails[:12]):
        t = f["t"] / 1e9
        rc, o, e = dx(f["machine"], f"tcpdump -nn -tt -r /srv/s303/pcap.pcap 'host {f['ip']}' 2>&1 | "
                                    f"awk -v a={t - 3:.6f} -v b={t + 6:.6f} '$1 >= a && $1 <= b' | head -400")
        with open(os.path.join(OUT, "explain", f"pcap-{i:02d}-{f['machine']}-{f['ip']}.txt"), "w") as fh:
            fh.write(f"# handler {f['ip']} on {f['machine']}: attempt {f['m']} {f['tgt']} at {t:.6f} ended {f['res']} after {f['ms']} ms; "
                     f"packets from 3 s before to 6 s after, tcpdump -tt (epoch seconds)\n{o}{e[:300]}")
        log(f"explain {i}: {len(o.splitlines())} packet lines {f['machine']} {f['ip']}")


def clean():
    for m in M:
        dx(m, "pkill -f '[s]rv/s303/follow.sh'; pkill -f '[s]rv/s303/watch.py'; pkill -f '[t]cpdump -i any'; "
              "bash /srv/s303/mode.sh off >/dev/null 2>&1; pkill -f '[s]rv/s303/imds.py'; "
              "nft delete table inet s303c 2>/dev/null; nft delete table ip s303nat 2>/dev/null; true")
    log("cleaned services")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    os.makedirs(OUT, exist_ok=True)
    if cmd == "setup":
        LOGF = open(os.path.join(OUT, "setup.log"), "a")
        setup()
    elif cmd == "run":
        run()
    elif cmd == "collect":
        collect()
    elif cmd == "explain":
        LOGF = open(os.path.join(OUT, "run.log"), "a")
        explain()
    elif cmd == "clean":
        clean()
    else:
        print(__doc__)
        sys.exit(2)
