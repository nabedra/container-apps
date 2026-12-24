#!/usr/bin/env python3
"""What every machine of the cluster holds, as one JSON file: observe.py PREFIX MACHINES_TSV OUT.

No key, token or log is read: versions, container and image names, whether Caddy's directory is there,
the units of the new ingress, the daemon's ingress.json (1.2.6: the phase of the move), whether the
clean-up time is in the node's config, and the machine as the API shows it (1.2.6: ingress_note)."""
import json
import subprocess
import sys
import time

prefix, table, out = sys.argv[1:]
ids = {}
for line in open(table):
    name, machine_id = line.split("\t")[:2]
    ids[name] = machine_id


def run(args):
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return None
    return done.stdout.strip() if done.returncode == 0 else None


result = {"t": time.time(), "machines": {}}
for name, machine_id in sorted(ids.items()):
    box = f"{prefix}-{name}"
    if run(["docker", "inspect", "-f", "{{.State.Running}}", box]) != "true":
        result["machines"][name] = {"running": False}
        continue
    inside = lambda *words: run(["docker", "exec", box, *words])
    shown = run(["docker", "exec", f"{prefix}-m1", "nca", "--json", "machine", "get", machine_id])
    result["machines"][name] = {
        "running": True, "id": machine_id,
        "version": inside("nca", "version"),
        "containers": (inside("docker", "ps", "-a", "--format", "{{.Names}} {{.Image}} {{.State}}") or "").splitlines(),
        "images": (inside("docker", "images", "-a", "--format", "{{.Repository}}:{{.Tag}}") or "").splitlines(),
        "caddy_dir": inside("sh", "-c", "test -e /var/lib/nca/caddy && echo yes || echo no"),
        "ingress_file": inside("sh", "-c", "cat /var/lib/nca/ingress.json 2>/dev/null || true"),
        "units": (inside("sh", "-c", "systemctl list-units --all --plain --no-legend 'nca-ingress*' | awk '{print $1, $3, $4}'") or "").splitlines(),
        "short_stay": inside("sh", "-c", "grep -q ingress_caddy_stay /etc/nca/config.json && echo yes || echo no"),
        "extra_root": inside("sh", "-c", "grep -q nca-issuer-root /etc/nca/config.json && echo yes || echo no"),
        "shown": json.loads(shown) if shown else None,
    }
open(out, "w").write(json.dumps(result, indent=1) + "\n")
for name, m in result["machines"].items():
    ours = [c for c in m.get("containers", []) if "caddy" in c or "coredns" in c or "resolver" in c]
    shown = m.get("shown") or {}
    print(name, m.get("version"), "caddy_dir", m.get("caddy_dir"), "proxy containers", ours,
          "ingress", shown.get("ingress"), "note", repr(shown.get("ingress_note")) if "ingress_note" in shown else "(no field)",
          "ingress.json", m.get("ingress_file") or "none", "units", m.get("units"), "short stay", m.get("short_stay"), "issuing root in config", m.get("extra_root"))
