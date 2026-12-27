"""Exercise an automatic upgrade, old invitations and restore on an isolated local fleet."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import traceback

from nabedra_container_apps import Route, Updates
from nabedra_container_apps._key import ApiKey

# Use the same live HTTP client, traffic clocks and Ready polling as the growth record.
import live
from live import api

clock, mx, cli, wait, record = live.clock, live.mx, live.cli, live.wait, live.record
source = f"https://{live.subnet}.40:8443"
candidate_hash = sys.argv[2]
old, new = "1.2.9", "1.2.10"
original = "ABCD"


def active(letters):
    rows = live.machines()
    if all(rows.get(a, {}).get("state") == "active" for a in letters):
        return rows


def hosts(letters):
    return wait("active " + letters, lambda: active(letters), clock() + 120)


def invite(role=None):
    args = ["--role", role] if role else []
    return cli("A", "machine", "invite", *args)


def legacy_join(a, grant):
    cli(a, "join", "--peer", live.addresses["A"] + ":7400", "--token-stdin",
        "--advertise", live.addresses[a] + ":7400", data=grant["value"] + "\n", timeout=180)


def observe(stage, version):
    rows = hosts(original)
    ids = {a: rows[a]["id"] for a in original}
    status = wait("three votes", lambda: (s if (s := api("cluster/status"))["quorum_available"]
                                         and set(s["voter_ids"]) == {ids[a] for a in "ABC"} else None),
                  clock() + 120)
    roles = {a: rows[a]["role"] for a in original}
    constraints = {a: rows[a].get("constraint") for a in original}
    versions = {a: rows[a]["daemon_version"] for a in original}
    apps = {}
    for app in ("probe", "resident"):
        pods = api(f"apps/{app}/pods")["items"]
        apps[app] = sorted((p["id"], p["generation"]) for p in pods if p["ready"])
    valid = (roles == dict(A="controller", B="controller", C="controller", D="worker")
             and set(versions.values()) == {version} and all(apps.values())
             and (version == old or constraints == roles))
    snapshot = dict(cluster=status["id"], machine_ids=ids, roles=roles, apps=apps)
    record(stage, valid, voters=status["voter_ids"], versions=versions, constraints=constraints, **snapshot)
    return snapshot


def policy(automatic):
    body = {"resources": [{"kind": "updates", "spec": Updates(automatic=automatic, source=source).to_dict()}]}
    api("deploy", body)
    return wait("policy", lambda: s if (s := api("update"))["automatic"] == automatic
                and s["source"] == source else None, clock() + 30)


def advance():
    begun = clock()
    first = policy(True)
    record("scheduled", first["automatic"], next_ms=first["next_check"], wall_ms=round(time.time()*1000))
    previous = None
    denied = False
    while clock() - begun < 540:
        try:
            view = api("update")
        except (OSError, RuntimeError, live.http.client.HTTPException):
            time.sleep(.25)
            continue
        versions = {m["machine_id"]: m["version"] for m in view["machines"]}
        state = (versions, view["state"], view["target"])
        if previous != state:
            check = view.get("last_check") or {}
            record("roll", view["state"] != "stopped", versions=versions, update=view["state"],
                   target=view["target"], result=check.get("result"), checked_ms=check.get("at"))
            previous = state
        if view["state"] == "stopped":
            raise RuntimeError("update stopped")
        if not denied and set(versions.values()) == {old, new}:
            # Exercise the new reader once. A 404 or a transport error is not a rejection.
            updated = next(a for a, ident in baseline["machine_ids"].items() if versions[ident] == new)
            probe = mx(updated, "nca", "--context", "local", "--json", "machine", "invite",
                       "--role", "auto", check=False)
            blocked = "automatic invitations require a completed cluster update" in probe.stderr + probe.stdout
            denied = True
            record("mixed grant", blocked and probe.returncode != 0, via=updated, exit=probe.returncode,
                   requires_convergence=blocked)
        if len(versions) == 4 and set(versions.values()) == {new} and view["state"] == "idle":
            record("converged", denied and view["automatic"] and view["last_check"]["version"] == new,
                   seconds=live.elapsed(begun))
            return
        time.sleep(.25)
    raise RuntimeError("upgrade deadline")


def run_upgrade():
    global baseline
    setup = cli("A", "setup", "--name", "vctl005", "--advertise", live.addresses["A"] + ":7400",
                timeout=180)
    live.key = ApiKey.parse(setup["api_key"])
    # Prepare the old cluster before enabling the scheduled check against the local source.
    policy(False)
    for a in "BCD":
        legacy_join(a, invite("worker" if a == "D" else "controller"))
        hosts(a)
    for app in ("probe", "resident"):
        options = {"routes": [Route(live.domain, https=False)]} if app == "probe" else {}
        if not live.deploy(app, **options):
            raise RuntimeError("initial app")
    wait("route", lambda: live.get_route("A", live.domain) == 200, clock() + 60)
    baseline = observe("before", old)
    grants = [invite(r) for r in ("worker", "controller", "worker")]
    load = threading.Thread(target=live.traffic)
    load.start()
    try:
        advance()
    finally:
        live.stop.set()
        load.join()
    record("preserved", observe("after", new) == baseline)
    hashes = [mx(a, "sha256sum", "/usr/local/bin/nca").stdout.split()[0] for a in original]
    record("installed", hashes == [candidate_hash]*4, hashes=hashes)
    log = Path(os.environ["FIX_WORK"]) / "src/source/access.log"
    fetches = [json.loads(line) for line in log.read_text().splitlines()]
    complete = [e for e in fetches if e.get("phase") == "end" and e["status"] == 200 and e["complete"]]
    paths = [e["path"] for e in complete]
    receivers = sorted(e["client"] for e in complete if e["path"] == "/nca-linux-amd64")
    record("signed source", {"/release.json", "/release.json.sig"} <= set(paths)
           and set(receivers) == {live.addresses[a] for a in original}, downloads=receivers, requests=paths)
    return grants


def compatibility(grants):
    old_cli = mx("A", "nca-old", "--version").stdout.strip()
    machine = baseline["machine_ids"]["D"]
    result = mx("A", "nca-old", "--context", "local", "--json", "machine", "label",
                machine, "legacy=accepted", check=False)
    record("old client write", old in old_cli and result.returncode == 0
           and hosts("D")["D"]["labels"].get("legacy") == "accepted", version=old_cli, exit=result.returncode)
    for a, grant in zip("EFG", grants):
        if a == "G":
            script = grant["bootstrap"]
            assert "nca join --peer" in script and "--token-stdin" in script
            mx(a, "sh", "-s", data=script, timeout=180)
        else:
            legacy_join(a, grant)
        m = hosts(a)[a]
        role = "controller" if a == "F" else "worker"
        record("legacy " + ("bootstrap" if a == "G" else role),
               m["role"] == m["constraint"] == role and m["daemon_version"] == new,
               host=a, role=m["role"], constraint=m["constraint"], zone=m["zone"])
    default = invite()
    record("upgraded default", default["scope"] == "join-as-worker", scope=default["scope"])
    auto = invite("auto")
    cli("H", "join", data=auto["value"] + "\n", timeout=180)
    m = hosts("H")["H"]
    record("explicit auto", auto["scope"] == "join-auto" and m["constraint"] == "auto"
           and m["role"] == "worker" and not m["voter"], role=m["role"], constraint=m["constraint"])


def transfer(path):
    # Pipe in memory from the old host into a fresh recovery machine. No files enter evidence.
    def command(a, *args):
        return ["docker", "exec", "-i", f"{live.prefix}-m{ord(a)-64}", *args]
    data = subprocess.run(command("A", "cat", path), check=True, capture_output=True, timeout=45).stdout
    subprocess.run(command("I", "sh", "-ec", "umask 077; cat >" + path),
                   input=data, capture_output=True, check=True, timeout=45)


def restore():
    grant = invite("auto")
    placements = cli("A", "machine", "plan", "--layout", "resilient", "--zones", "local-a,local-b,local-c",
                     "--budget", "1")["placements"]
    placement, = placements
    backup = cli("A", "cluster", "backup", "--out", "/tmp/cluster.db", timeout=120)
    authority = cli("A", "cluster", "restore-authority", "--out", "/tmp/current.json")
    query = ("SELECT count(*) FROM token WHERE scope='join-auto' AND state='active' AND uses_left=1;"
             "SELECT count(*) FROM machine_placement WHERE machine IS NULL AND instance IS NULL;")
    pending = mx("A", "sqlite3", "-readonly", "/tmp/cluster.db", query).stdout.split()
    record("backup", pending == ["1", "1"] and placement["profile"] == "controller", bytes=backup["bytes"],
           unused_grants=int(pending[0]), pending_reservations=int(pending[1]), profile=placement["profile"])
    transfer("/tmp/cluster.db")
    transfer("/tmp/current.json")
    # Fence all old hosts before the recovery bootstrap.
    for a in "ABCDEFGH":
        subprocess.run(["docker", "pause", f"{live.prefix}-m{ord(a)-64}"], check=True, capture_output=True)
    cli("I", "setup", "--restore", "/tmp/cluster.db", "--restore-authority", "/tmp/current.json",
        "--restore-authority-sha256", authority["sha256"], "--advertise", live.addresses["I"] + ":7400",
        timeout=180)
    s = cli("I", "cluster", "status")
    cleared = live.sql("I", "state", query).split()
    record("restore", s["id"] == baseline["cluster"] and cleared == ["0", "0"],
           cluster=s["id"], unused_grants=int(cleared[0]), pending_reservations=int(cleared[1]))
    claim = mx("I", "nca", "--context", "local", "--json", "machine", "claim", "--reservation",
               placement["reservation"], "--instance-id", "probe-instance", check=False)
    stale = "placement is expired, used or not assigned" in claim.stderr + claim.stdout
    record("stale reservation", claim.returncode != 0 and stale, exit=claim.returncode, refused=stale)
    rejection = mx("J", "nca", "--context", "local", "--json", "join", "--peer", live.addresses["I"] + ":7400",
                   data=grant["value"] + "\n", check=False, timeout=150)
    refused = "another cluster CA" in rejection.stderr + rejection.stdout
    record("stale grant", rejection.returncode != 0 and refused, exit=rejection.returncode, foreign_ca=refused)


if __name__ == "__main__":
    try:
        legacy = run_upgrade()
        try:
            compatibility(legacy)
        finally:
            restore()
    except Exception as error:
        # Never publish exception text, process arguments, invitations or raw CLI output.
        record("interrupted", False, reason=type(error).__name__, detail=str(error) if type(error) is RuntimeError else None,
               lines=[f"{frame.name}:{frame.lineno}" for frame in traceback.extract_tb(error.__traceback__)])
    record("summary", not live.failed, failed=live.failed[:])
    sys.exit(bool(live.failed))
