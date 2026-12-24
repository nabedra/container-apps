"""The smoke run of the older records: every observation of the 1.2.6 copies finds its field. It judges nothing about the
product. Runs after FT-026's up.sh and setup.py, so `web.ft026.test` (internal) and `plain.ft026.test` are served.

Usage: observe.py OLD_DIR LIVE_DIR OUT_DIR     (LIVE_PREFIX, LIVE_SUBNET_PREFIX, PYTHONPATH as the runners set them)
"""
import hashlib
import importlib.util
import json
import os
import socket
import ssl
import subprocess
import sys
import time
import types

OLD, LIVEDIR, OUT = sys.argv[1:4]
os.makedirs(OUT, exist_ok=True)
sys.path.insert(0, os.path.join(OLD, "shared"))
sys.path.insert(0, LIVEDIR)
sys.path.insert(0, os.path.join(OLD, "COR-068"))
import live  # noqa: E402


def found(record, what, fn):
    """One observation: OK when it returned something, with what it saw (never a key)."""
    try:
        ok, detail = fn()
    except BaseException as e:  # noqa: BLE001
        ok, detail = False, f"{type(e).__name__}: {e}"
    print(f"{'OK    ' if ok else 'BROKEN'} {record}: {what}: {str(detail)[:300]}", flush=True)


def module(name, path, *argv):
    old, sys.argv = sys.argv, ["x", *argv]
    sys.path.insert(0, os.path.dirname(path))  # as when it is run as a script
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.argv = old


def leaf(machine, name, pem):
    ctx = ssl.create_default_context(cadata=pem)
    with socket.create_connection((live.ip_of(machine), 443), timeout=10) as raw:
        with ctx.wrap_socket(raw, server_hostname=name) as s:
            return hashlib.sha256(s.getpeercert(binary_form=True)).hexdigest()


def mx(m, script, timeout=60):
    return live.mx(m, "sh", "-c", script, check=False, timeout=timeout)


os.makedirs(os.path.join(OUT, "f26"), exist_ok=True)
f26 = module("f26", os.path.join(OLD, "FT-026", "run.py"), os.path.join(OUT, "f26"))
f27 = module("f27", os.path.join(OLD, "FT-027", "run.py"), os.path.join(OUT, "f27"))
ROOT = {}


def root():
    ROOT["pem"] = f27.local_root("m4")
    fp = leaf("m4", "web.ft026.test", ROOT["pem"])
    ROOT["leaf"] = fp
    return True, f"root from GET /v3/certificates verifies the handshake, leaf {fp[:16]}"


found("FT-026/FT-027", "cluster root", root)


def files():
    out = mx("m4", "ls /var/lib/nca-ingress/certificates/*.json | wc -l; stat -c '%a %n' /var/lib/nca-ingress/. "
                   "/var/lib/nca-ingress/certificates /var/lib/nca-ingress/certificates/* /var/lib/nca-ingress/table.json")
    sha = f26.sha_file("m4", f26.LEAF_PATH)
    return sha == ROOT["leaf"], f"leaf of the file {str(sha)[:16]} is the handshake's; {out.split()}"


found("FT-026", "leaf from the certificate file", files)


def sample():
    d = f26.CONTAINER_DIR
    mx("m4", f"rm -rf {d}; mkdir -p {d}")
    subprocess.run(["docker", "cp", os.path.join(OLD, "FT-026", "cfgsample.sh"), f"{live.container('m4')}:{d}/cfgsample.sh"], check=True)
    subprocess.run(["docker", "exec", "-d", live.container("m4"), "bash", f"{d}/cfgsample.sh", d], check=True)
    time.sleep(10)
    mx("m4", f"touch {d}/stop")
    time.sleep(1)
    rows = [l.split() for l in mx("m4", f"cat {d}/samples.txt").splitlines()]
    body = mx("m4", f"cat {d}/bodies/*.json")
    hosts = mx("m4", f"cat {d}/bodies/*.hosts")
    ok = (len(rows) > 10 and all(len(r) == 6 and r[1] == "0" and int(r[5]) > 0 for r in rows) and len({r[2] for r in rows}) == 1
          and "web.ft026.test" in body and "plain.ft026.test" in body and '"pods":[' in hosts)
    return ok, f"{len(rows)} samples, number {rows[-1][5]}, routes {len(json.loads(body)['routes'])}, pods lines {hosts.strip().splitlines()[:2]}"


found("FT-026", "table samples", sample)


def watch():
    w = f27.ConfigWatch("m4")
    r = w.read()
    return bool(r.get("ok")), {k: v for k, v in r.items() if k in ("ok", "rc", "err", "sha256", "routes", "n_routes")}


found("FT-027", "ConfigWatch reads the table", watch)


def units():
    i = f27.inspect_proxy("m4")
    return i["status"] == "running" and len(i["processes"]) == 1, i


found("FT-027", "units and process", units)


def kill():
    before = f27.inspect_proxy("m4")["processes"]
    mx("m4", "systemctl kill -s KILL $(systemctl list-units --plain --no-legend --state=running 'nca-ingress@*' | awk '{print $1}')")
    time.sleep(8)
    after = f27.inspect_proxy("m4")["processes"]
    return bool(after) and after != before, f"before {before} after {after}"


found("FT-027", "a killed process is replaced", kill)


def stop():
    """The watcher of fault B, for a few seconds: stopped, started again by the daemon, stopped again, then left."""
    script = ("while :; do if systemctl is-active --quiet nca-ingress-80.socket || systemctl is-active --quiet nca-ingress-443.socket "
              "|| [ -n \"$(systemctl list-units --plain --no-legend --state=active,activating 'nca-ingress@*')\" ]; then "
              "echo start >>/tmp/starts; " + f27.STOP_INGRESS + "; fi; sleep 0.2; done")
    mx("m4", "rm -f /tmp/starts")
    mx("m4", f27.STOP_INGRESS)
    stopped = f27.inspect_proxy("m4")
    subprocess.run(["docker", "exec", "-d", live.container("m4"), "timeout", "15", "sh", "-c", script], check=True)
    time.sleep(16)
    starts = mx("m4", "wc -l </tmp/starts 2>/dev/null || echo 0").strip()
    t = time.time()
    while time.time() - t < 60 and f27.inspect_proxy("m4")["status"] != "running":
        time.sleep(1)
    again = f27.inspect_proxy("m4")
    served = leaf("m4", "web.ft026.test", ROOT["pem"])
    return (stopped["status"] == "exited" and again["status"] == "running" and served == ROOT["leaf"],
            f"stopped {stopped['status']} {stopped['units']}, daemon started it {starts} times in 15 s, back after {time.time() - t:.1f} s")


found("FT-027", "stopped units, watcher, return", stop)


def held():
    s = socket.create_connection((live.ip_of("m4"), 80), timeout=5)
    time.sleep(0.5)
    out = mx("m4", "ss -Htnp state established '( sport = :80 )'")
    s.close()
    return '"nca' in out, out.strip().splitlines()[:2]


found("COR-083", "ss names the process", held)

found("COR-082", "journal of the ingress units", lambda: (lambda o: (bool(o.strip()), f"{len(o.splitlines())} lines"))(
    mx("m4", "journalctl -u 'nca-ingress*' --utc -o short-precise --no-pager | tail -n 50")))


def file_of(loaded_id):
    return "certificates/" + hashlib.sha256(loaded_id.encode()).hexdigest() + ".json"


def vcert():
    import vcert_more
    me = types.SimpleNamespace(ingress_modes={}, ingress_files={})
    out = vcert_more.More.ingress(me, "m4")
    listed = live.cli("m1", "cert", "list")["items"]
    names = {file_of(("" if c.get("kind") == "uploaded" else "auto-") + c["id"]) for c in listed}
    have = {n for n in me.ingress_files["m4"] if n.startswith("certificates/")}
    control = out.get("control socket", b"")
    ok = (bool(have) and have <= names and b"hello" in control and b"activity" in control.lower()
          and "/var/lib/nca-ingress/table.json" in out and me.ingress_modes["m4"].get("certificates", ("",))[0] == "0o700"
          and all(me.ingress_modes["m4"][n][0] == "0o600" for n in have)
          and any(b"PRIVATE KEY-----\n" in out[f"/var/lib/nca-ingress/{n} (decoded)"] for n in have))
    return ok, (f"files {len(have)}, named by sha256(id) {have <= names}, certificates dir {me.ingress_modes['m4'].get('certificates')}, "
                f"control socket {len(control)} bytes, kinds in cert list {sorted({c.get('kind') for c in listed})}")


found("VCERT-004", "state directory, modes, file name, control socket", vcert)


def uploaded():
    """An uploaded certificate on the ingress: the file VCERT-004 expects, and the key only as the copy decodes it."""
    import vcert_more
    from nabedra_container_apps import App, Route
    import lib
    crt, key = os.path.join(OUT, "up.crt"), os.path.join("/tmp", "up.key")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2",
                    "-subj", "/CN=up.test", "-addext", "subjectAltName=DNS:up.test", "-keyout", key, "-out", crt],
                   check=True, capture_output=True)
    cluster = lib.cluster("m1")
    ident = cluster.certificates.add(crt, key).id
    src = open(os.path.join(OLD, "COR-080", "backend.py")).read()
    cluster.deploy(App("up", image=f"{live.SUBNET}.29:5000/live/py:3.11", command=["python3", "-u", "-c", src], port=8080,
                       health="/__nca_health", env={"APP_NAME": "up"}, routes=[Route("up.test", https=True)],
                       reserved_cpu=0.2, reserved_memory="96Mi", stop_timeout="1s")).wait_ready(timeout="180s")
    time.sleep(3)
    me = types.SimpleNamespace(ingress_modes={}, ingress_files={})
    out = vcert_more.More.ingress(me, "m4")
    name = file_of(ident)
    needle = open(key).read().splitlines()[1][48:].encode()  # past the header all P-256 keys share: its secret; never printed
    hits = sorted(k for k, v in out.items() if needle in v)
    mode = me.ingress_modes["m4"].get(name)
    served = leaf("m4", "up.test", open(crt).read())
    listed = [c["kind"] for c in live.cli("m1", "cert", "list")["items"] if c["id"] == ident]
    os.remove(key)
    only = bool(hits) and all(h.startswith(f"/var/lib/nca-ingress/{name}") for h in hits)
    return (bool(served) and mode == ("0o600", "file") and listed == ["uploaded"] and only,
            f"served; file sha256(id) mode {mode}; kind {listed}; the key found in {len(hits)} views of it and nowhere else: {only}")


found("VCERT-004", "uploaded certificate: file, mode, key only there", uploaded)


def cor080():
    from nabedra_container_apps import App, Route
    import lib
    src = open(os.path.join(OLD, "COR-080", "backend.py")).read()
    lib.cluster("m1").deploy(App("a", image=f"{live.SUBNET}.29:5000/live/py:3.11", command=["python3", "-u", "-c", src], port=8080,
                                 health="/__nca_health", env={"APP_NAME": "a"}, routes=[Route("a.test", https="internal")],
                                 reserved_cpu=0.2, reserved_memory="96Mi", stop_timeout="1s")).wait_ready(timeout="180s")
    c = module("c80", os.path.join(OLD, "COR-080", "run.py"), os.path.join(OUT, "c80"))
    time.sleep(3)
    where, pem = c.local_root("m1")
    sc = leaf("m4", "a.test", pem)
    hit = c.search_storage("m4", "a.test")
    return (bool(sc) and bool(hit["with_name_inside"]),
            f"{where}; a.test verifies; storage: {len(hit['files'])} files, {len(hit['certificates'])} certificates, "
            f"{len(hit['with_name_inside'])} with a.test")


found("COR-080", "root and storage search", cor080)


def cor084():
    text = open(os.path.join(OLD, "COR-084", "run.sh")).read()
    start = text.index("# the one internal root")
    part = text[start:text.index("\ndone\n", start) + 6]
    out = os.path.join(OUT, "c84")
    os.makedirs(out, exist_ok=True)
    subprocess.run(["bash", "-c", part], env={**os.environ, "OUT": out, "D_INT": "a.test"}, check=True, timeout=200)
    pem = open(os.path.join(out, "root-m2.crt")).read()
    return bool(leaf("m4", "a.test", pem)), open(os.path.join(out, "root-m2.txt")).read().splitlines()[:1]


found("COR-084", "root for the clients", cor084)
