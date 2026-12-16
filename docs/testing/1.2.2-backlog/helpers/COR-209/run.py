#!/usr/bin/env python3
"""COR-209 on a live cluster: apps are read by app ID with no pod identity.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh); SDK of the clone through
PYTHONPATH. Usage: run.py OUT_DIR [product|control]. The admin key is read by live.py and never printed.

Apps (all busybox or python images from the fixture registry): ``api`` (3 pods, busybox httpd with a health
CGI whose ``?probe=ready`` answer a control request toggles, ``?probe=live`` always 200, each pod logs one line
a second with its own slot and hostname), ``web`` (1 pod, python, ``connects_to=["api"]``, the querier),
``x1``, ``x2``, ``x3`` (labels). Five apps in all.

Expectations written before the run (the ones for the names are in judge.py):

(1) ``GET /v3/apps/{id}`` of each of the 5 apps, ``GET /v3/apps`` (and with each label filter), as the raw JSON
    the SDK receives: no key ``pods``, ``pod``, ``machine_id`` or ``placement`` at any depth; the top level is
    the declaration (the keys of ``App.to_dict()``) plus ``version`` (v3.md: "Resource reads include
    ``version``"), and any other key is reported; no string value anywhere equals or contains a real pod ID,
    machine ID, machine address or pod address. ``App.from_dict(app.to_dict()) == app`` for the 5, and each equals
    the ``App`` that was deployed (equality of the SDK is on the normalized wire form), also the list item and
    the raw answer without ``version``.
(2) ``apps.list(labels=...)``: {"tier":"x"} -> x1,x2; {"tier":"x","team":"a"} -> x2; {"team":"a"} -> api,x2;
    {"tier":"xx"} -> x3; {"tier":"nope"} and {"tier":"x","team":"b"} -> nothing; no filter -> all 5.
(3) ``apps.pods("api")``: 3 pods, ``app_id`` api, slots 0,1,2, ``job_id`` and ``run_id`` None (the 1.2 form of
    the 1.1 ``kind``: the record's ``kind`` is not a field of ``Pod`` on 1.2.2, the table does not cover it, the
    raw keys are reported), a machine, the generation of ``apps.status``, ``state`` ready, an image with
    ``@sha256:`` and 64 hex digits. ``apps.logs("api", tail=10)``: lines of exactly the 3 pod IDs, 10 lines
    each (``tail`` is per pod, the pods have more than 10 lines), every line's slot equal to the slot of its
    pod ID; ``pod_id=`` returns only that pod's 10 lines (3 of 3 pods); the pod ID of ``web`` and the string
    ``web`` are ``NotFoundError`` for ``apps.logs("api", pod_id=...)``.
(4) judge.py: names and timing.
(5) ``get``, ``status``, ``pods``, ``logs`` of ``no-such-app`` raise ``NotFoundError`` (``code`` ``not_found``).
"""
import datetime
import gzip
import json
import os
import re
import statistics
import subprocess
import sys
import threading
import time
import base64

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
sys.path.insert(0, HERE)
import live  # noqa: E402
import judge  # noqa: E402

from nabedra_container_apps import App, Cluster, NotFoundError  # noqa: E402

OUT = sys.argv[1]
MODE = sys.argv[2] if len(sys.argv) > 2 else "product"
MACHINES = ["m1", "m2", "m3", "m4"]
REGISTRY = f"{live.SUBNET}.29:5000"
IMG_API = f"{REGISTRY}/live/busybox:stable"
IMG_WEB = f"{REGISTRY}/live/py:3.11"
BASELINE = float(os.environ.get("COR209_BASELINE", "30"))
HOLD = float(os.environ.get("COR209_HOLD", "20"))
FORBIDDEN = {"pods", "pod", "machine_id", "placement"}
WIDE = re.compile(r"pod|machine|placement|replica|slot|instance|alloc|address|host", re.I)
T0 = time.time()
CHECKS = []
RAW = {"marks": {}, "uptime": {}, "notes": []}


def say(text):
    print(f"[{time.time() - T0:7.1f}s] {text}", flush=True)


def check(cid, ok, detail, required=True):
    CHECKS.append({"id": cid, "ok": bool(ok), "required": required, "detail": detail})
    say(("PASS " if ok else "FAIL ") + ("" if required else "(info) ") + cid + " " + json.dumps(detail, default=str)[:900])


def uptime(tag):
    out = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    RAW["uptime"][tag] = out
    say(f"uptime {tag}: {out}")


def jdefault(v):
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.isoformat()
    return str(v)


def save():
    with gzip.open(os.path.join(OUT, "raw.json.gz"), "wt") as f:
        json.dump(RAW, f, default=jdefault)
    with open(os.path.join(OUT, "checks.json"), "w") as f:
        json.dump(CHECKS, f, indent=1, default=jdefault)


def machine_of(pod):
    return "m" + str(int(pod.machine_id))


def cluster_at(m):
    return Cluster(f"https://{live.ip_of(m)}:7400", api_key=live.api_key())


# ── the apps ────────────────────────────────────────────────────────────────────────────────────────

SCRIPT = r'''#!/bin/sh
q="$QUERY_STRING"
case "$q" in
  *ctl=ready:*) v="${q#*ctl=ready:}"; echo "$v" > /tmp/ready; c=200;;
  *probe=live*) c=200;;
  *) c=$(cat /tmp/ready 2>/dev/null); [ -n "$c" ] || c=200;;
esac
echo "$(date +%s) $q $c" >> /tmp/probe.log
printf "Status: %s X\r\n" "$c"
printf "Content-Type: text/plain\r\n\r\nok\r\n"'''


def api_command():
    b64 = base64.b64encode((SCRIPT + "\n").encode()).decode()
    return ["sh", "-c", f"mkdir -p /www/cgi-bin; echo {b64} | base64 -d > /www/cgi-bin/h; chmod +x /www/cgi-bin/h; "
                        "echo up > /www/index.html; httpd -f -p 8080 -h /www & i=0; "
                        'while true; do i=$((i+1)); echo "tick $i slot=$NCA_SLOT host=$(hostname)"; sleep 1; done']


def apps():
    common = dict(reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")
    out = [
        App("api", image=IMG_API, port=8080, health="/cgi-bin/h", scale=3, command=api_command(),
            labels={"tier": "back", "team": "a"}, **common),
        App("web", image=IMG_WEB, port=None, scale=1, command=["sleep", "infinity"], connects_to=["api"],
            labels={"tier": "front"}, **common),
    ]
    lab = {"x1": {"tier": "x"}, "x2": {"tier": "x", "team": "a"}, "x3": {"tier": "xx"}}
    for name, labels in lab.items():
        out.append(App(name, image=IMG_API, port=8080, scale=1, labels=labels,
                       command=["sh", "-c", "mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www"], **common))
    return out


def container_of(pod):
    m = machine_of(pod)
    alloc_at = pod.id.rsplit(":", 1)[1]
    out = live.mx(m, "docker", "ps", "-q", "--filter", f"label=nca.alloc={pod.app_id}/main/{pod.slot}",
                  "--filter", f"label=nca.allocated_at={alloc_at}").split()
    if len(out) != 1:
        raise RuntimeError(f"{pod.id}: {len(out)} containers on {m}")
    return m, out[0]


def inspect_container(m, cid):
    return live.mx(m, "docker", "inspect", "-f", "{{.Id}} restarts={{.RestartCount}} started={{.State.StartedAt}} pid={{.State.Pid}}", cid).strip()


def walk(obj, path=""):
    """Yield (path, key) for every dict key and (path, None, value) for every string value, at any depth."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield (f"{path}/{k}", k, None)
            yield from walk(v, f"{path}/{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from walk(v, f"{path}[{i}]")
    elif isinstance(obj, str):
        yield (path, None, obj)


def raised(fn):
    try:
        r = fn()
        return {"raised": None, "result": repr(r)[:100]}
    except NotFoundError as e:
        return {"raised": "NotFoundError", "code": e.code, "status": e.status}
    except Exception as e:  # noqa: BLE001
        return {"raised": type(e).__name__, "code": getattr(e, "code", None), "text": str(e)[:100]}


class Poller(threading.Thread):
    """apps.pods('api') every 0.1 s: (time before, time after, [(id, ready, state)])."""

    def __init__(self, m):
        super().__init__(daemon=True)
        self.cluster = cluster_at(m)
        self.polls = []
        self.errors = []
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            t0 = time.time()
            try:
                pods = self.cluster.apps.pods("api")
            except Exception as e:  # noqa: BLE001
                self.errors.append((t0, type(e).__name__ + ": " + str(e)[:100]))
                time.sleep(0.1)
                continue
            self.polls.append((t0, time.time(), [(p.id, bool(p.ready), p.state) for p in pods]))
            time.sleep(max(0.0, 0.1 - (time.time() - t0)))

    def read(self, pod_id):
        return next((r for i, r, s in self.polls[-1][2] if i == pod_id), None) if self.polls else None


class Prober:
    def __init__(self, m, cid):
        self.proc = subprocess.Popen(["docker", "exec", "-i", live.container(m), "docker", "exec", "-i", cid, "python3", "-u", "/prober.py", "probe"],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.lines = []
        self.bad = []
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self):
        for line in self.proc.stdout:
            try:
                self.lines.append(json.loads(line))
            except ValueError:
                self.bad.append(line[:200])

    def stop(self):
        try:
            self.proc.stdin.write("stop\n")
            self.proc.stdin.flush()
            self.proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        self.thread.join(30)
        try:
            self.proc.wait(30)
        except Exception:  # noqa: BLE001
            self.proc.kill()
        return self.proc.stderr.read()[:400]


def main():
    os.makedirs(OUT, exist_ok=True)
    uptime("start")
    cluster = cluster_at("m2")
    T = cluster._transport
    RAW["meta"] = {"prefix": live.PREFIX, "mode": MODE, "nca_bin": os.environ.get("NCA_BIN", ""), "baseline_s": BASELINE, "hold_s": HOLD}

    # ── deploy ──
    declared = apps()
    deployed = {a.id: a for a in declared}
    cluster.deploy(*declared).wait_ready(timeout="300s")
    say("5 apps ready")
    api_pods = sorted(cluster.apps.pods("api"), key=lambda p: p.slot)
    web_pods = cluster.apps.pods("web")
    RAW["placement"] = {p.id: {"machine": machine_of(p), "address": p.addresses, "state": p.state, "ready": p.ready} for p in api_pods + web_pods}
    say("placement " + json.dumps({k: v["machine"] for k, v in RAW["placement"].items()}))

    # ── (1) the app as read ──
    ids = ["api", "web", "x1", "x2", "x3"]
    got = {i: cluster.apps.get(i) for i in ids}
    raw_get = {i: T.request("GET", f"/v3/apps/{i}") for i in ids}
    raw_list = T.request("GET", "/v3/apps")
    listed = cluster.apps.list()
    RAW["raw_get"], RAW["raw_list"] = raw_get, raw_list
    real_strings = {p.id for p in api_pods + web_pods} | {p.machine_id for p in api_pods + web_pods} | {live.ip_of(m) for m in MACHINES}
    real_addrs = {a for p in api_pods + web_pods for a in p.addresses}
    hits, wide, extra_top = [], {}, {}
    for name, doc in [(f"get/{i}", raw_get[i]) for i in ids] + [("list", raw_list)]:
        for path, key, value in walk(doc):
            if key in FORBIDDEN:
                hits.append((name, path))
            if key is not None and WIDE.search(key):
                wide.setdefault(key, []).append(name)
            if value is not None and name != "x":
                if value in real_strings or value in real_addrs or any(s in value for s in real_strings if len(s) > 6) or re.search(r"\b100\.64\.\d+\.\d+\b", value):
                    hits.append((name, path, "value"))
    for i in ids:
        top = set(raw_get[i]) - set(got[i].to_dict()) - {"version"}
        missing = set(got[i].to_dict()) - set(raw_get[i])
        extra_top[i] = {"extra": sorted(top), "missing": sorted(missing)}
    check("1.raw_json_has_no_pods_pod_machine_id_placement_and_no_real_pod_machine_or_address",
          not hits, {"hits": hits[:10], "documents_scanned": len(ids) + 1, "keys_scanned": sum(1 for d in list(raw_get.values()) + [raw_list] for _p, k, _v in walk(d) if k is not None)})
    check("1.raw_top_level_is_the_declaration_plus_version", all(not v["extra"] and not v["missing"] for v in extra_top.values()), extra_top)
    check("1.keys_that_name_runtime_in_any_form_(info)", True, {k: sorted(set(v))[:3] for k, v in wide.items()}, required=False)
    check("1.raw_top_level_keys_of_api", True, sorted(raw_get["api"]), required=False)
    rt = {}
    for i in ids:
        a = got[i]
        wire = {k: v for k, v in raw_get[i].items() if k != "version"}
        rt[i] = {"round_trip": App.from_dict(a.to_dict()) == a, "equals_deployed": a == deployed[i], "list_item_equals": any(x == a for x in listed if x.id == i),
                 "raw_without_version_equals": App.from_dict(wire) == deployed[i], "version": a.version if hasattr(a, "version") else None}
    check("1.from_dict_to_dict_round_trip_and_equal_to_deployed_5_of_5",
          all(r["round_trip"] and r["equals_deployed"] and r["list_item_equals"] and r["raw_without_version_equals"] for r in rt.values()), rt)
    check("1.list_has_the_5_apps", sorted(a.id for a in listed) == sorted(ids), [a.id for a in listed])

    # ── (2) labels ──
    cases = [({"tier": "x"}, ["x1", "x2"]), ({"tier": "x", "team": "a"}, ["x2"]), ({"team": "a"}, ["api", "x2"]), ({"tier": "xx"}, ["x3"]),
             ({"tier": "nope"}, []), ({"tier": "x", "team": "b"}, [])]
    res = []
    for labels, want in cases:
        r = sorted(a.id for a in cluster.apps.list(labels=labels))
        res.append({"labels": labels, "got": r, "want": want, "ok": r == want, "equal_to_get": all(a == got[a.id] for a in cluster.apps.list(labels=labels))})
    check("2.label_filter_exact", all(r["ok"] and r["equal_to_get"] for r in res), res)

    # ── (3) pods and logs ──
    status = cluster.apps.status("api")
    raw_pods = T.paginate("/v3/apps/api/pods")
    RAW["raw_pods_keys"] = sorted({k for p in raw_pods for k in p})
    rows = []
    for p in api_pods:
        rows.append({"id": p.id, "slot": p.slot, "app_id": p.app_id, "job_id": p.job_id, "run_id": p.run_id, "machine": p.machine_id, "generation": p.generation,
                     "state": p.state, "ready": p.ready, "image": p.image, "addresses": p.addresses,
                     "digest_pinned": bool(re.search(r"@sha256:[0-9a-f]{64}$", p.image))})
    ok = (len(api_pods) == 3 and sorted(r["slot"] for r in rows) == [0, 1, 2] and all(r["app_id"] == "api" and r["job_id"] is None and r["run_id"] is None
          and r["machine"] and r["generation"] == status.generation and r["state"] == "ready" and r["ready"] and r["digest_pinned"] and len(r["addresses"]) == 1 for r in rows)
          and len({r["addresses"][0] for r in rows}) == 3)
    check("3.apps_pods_api_3_pods_with_machine_generation_and_digest_pinned_image", ok,
          {"status": {"generation": status.generation, "desired": status.desired_pods, "ready": status.ready_pods, "state": status.state}, "pods": rows})
    check("3.pod_has_a_kind_field", "kind" in RAW["raw_pods_keys"], {"raw_pod_keys": RAW["raw_pods_keys"], "note": "the record's `kind` is not a field of Pod on 1.2.2; job_id/run_id None stand for an app pod"}, required=False)
    slot_of = {p.id: p.slot for p in api_pods}
    # wait for >= 15 lines per pod
    live.wait_until("15 log lines per pod", lambda: all(len(list(cluster.apps.logs("api", pod_id=p.id))) >= 15 for p in api_pods), 120, every=2)
    merged = list(cluster.apps.logs("api", tail=10))
    per = {}
    bad_slot = []
    for l in merged:
        per.setdefault(l.pod_id, []).append(l)
        m = re.search(r"slot=(\d+)", l.message)
        if l.pod_id not in slot_of or not m or int(m.group(1)) != slot_of[l.pod_id] or l.app_id != "api":
            bad_slot.append((l.pod_id, l.message[:60]))
    check("3.logs_api_tail10_lines_of_all_3_pods_each_with_its_own_slot",
          sorted(per) == sorted(slot_of) and all(len(v) == 10 for v in per.values()) and not bad_slot,
          {"pod_ids": sorted(per), "lines_per_pod": {k: len(v) for k, v in per.items()}, "total": len(merged), "wrong_attribution": bad_slot[:5],
           "example": merged[0].message if merged else None})
    narrow = {}
    for p in api_pods:
        ls = list(cluster.apps.logs("api", pod_id=p.id, tail=10))
        narrow[p.id] = {"lines": len(ls), "other_pod_lines": sum(1 for l in ls if l.pod_id != p.id), "own_slot_lines": sum(1 for l in ls if f"slot={p.slot} " in l.message)}
    check("3.logs_pod_id_narrows_to_one_pod_3_of_3", all(v["lines"] == 10 and v["other_pod_lines"] == 0 and v["own_slot_lines"] == 10 for v in narrow.values()), narrow)
    web_id = web_pods[0].id
    nf = {"web_pod_id": raised(lambda: list(cluster.apps.logs("api", pod_id=web_id))),
          "string_web": raised(lambda: list(cluster.apps.logs("api", pod_id="web"))),
          "web_pod_id_tail": raised(lambda: list(cluster.apps.logs("api", pod_id=web_id, tail=10))),
          "unknown_pod_of_api_(extra)": raised(lambda: list(cluster.apps.logs("api", pod_id="api:9:1"))),
          "web_pod_id_on_web_is_fine_(control)": raised(lambda: list(cluster.apps.logs("web", pod_id=web_id, tail=1)))}
    check("3.pod_id_of_web_is_not_found_for_api", nf["web_pod_id"]["raised"] == "NotFoundError" and nf["string_web"]["raised"] == "NotFoundError"
          and nf["web_pod_id"]["code"] == "not_found" and nf["web_pod_id_on_web_is_fine_(control)"]["raised"] is None, nf)

    # ── (5) unknown app ──
    un = {"get": raised(lambda: cluster.apps.get("no-such-app")), "status": raised(lambda: cluster.apps.status("no-such-app")),
          "pods": raised(lambda: cluster.apps.pods("no-such-app")), "logs": raised(lambda: list(cluster.apps.logs("no-such-app"))),
          "get_raw": raised(lambda: T.request("GET", "/v3/apps/no-such-app"))}
    check("5.unknown_app_is_not_found_for_get_status_pods_logs", all(v["raised"] == "NotFoundError" and v["code"] == "not_found" for v in un.values()), un)
    save()

    # ── (4) names ──
    wm, wcid = container_of(web_pods[0])
    live.mx(wm, "docker", "exec", "-i", wcid, "sh", "-c", "cat > /prober.py", input=open(os.path.join(HERE, "prober.py")).read())
    hostnames = {}
    for p in api_pods:
        m, cid = container_of(p)
        hostnames[p.id] = live.mx(m, "docker", "exec", cid, "hostname").strip()
    RAW["hostnames"] = hostnames
    names = ["api.internal"]
    for p in api_pods:
        pid = p.id
        names += [f"{pid}.api.internal", f"{pid}.internal", f"{pid.replace(':', '-')}.api.internal", f"{pid.replace(':', '-')}.internal",
                  f"{hostnames[pid]}.api.internal", f"{hostnames[pid]}.internal"]
    names += ["main.api.internal", "main.internal", "api-0.api.internal", "api-1.api.internal", "api-2.api.internal"]
    slot_names = [f"{p.slot}.api.internal" for p in api_pods]
    names += slot_names
    names = list(dict.fromkeys(names))
    RAW["addresses_ready"] = sorted(a for p in api_pods for a in p.addresses)
    RAW["slot_address"] = {str(p.slot): p.addresses[0] for p in api_pods}
    victim = api_pods[1]
    RAW["victim"] = {"id": victim.id, "slot": victim.slot, "address": victim.addresses[0], "machine": machine_of(victim)}

    def names_run(tag):
        out = live.mx(wm, "docker", "exec", wcid, "python3", "/prober.py", "names", *names, timeout=300)
        d = json.loads(out)
        d["slot_names"] = slot_names
        RAW[tag] = d
        say(f"{tag}: {len(d['names'])} names asked")

    poller = Poller("m2")
    poller.start()
    uptime("before_probe")
    prober = Prober(wm, wcid)
    time.sleep(2)
    RAW["marks"]["probe_started"] = time.time()
    RAW["marks"]["baseline_start"] = time.time() + 1.0
    say(f"prober started in the pod of web on {wm}; baseline {BASELINE} s")
    time.sleep(BASELINE / 2)
    names_run("names_baseline")
    time.sleep(max(0, BASELINE / 2))
    vm, vcid = container_of(victim)
    RAW["victim_container_before"] = inspect_container(vm, vcid)
    uptime("before_toggle")
    RAW["marks"]["toggle_fail_before"] = time.time()
    live.mx(vm, "docker", "exec", vcid, "wget", "-qO-", "http://127.0.0.1:8080/cgi-bin/h?ctl=ready:503")
    RAW["marks"]["toggle_fail_after"] = time.time()
    say(f"victim {victim.id} ({victim.addresses[0]} on {vm}) toggled to ready 503")
    live.wait_until("victim reads not ready", lambda: any(rdy is False for _t0, _t1, rows_ in poller.polls if _t0 >= RAW["marks"]["toggle_fail_before"]
                                                         for pid, rdy, _s in rows_ if pid == victim.id), 180, every=0.2)
    t_nr = judge.first_poll(poller.polls, victim.id, False, RAW["marks"]["toggle_fail_before"])
    say(f"victim first read not ready {t_nr[0] - RAW['marks']['toggle_fail_before']:.2f} s after the toggle; holding {HOLD} s")
    time.sleep(HOLD)
    uptime("before_toggle_back")
    RAW["marks"]["toggle_ok_before"] = time.time()
    live.mx(vm, "docker", "exec", vcid, "wget", "-qO-", "http://127.0.0.1:8080/cgi-bin/h?ctl=ready:200")
    RAW["marks"]["toggle_ok_after"] = time.time()
    live.wait_until("victim reads ready again", lambda: any(rdy is True for _t0, _t1, rows_ in poller.polls if _t0 >= RAW["marks"]["toggle_ok_before"]
                                                           for pid, rdy, _s in rows_ if pid == victim.id), 180, every=0.2)
    t_r = judge.first_poll(poller.polls, victim.id, True, RAW["marks"]["toggle_ok_before"])
    say(f"victim first read ready {t_r[0] - RAW['marks']['toggle_ok_before']:.2f} s after the toggle back; holding {HOLD} s")
    time.sleep(HOLD)
    names_run("names_after")
    RAW["marks"]["probe_stopped"] = time.time()
    err = prober.stop()
    poller.stop.set()
    RAW["victim_container_after"] = inspect_container(vm, vcid)
    uptime("end")
    RAW["samples"] = prober.lines
    RAW["polls"] = poller.polls
    RAW["poll_errors"] = poller.errors
    RAW["prober_stderr"] = err
    RAW["prober_bad_lines"] = prober.bad
    check("4.victim_container_not_restarted", RAW["victim_container_before"] == RAW["victim_container_after"] and "restarts=0" in RAW["victim_container_before"],
          {"before": RAW["victim_container_before"], "after": RAW["victim_container_after"]})
    check("4.poll_and_prober_ran_without_errors", not poller.errors and not prober.bad and not err.strip(), {"poll_errors": poller.errors[:3], "bad_lines": prober.bad[:3], "stderr": err[:100]})
    head = next((s for s in prober.lines if s["s"] == "head"), None)
    RAW["prober_head"] = head
    check("4.prober_nameserver_and_gateway_(info)", True, head, required=False)
    for c in judge.judge_dns(RAW) + judge.judge_names(RAW):
        CHECKS.append(c)
        say(("PASS " if c["ok"] else "FAIL ") + ("" if c["required"] else "(info) ") + c["id"] + " " + json.dumps(c["detail"], default=jdefault)[:900])
    save()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        CHECKS.append({"id": "run.aborted", "ok": False, "required": True, "detail": repr(e)[:300]})
        save()
    failed = [c["id"] for c in CHECKS if c["required"] and not c["ok"]]
    t = sum(1 for c in CHECKS if c["ok"])
    say(f"{t} of {len(CHECKS)} checks true; required failed: {failed}")
    if MODE == "control":
        say("CONTROL: the DNS timing checks " + ("failed as required" if any(c.startswith(("F2", "F3")) for c in failed) else "DID NOT FAIL"))
    sys.exit(1 if failed else 0)
