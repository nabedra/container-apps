#!/usr/bin/env python3
"""VRLT-012, using a real five-member cluster and the actual old SDK."""
import concurrent.futures
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import threading
import time
import traceback

from nabedra_container_apps import App, MachineScale, Route, Updates

from compat import cluster, helper


OUT = Path(sys.argv[1])
WORK = Path(os.environ["FIX_WORK"])
ROOT = Path(os.environ["NEW_SOURCE"])
SHARED = ROOT / "docs/testing/1.2.4/daemon/helpers/shared/final"
SUBNET = os.environ["FIX_SUBNET"]
ENDPOINT = f"https://{SUBNET}.11:7400"
HOST = "vrlt012.test"
IMAGE = f"{SUBNET}.29:5000/live/busybox:stable"
RESULTS = {}
STOP = threading.Event()
CA = ssl.create_default_context(cafile=str(WORK / "web-ca.crt"))


def report(name, passed, **detail):
    RESULTS[name] = {"observed": passed, **detail}
    (OUT / "observations.json").write_text(json.dumps(RESULTS, indent=2) + "\n")
    print(name, "PASS" if passed else "FAIL", json.dumps(detail, sort_keys=True), flush=True)


def shell(*args):
    return subprocess.check_output([str(x) for x in args], text=True, timeout=120).strip()


def raw(c, path):
    return c._transport.request("GET", path)


def app(name, replicas=1, stamp="unchanged", route=False, state=False):
    command = 'echo "$STAMP" > /tmp/index.html; exec httpd -f -p 8080 -h /tmp'
    if state:
        command = ('cat /proc/sys/kernel/random/uuid > /tmp/state; '
                   'echo "$STAMP" > /tmp/index.html; exec httpd -f -p 8080 -h /tmp')
    return App(name, image=IMAGE, port=8080, scale=replicas,
               command=["sh", "-c", command], env={"STAMP": stamp},
               routes=[Route(HOST)] if route else None, reserved_cpu=0.05,
               reserved_memory="32Mi", max_memory="64Mi", stop_timeout="1s")


def ready(c, spec):
    return c.deploy(spec).wait_ready(timeout="120s")


def versions(c):
    return {m.id: m.daemon_version for m in c.machines.list()}


def placement(c, name):
    return {p.id: p.machine_id for p in c.apps.pods(name) if p.ready}


def spread(places):
    return sorted(list(places.values()).count(m) for m in set(places.values()))


def state_files():
    found = {}
    for i in range(1, 6):
        prefix = f"{os.environ['FIX_PREFIX']}-m{i}"
        rows = shell("docker", "exec", prefix, "docker", "ps", "--filter", "label=nca.alloc",
                     "--format", '{{.ID}} {{.Label "nca.alloc"}}')
        for line in rows.splitlines():
            fields = line.split()
            if len(fields) == 2 and fields[1].startswith("web/"):
                container, slot = fields
                data = shell("docker", "exec", prefix, "docker", "exec", container, "cat", "/tmp/state")
                found[slot] = hashlib.sha256(data.encode()).hexdigest()
    return found


def https():
    # SNI and verification use the app hostname; the private Docker address selects ingress.
    with socket.create_connection((f"{SUBNET}.14", 443), timeout=5) as conn:
        with CA.wrap_socket(conn, server_hostname=HOST) as tls:
            tls.sendall(f"GET / HTTP/1.1\r\nHost: {HOST}\r\nConnection: close\r\n\r\n".encode())
            response = http.client.HTTPResponse(tls)
            response.begin()
            return response.status == 200 and response.read().strip() == b"unchanged"


def request_load():
    sent = 0
    results = []
    start = time.monotonic()

    def one(due):
        delay = time.monotonic() - due
        begin = time.monotonic()
        try:
            ok = https()
            error = None
        except Exception as exc:
            ok = False
            error = type(exc).__name__
        results.append((ok, error, delay, time.monotonic() - begin))

    with concurrent.futures.ThreadPoolExecutor(max_workers=60) as pool:
        while not STOP.wait(max(0, start + sent / 10 - time.monotonic())):
            due = start + sent / 10
            pool.submit(one, due)
            sent += 1
        stopped = time.monotonic()
    failures = [r for r in results if not r[0]]
    return {"sent": sent, "success": sent - len(failures), "failed": len(failures),
            "failure_types": sorted(set(r[1] or "response" for r in failures)),
            "elapsed_s": round(stopped - start, 3),
            "max_dispatch_lag_s": round(max((r[2] for r in results), default=0), 3),
            "max_latency_s": round(max((r[3] for r in results), default=0), 3)}


def deploy_load():
    sent = 0
    results = []
    start = time.monotonic()

    def one(n, due):
        entry = {"number": n, "dispatch_lag_s": round(time.monotonic() - due, 3)}
        begin = time.monotonic()
        try:
            with cluster(ENDPOINT) as c:
                # Twelve rotating copies allow 60 s for a copy's rolling generation.
                spec = app(f"load-{n % 12}", stamp=str(n))
                deployment = c.deploy(spec)
                entry["committed"] = True
                state = deployment.wait_ready(timeout="90s").state
                entry["ready"] = state.lower() == "ready"
                entry["state"] = state
        except Exception as exc:
            entry["error"] = type(exc).__name__
        entry["elapsed_s"] = round(time.monotonic() - begin, 3)
        results.append(entry)

    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
        while not STOP.wait(max(0, start + sent * 5 - time.monotonic())):
            pool.submit(one, sent, start + sent * 5)
            sent += 1
        stopped = time.monotonic()
    results.sort(key=lambda result: result["number"])
    (OUT / "deployments.json").write_text(json.dumps(results, indent=2) + "\n")
    return {"sent": sent, "committed": sum(x.get("committed", False) for x in results),
            "ready": sum(x.get("ready", False) for x in results),
            "elapsed_s": round(stopped - start, 3),
            "max_dispatch_lag_s": max((x["dispatch_lag_s"] for x in results), default=0)}


def gate():
    env = dict(os.environ, PYTHONPATH=f"{ROOT}/sdk/python/src:{ROOT}/aws-handler")
    done = subprocess.run([sys.executable, str(Path(__file__).with_name("compat.py")), "gate", ENDPOINT],
                          env=env, capture_output=True, text=True, timeout=80)
    if done.returncode:
        # Do not log unfiltered exception payloads.
        return {"error": "zone declaration client failed", "exit": done.returncode}
    return json.loads(done.stdout)


def observe():
    old = json.loads((OUT / "old-wire.json").read_text())
    new = json.loads((OUT / "new-wire.json").read_text())
    new_private = new["settings"].pop("private", None)
    report("SDK wire and worker settings",
           old["bounds"] == new["bounds"] and old["worker"] == new["worker"]
           and old["settings"] == new["settings"] and new_private is False,
           bounds_equal=old["bounds"] == new["bounds"], worker_wire_equal=old["worker"] == new["worker"],
           settings_equal=old["settings"] == new["settings"], private_default=new_private,
           fingerprint_before=old["settings"]["fingerprint"], fingerprint_after=new["settings"]["fingerprint"])

    with cluster(ENDPOINT) as c:
        initial = versions(c)
        roles = sorted(m.role for m in c.machines.list())
        report("Old five-member cluster", len(initial) == 5 and set(initial.values()) == {"1.2.8"}
               and roles == ["controller"] * 3 + ["worker"] * 2, roles=roles, versions=initial)
        c.deploy(MachineScale(min=2, max=2), helper()).wait_ready(timeout="120s")
        c.certificates.add(str(WORK / "web.crt"), str(WORK / "web.key"), str(WORK / "web-ca.crt"))
        ready(c, app("web", 3, route=True, state=True))
        ready(c, app("placement-before", 3))
        before_placement = placement(c, "placement-before")
        c.apps.remove("placement-before")
        before_web = placement(c, "web")
        before_state = state_files()
        before_spec = c.apps.get("web").to_dict()
        before_scale = raw(c, "/v3/machine-scale")
        before_app_status = c.apps.status("web")
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                if https():
                    break
            except Exception:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("HTTPS warmup did not serve")
        source = shell("bash", SHARED / "source.sh", "url")
        c.deploy(Updates(source=source)).wait_ready(timeout="30s")
        shell("bash", SHARED / "source.sh", "rate", "1000000")
        timeline = []
        mixed = False
        all_new = False
        negative = None
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            requests = pool.submit(request_load)
            deploys = pool.submit(deploy_load)
            try:
                time.sleep(10)
                published = time.time()
                shell("bash", SHARED / "source.sh", "publish", Path(os.environ["FIX_UPD"]) / "release-B")
                deadline = time.monotonic() + 900
                previous = None
                while time.monotonic() < deadline:
                    try:
                        seen = versions(c)
                    except Exception:
                        time.sleep(0.25)
                        continue
                    if seen != previous:
                        timeline.append({"at": round(time.time() - published, 3), "versions": seen})
                        print("versions", timeline[-1], flush=True)
                        previous = seen
                    if len(seen) == 5 and set(seen.values()) == {"1.2.8", "1.2.9"}:
                        mixed = True
                    if len(seen) == 5 and list(seen.values()).count("1.2.8") == 1 and negative is None:
                        negative = gate()
                        negative["versions_before"] = seen
                        try:
                            negative["versions_after"] = versions(c)
                        except Exception:
                            pass
                        report("Mixed-version zone request", negative.get("version_guard") is True
                               and negative.get("after_zones") == [] and negative.get("before_zones") == [],
                               result=negative)
                    if len(seen) == 5 and set(seen.values()) == {"1.2.9"}:
                        try:
                            update = c.updates.status()
                            if update.state == "idle":
                                all_new = True
                                break
                        except Exception:
                            pass
                    time.sleep(0.25)
                if all_new:
                    time.sleep(10)
            finally:
                STOP.set()
            traffic = requests.result()
            deployments = deploys.result()
        (OUT / "versions.json").write_text(json.dumps(timeline, indent=2) + "\n")
        current = c.updates.status()
        report("Automatic signed update", mixed and all_new and current.automatic,
               mixed=mixed, all_updated=all_new, automatic=current.automatic,
               state=current.state, current=current.version,
               last_check=current.last_check.result if current.last_check else None)
        report("Continuous HTTPS", traffic["sent"] >= 100 and traffic["failed"] == 0
               and traffic["max_dispatch_lag_s"] < 1 and all_new, **traffic)
        report("Continuous deploys", deployments["sent"] >= 2
               and deployments["sent"] == deployments["committed"] == deployments["ready"]
               and deployments["max_dispatch_lag_s"] < 1 and all_new, **deployments)
        if negative is None:
            report("Mixed-version zone request", False, reason="one old participant window not observed")
        if not all_new:
            return

        # Keep the check's two parts separate in time. No policy yet.
        for index in range(min(deployments["sent"], 12)):
            c.apps.remove(f"load-{index}")
        ready(c, app("placement-after", 3))
        after_placement = placement(c, "placement-after")
        after_web = placement(c, "web")
        after_state = state_files()
        after_scale = raw(c, "/v3/machine-scale")
        report("Omitted-zone placement and wire status", len(before_placement) == len(after_placement) == 3
               and spread(before_placement) == spread(after_placement)
               and before_web == after_web and "zones" not in before_scale and "zones" not in after_scale
               and {k: before_scale[k] for k in ("min", "max")} == {k: after_scale[k] for k in ("min", "max")},
               distribution_before=spread(before_placement), distribution_after=spread(after_placement),
               web_before=before_web, web_after=after_web, zone_field_before="zones" in before_scale,
               zone_field_after="zones" in after_scale)
        after_app_status = c.apps.status("web")
        report("App state and routes", before_spec == c.apps.get("web").to_dict()
               and before_app_status.generation == after_app_status.generation
               and len(before_state) == 3 and before_state == after_state and https(),
               declaration_equal=before_spec == c.apps.get("web").to_dict(),
               generation_before=before_app_status.generation, generation_after=after_app_status.generation,
               sentinel_count_before=len(before_state), sentinel_count_after=len(after_state),
               sentinels_equal=before_state == after_state)

        activated = gate()
        expected = ["us-east-1a", "us-east-1b", "us-east-1c"]
        report("Zone policy enabled after update", activated.get("accepted") is True
               and activated.get("before_zones") == [] and activated.get("after_zones") == expected,
               result=activated)
        # This process has the SDK from the exact 1.2.8 source tree, including MachineScale.
        c.deploy(MachineScale(min=1, max=3)).wait_ready(timeout="30s")
        final_scale = raw(c, "/v3/machine-scale")
        report("Old-client bounds preserve active policy", final_scale.get("zones") == expected
               and final_scale["min"] == 1 and final_scale["max"] == 3,
               min=final_scale["min"], max=final_scale["max"], zones=final_scale.get("zones"))


try:
    observe()
except Exception as failure:
    # Exception payloads can contain arbitrary request data. Store the type only.
    stack = traceback.extract_tb(failure.__traceback__)
    report("Check stopped", False, error_type=type(failure).__name__,
           location=[f"{Path(item.filename).name}:{item.lineno} {item.name}" for item in stack[-5:]])

required = {"SDK wire and worker settings", "Old five-member cluster", "Automatic signed update",
            "Mixed-version zone request", "Continuous HTTPS", "Continuous deploys",
            "Omitted-zone placement and wire status", "App state and routes",
            "Zone policy enabled after update", "Old-client bounds preserve active policy"}
sys.exit(0 if required <= RESULTS.keys() and all(RESULTS[k]["observed"] for k in required) else 1)
