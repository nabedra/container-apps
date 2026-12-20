#!/usr/bin/env python3
"""VNET-001: the seven steps of the record, against the machines `run.sh up` started.

Run by `run.sh check` (environment: VNET_WORK, VNET_OUT, VNET_PREFIX, VNET_SUBNET). It reads the received usage
batches from the receiver in the client host, drives the transfers from inside the pods (`docker exec` in the pod's
container, so the bytes leave and enter the pod's own address) and from the client host, and prints for each step
the growth of the quantities the record names, taken from the received records, next to the record's bounds.
It judges nothing: "in bounds" / "OUT OF BOUNDS" only compares a number with the record's bound.

Growth of a quantity for an app = the sum of that quantity over the records of the app that arrived after the
snapshot taken just before the transfer, read when at least two more reports have arrived after the transfer ended.
"""

import json
import os
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, *[".."] * 6))
sys.path.insert(0, os.path.join(ROOT, "sdk", "python", "src"))
from nabedra_container_apps import App, Cluster, Route, Secret, UsageWebhook  # noqa: E402

WORK = os.environ["VNET_WORK"]
OUT = os.environ["VNET_OUT"]
PREFIX = os.environ["VNET_PREFIX"]
SUBNET = os.environ["VNET_SUBNET"]
IPS = {"m1": f"{SUBNET}.11", "m2": f"{SUBNET}.12", "m3": f"{SUBNET}.13"}
CLIENT_IP = f"{SUBNET}.30"
CLIENT = f"{PREFIX}-client"
IMAGE = os.environ.get("WORKLOAD_IMAGE", "python:3.11-alpine")
MIB = 1 << 20
EVERY_S = 10
SECRET_NAME, SECRET_VALUE = "usage-signing-key", "dummy-vnet-secret"
ROUTE_HOST = "sink.vnet.test"
QUANT = ("ingress_bytes", "egress_bytes", "private_bytes")

os.makedirs(OUT, exist_ok=True)
T = open(os.path.join(OUT, "transcript.txt"), "w", buffering=1)
RESULTS = []


def say(text):
    line = f"{time.strftime('%H:%M:%S', time.gmtime())}.{int(time.time() * 1000) % 1000:03d} {text}"
    T.write(line + "\n")
    print(line, flush=True)


def sh(args, input=None, timeout=300, check=True):
    p = subprocess.run(args, input=input, capture_output=True, text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(f"{args[:6]} exit {p.returncode}: {p.stderr[-400:]} {p.stdout[-200:]}")
    return p


def mx(m, *cmd, **kw):
    return sh(["docker", "exec", "-i", f"{PREFIX}-{m}", *cmd], **kw)


def cx(*cmd, **kw):
    return sh(["docker", "exec", "-i", CLIENT, *cmd], **kw)


def save(name, text):
    with open(os.path.join(OUT, name), "w") as f:
        f.write(text)


# ── the cluster ────────────────────────────────────────────────────────────────────────────────

with open(os.path.join(WORK, "api_key")) as f:
    KEY = f.read().strip()
CL = Cluster(f"https://{IPS['m1']}:7400", api_key=KEY)
with open(os.path.join(HERE, "server.py")) as f:
    SERVER_CODE = f.read()
with open(os.path.join(HERE, "xfer.py")) as f:
    XFER = f.read()
MACHINE_OF_ADDR = {}


def declarations(third_connects):
    common = dict(image=IMAGE, command=["python", "-u", "-c", SERVER_CODE], reserved_cpu=0.1, max_cpu=1,
                  reserved_memory="128Mi", port=8080, health="/healthz", labels={"check": "vnet-001"})
    return (
        UsageWebhook(url=f"https://{CLIENT_IP}:8443/", secret=Secret(SECRET_NAME), every=f"{EVERY_S}s"),
        App("sink", requires={"vnet": "a"}, routes=[Route(ROUTE_HOST, https=False)], **common),
        App("src", requires={"vnet": "b"}, connects_to=["sink"], **common),
        App("third", requires={"vnet": "b"}, connects_to=third_connects, **common),
    )


def pods_of(app):
    return [p for p in CL.apps.pods(app) if p.state in ("ready", "running")]


def machine_name(machine_id):
    if not MACHINE_OF_ADDR:
        for m in CL.machines.list():
            ip = m.address.rsplit(":", 1)[0]
            MACHINE_OF_ADDR[m.id] = next((n for n, a in IPS.items() if a == ip), ip)
    return MACHINE_OF_ADDR[machine_id]


def wait_for(secs, what, fn):
    end = time.time() + secs
    while time.time() < end:
        try:
            r = fn()
            if r:
                return r
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(2)
    raise RuntimeError(f"timeout {secs}s: {what}")


def pod_container(app):
    """(machine name, container id, pod address) of the one ready pod of `app`."""
    (p,) = pods_of(app)
    m = machine_name(p.machine_id)
    ip = p.addresses[0].split("/")[0]
    out = mx(m, "sh", "-c", "for c in $(docker ps -q); do echo $c $(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' $c); done").stdout
    for line in out.splitlines():
        parts = line.split()
        if ip in parts[1:]:
            return m, parts[0], ip, p.id
    raise RuntimeError(f"no container with address {ip} on {m}: {out}")


def run_xfer(where, *args, timeout=300):
    """One transfer from inside a pod ((machine, container)) or from the client host (None)."""
    if where is None:
        p = cx("python3", "-", *map(str, args), input=XFER, timeout=timeout)
    else:
        m, cid = where
        p = mx(m, "docker", "exec", "-i", cid, "python", "-", *map(str, args), input=XFER, timeout=timeout)
    d = json.loads(p.stdout.strip().splitlines()[-1])
    say(f"xfer {where} {' '.join(map(str, args))} -> {d}")
    return d


# ── the received records ───────────────────────────────────────────────────────────────────────

def received():
    """All batches the receiver has, first copy of each batch id, in arrival order; records flattened."""
    raw = cx("cat", "/data/batches.ndjson", check=False).stdout
    rows, seen = [], set()
    for line in raw.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        rows.append(row)
    batches = []
    for row in rows:
        b = row["batch"]
        if b.get("id") in seen:
            continue
        seen.add(b.get("id"))
        batches.append(row)
    recs = []
    for row in batches:
        for r in row["batch"].get("records", []):
            recs.append(dict(r, _batch=row["batch"]["id"], _recv_ms=row["recv_ms"], _sig=row["signature_ok"]))
    return rows, batches, recs


def app_records(recs, app):
    return [r for r in recs if r["kind"] == "app" and r["resource_id"] == app]


def total(recs, app, key=None):
    rs = app_records(recs, app)
    if key is None:
        return {k: sum(r["usage"].get(k, 0) for r in rs) for k in QUANT}
    return sum(r["usage"].get(key, 0) for r in rs)


def snapshot():
    _, _, recs = received()
    return {r["id"] for r in recs}


def wait_reports(after_ms, apps=("sink", "src"), n=2, secs=90):
    """Until n batches that arrived after `after_ms` carry a record of every app in `apps`."""
    def ok():
        _, batches, _ = received()
        good = [b for b in batches if b["recv_ms"] > after_ms
                and all(any(r["kind"] == "app" and r["resource_id"] == a for r in b["batch"].get("records", [])) for a in apps)]
        return len(good) >= n
    wait_for(secs, f"{n} reports with {apps} after {after_ms}", ok)


def growth(before_ids, apps=("sink", "src")):
    """{app: {quantity: bytes}} over the records that were not in `before_ids`, and those records."""
    _, _, recs = received()
    new = [r for r in recs if r["id"] not in before_ids]
    out = {a: {k: sum(r["usage"].get(k, 0) for r in new if r["kind"] == "app" and r["resource_id"] == a) for k in QUANT} for a in apps}
    return out, new


def mib(n):
    return f"{n / MIB:.3f} MiB"


def window(lo, hi, v):
    return "in bounds" if lo * MIB <= v <= hi * MIB else "OUT OF BOUNDS"


def below(limit, v):
    return "in bounds" if v < limit * MIB else "OUT OF BOUNDS"


def nft_state(tag):
    for m in IPS:
        p = mx(m, "nft", "list", "table", "inet", "nca_meter", check=False)
        save(f"nft-meter-{tag}-{m}.txt", p.stdout + p.stderr)


def wg_transfer():
    out = {}
    for m in ("m2", "m3"):
        out[m] = mx(m, "wg", "show", "nca-wg", "transfer", check=False).stdout.strip()
    return out


def sum_wg(text):
    rx = tx = 0
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 3:
            rx += int(parts[1])
            tx += int(parts[2])
    return rx, tx


def docker_tx(m, cid):
    p = mx(m, "sh", "-c", f"curl -s --unix-socket /var/run/docker.sock 'http://localhost/containers/{cid}/stats?stream=false&one-shot=true'")
    d = json.loads(p.stdout)
    nets = d.get("networks", {})
    return {n: {"tx_bytes": v["tx_bytes"], "rx_bytes": v["rx_bytes"]} for n, v in nets.items()}


def record(step, name, lines):
    RESULTS.append({"step": step, "name": name, "lines": lines})
    say(f"STEP {step} {name}")
    for line in lines:
        say(f"    {line}")


def report_growth(g, spec):
    """spec: list of (app, quantity, kind, lo, hi) -> lines."""
    lines = []
    for app, q, kind, lo, hi in spec:
        v = g[app][q]
        verdict = window(lo, hi, v) if kind == "window" else below(hi, v)
        bound = f"{lo}..{hi} MiB" if kind == "window" else f"< {hi} MiB"
        lines.append(f"{app} {q}: +{v} bytes = {mib(v)} (bound {bound}): {verdict}")
    return lines


def other_quantities(g, shown):
    return [f"{a} {q}: +{g[a][q]} bytes = {mib(g[a][q])} (no bound in the record)" for a in g for q in QUANT if (a, q) not in shown]


def steps():
    # ── set up ────────────────────────────────────────────────────────────────────────────────
    say(f"cluster: {CL.status()}")
    CL.secrets.set(SECRET_NAME, SECRET_VALUE)
    d = CL.deploy(*declarations(["sink"]))
    say(f"deploy: {d}")
    d.wait_ready(timeout="5m")
    wait_for(240, "sink, src and third ready", lambda: all(len(pods_of(a)) == 1 for a in ("sink", "src", "third")))
    sink = pod_container("sink")
    src = pod_container("src")
    say(f"sink pod {sink[3]} on {sink[0]} container {sink[1]} address {sink[2]}; src pod {src[3]} on {src[0]} container {src[1]} address {src[2]}")
    assert sink[0] != src[0], "sink and src are on the same machine"
    save("pods-at-start.json", json.dumps({"sink": sink, "src": src, "machines": MACHINE_OF_ADDR,
                                           "machine_list": [[m.id, m.address, m.role, m.ingress, m.labels, m.state] for m in CL.machines.list()]}, indent=1))
    say(f"usage webhook status: {CL.usage.get()}")
    t = CL.usage.test()
    say(f"usage.test: ok={t.ok} {t.message}")
    wait_for(120, "first reports with sink and src", _first_reports)
    # a quiet period so that every pod has a counter and the first reports are behind us
    time.sleep(2 * EVERY_S + 2)
    sink_target = f"http://sink.internal:8080"
    sink_route = f"http://{IPS['m1']}/"
    src_where = (src[0], src[1])
    sink_where = (sink[0], sink[1])

    # ── step 1 ────────────────────────────────────────────────────────────────────────────────
    wg0 = wg_transfer()
    before = snapshot()
    t0 = int(time.time() * 1000)
    route = mx(src[0], "ip", "route", "get", sink[2], check=False).stdout.strip()
    x = run_xfer(src_where, "post", f"{sink_target}/up", 50, "-")
    t1 = int(time.time() * 1000)
    wait_reports(t1)
    g, new = growth(before)
    wg1 = wg_transfer()
    rx0, tx0 = (sum(sum_wg(v)[i] for v in wg0.values()) for i in (0, 1))
    rx1, tx1 = (sum(sum_wg(v)[i] for v in wg1.values()) for i in (0, 1))
    spec = [("src", "private_bytes", "window", 50, 55), ("sink", "private_bytes", "below", 0, 3)]
    record(1, "src uploads 50 MiB to sink over the private network", [
        f"transfer: {x['bytes']} bytes read by the server, sent in {x['secs']} s, answer {x['status']}",
        f"sink address {sink[2]} on {sink[0]}, src address {src[2]} on {src[0]}; on {src[0]}: {route}",
        f"WireGuard nca-wg transfer counters summed over m2 and m3 (rx, tx): before {rx0}, {tx0}; after {rx1}, {tx1}; growth rx {mib(rx1 - rx0)} tx {mib(tx1 - tx0)}",
        *report_growth(g, spec), *other_quantities(g, {(a, q) for a, q, *_ in spec}),
        f"records after the snapshot: {len(new)}"])
    nft_state("step1")
    save("wg-transfer-step1.json", json.dumps({"before": wg0, "after": wg1}, indent=1))

    # ── step 2 ────────────────────────────────────────────────────────────────────────────────
    before = snapshot()
    x = run_xfer(None, "get", f"{sink_route}down?mib=50", 50, ROUTE_HOST)
    t1 = int(time.time() * 1000)
    wait_reports(t1)
    g, new = growth(before)
    spec = [("sink", "egress_bytes", "window", 50, 55), ("sink", "private_bytes", "below", 0, 1)]
    record(2, "a client outside the cluster downloads 50 MiB from sink through its route", [
        f"transfer: {x['bytes']} bytes read in {x['secs']} s, answer {x['status']}, via the ingress {IPS['m1']} with Host {ROUTE_HOST}",
        *report_growth(g, spec), *other_quantities(g, {(a, q) for a, q, *_ in spec})])
    nft_state("step2")

    # ── step 3 ────────────────────────────────────────────────────────────────────────────────
    before = snapshot()
    x = run_xfer(None, "post", f"{sink_route}up", 50, ROUTE_HOST)
    t1 = int(time.time() * 1000)
    wait_reports(t1)
    g, new = growth(before)
    spec = [("sink", "ingress_bytes", "window", 50, 55)]
    record(3, "the client uploads 50 MiB to sink through the route", [
        f"transfer: {x['bytes']} bytes read by the server, sent in {x['secs']} s, answer {x['status']}",
        *report_growth(g, spec), *other_quantities(g, {(a, q) for a, q, *_ in spec})])
    nft_state("step3")

    # ── step 4 ────────────────────────────────────────────────────────────────────────────────
    outside = f"http://{CLIENT_IP}:8081"
    before = snapshot()
    x = run_xfer(src_where, "get", f"{outside}/down?mib=50", 50, "-")
    t1 = int(time.time() * 1000)
    wait_reports(t1)
    g4a, _ = growth(before)
    before = snapshot()
    y = run_xfer(src_where, "post", f"{outside}/up", 50, "-")
    t1 = int(time.time() * 1000)
    wait_reports(t1)
    g4b, _ = growth(before)
    record(4, "src downloads 50 MiB from the outside HTTP server, then uploads 50 MiB to it", [
        f"download: {x['bytes']} bytes in {x['secs']} s, answer {x['status']} from {outside}",
        *report_growth(g4a, [("src", "ingress_bytes", "window", 50, 55)]),
        *[f"(download) {line}" for line in other_quantities(g4a, {("src", "ingress_bytes")})],
        f"upload: {y['secs']} s, answer {y['status']}",
        *report_growth(g4b, [("src", "egress_bytes", "window", 50, 55)]),
        *[f"(upload) {line}" for line in other_quantities(g4b, {("src", "egress_bytes")})]])
    nft_state("step4")

    # ── step 6 first (it runs between 4 and 5 so that step 5 covers it), then 5, then 7 ────────────
    before = snapshot()
    third_sha = {m: mx(m, "sh", "-c", "nft list table inet nca | sha256sum", check=False).stdout.split()[0] for m in IPS}
    box = {}

    def go():
        box["x"] = run_xfer(src_where, "post", f"{sink_target}/up", 50, "-", 8)  # 8 MiB/s: about 6 s, so a deploy lands in the middle

    th = threading.Thread(target=go)
    ta = int(time.time() * 1000)
    th.start()
    time.sleep(2.5)
    d_start = int(time.time() * 1000)
    dep = CL.deploy(*declarations(["src"]))
    d_end = int(time.time() * 1000)
    say(f"deploy of third connects_to [sink] -> [src]: action {dep.action if hasattr(dep, 'action') else dep}")
    th.join()
    tb = int(time.time() * 1000)
    wait_reports(tb)
    g, new = growth(before)
    after_sha = {m: mx(m, "sh", "-c", "nft list table inet nca | sha256sum", check=False).stdout.split()[0] for m in IPS}
    x = box["x"]
    spec = [("src", "private_bytes", "window", 50, 55), ("sink", "private_bytes", "below", 0, 3)]
    record(6, "a deploy that changes connects_to of a third app is committed in the middle of a repeat of transfer (1)", [
        f"transfer started {ta}, ended {tb} (ms), {x['secs']} s at 8 MiB/s at most; the deploy was sent at {d_start} and answered at {d_end}: "
        f"{'inside' if ta < d_start and d_end < tb else 'NOT inside'} the transfer ({d_start - ta} ms after its start, {tb - d_end} ms before its end)",
        f"policy table (inet nca) sha256 before/after per machine: " + "; ".join(f"{m}: {third_sha[m][:10]} -> {after_sha[m][:10]}" for m in IPS),
        *report_growth(g, spec), *other_quantities(g, {(a, q) for a, q, *_ in spec})])
    nft_state("step6")

    # ── step 5 ────────────────────────────────────────────────────────────────────────────────
    t5 = int(time.time() * 1000)
    wait_reports(t5)
    tx = {"sink": docker_tx(sink[0], sink[1]), "src": docker_tx(src[0], src[1])}
    rows, batches, recs = received()
    lines = []
    for app in ("sink", "src"):
        tot = total(recs, app)
        egress_private = tot["egress_bytes"] + tot["private_bytes"]
        tx_bytes = sum(v["tx_bytes"] for v in tx[app].values())
        ratio = tx_bytes / egress_private if egress_private else float("nan")
        lines.append(f"{app}: Docker tx_bytes {tx_bytes} ({tx[app]}); egress_bytes {tot['egress_bytes']} + private_bytes {tot['private_bytes']} = {egress_private}; "
                     f"(egress+private)/tx_bytes = {egress_private / tx_bytes:.4f}, difference {100 * (egress_private - tx_bytes) / tx_bytes:+.2f} %: "
                     f"{'in bounds' if abs(egress_private - tx_bytes) <= 0.05 * tx_bytes else 'OUT OF BOUNDS'} (5 %); ingress_bytes {tot['ingress_bytes']}")
    lines.append("the sum is over every record of the app received since the deploy (the pods ran all of the run so far, steps 1 to 4 and 6); "
                 "the container ids are those of the pods at the start, none has been restarted yet")
    record(5, "Docker tx_bytes against egress_bytes + private_bytes over the whole run, for sink and src", lines)
    save("docker-tx-bytes-step5.json", json.dumps(tx, indent=1))
    nft_state("step5")

    # ── step 7 ────────────────────────────────────────────────────────────────────────────────
    old_pod = src[3]
    before = snapshot()
    tr = int(time.time() * 1000)
    rd = CL.apps.restart("src")
    tr2 = int(time.time() * 1000)
    say(f"apps.restart(src): {rd}")
    rd.wait_ready(timeout="5m")
    wait_for(240, "a new src pod ready", lambda: [p for p in pods_of("src") if p.id != old_pod])
    new_src = pod_container("src")
    ready_ms = int(time.time() * 1000)
    say(f"src restarted: old pod {old_pod} on {src[0]} address {src[2]}; new pod {new_src[3]} on {new_src[0]} address {new_src[2]}; ready at {ready_ms}")
    time.sleep(60)
    tq = int(time.time() * 1000)
    wait_reports(tq)
    g, new = growth(before, apps=("src",))
    _, _, recs = received()
    after = [r for r in app_records(recs, "src") if r["start"] >= tr2]
    sums = {k: sum(r["usage"].get(k, 0) for r in after) for k in QUANT}
    lines = [f"apps.restart sent at {tr}, answered at {tr2}; the new pod was ready at {ready_ms} ({ready_ms - tr2} ms later); no transfer for the next 60 s; "
             f"old pod address {src[2]}, new pod address {new_src[2]} ({'the same address' if src[2] == new_src[2] else 'another address'})",
             f"records of src with start >= the restart answer ({tr2}): {len(after)}"]
    lines += [f"src {k} in those records: {sums[k]} bytes = {mib(sums[k])} (bound < 1 MiB): {below(1, sums[k])}" for k in QUANT]
    lines += [f"all records of src that arrived after the restart (including the one that spans it): " + ", ".join(f"{k} +{g['src'][k]}" for k in QUANT)]
    lines += ["records of src around the restart (id, start, end, ingress, egress, private): "] + [
        f"  {r['id']} {r['start']} {r['end']} {r['usage'].get('ingress_bytes', 0)} {r['usage'].get('egress_bytes', 0)} {r['usage'].get('private_bytes', 0)}"
        for r in app_records(recs, "src") if r["end"] >= tr2 - 30000]
    record(7, "after apps.restart of src and 60 s with no transfer", lines)
    nft_state("step7")


def _first_reports():
    _, batches, recs = received()
    return bool(app_records(recs, "sink")) and bool(app_records(recs, "src"))


def main():
    try:
        steps()
    except Exception:  # noqa: BLE001
        say("FAILED: " + traceback.format_exc())
        nft_state("failure")
        RESULTS.append({"step": None, "name": "script failure", "lines": [traceback.format_exc()]})
    finally:
        rows, batches, recs = received()
        save("batches.ndjson", "".join(json.dumps(r) + "\n" for r in rows))
        save("results.json", json.dumps(RESULTS, indent=1))
        try:
            save("usage-status-end.txt", repr(CL.usage.get()))
            save("pods-end.txt", "\n".join(f"{a}: " + repr(CL.apps.pods(a)) for a in ("sink", "src", "third")))
        except Exception as e:  # noqa: BLE001
            say(f"end state not read: {e}")
        sigs = [r["signature_ok"] for r in rows]
        say(f"batches received: {len(rows)} ({len({r['batch'].get('id') for r in rows})} distinct), signatures ok: {sum(sigs)} of {len(sigs)}")
        for m in IPS:
            for name, cmd in (("nft-meter-end", ["nft", "list", "table", "inet", "nca_meter"]), ("nft-policy-end", ["nft", "list", "table", "inet", "nca"])):
                p = mx(m, *cmd, check=False)
                save(f"{name}-{m}.txt", p.stdout + p.stderr)
            j = mx(m, "journalctl", "-u", "nca", "--no-pager", "-n", "400", check=False)
            save(f"journal-{m}.txt", j.stdout[-60000:])
        CL.close()


if __name__ == "__main__":
    main()
