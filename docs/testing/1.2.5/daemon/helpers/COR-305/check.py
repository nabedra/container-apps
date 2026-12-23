#!/usr/bin/env python3
"""COR-305: setup, joins, machine facts, events and labels on five machines, each with a fake metadata
service (imds.py) or none. run.sh brings the machines and fakes up and then calls this:

    check.py --mode product|control --out DIR

Prints one `CHECK <id> TRUE|FALSE ...` line per expectation of EXPECTED.md and writes results.json, the
machine JSON, the machine events, the fakes' request logs and the daemons' metadata journal lines to DIR.
No join token or API key is printed or written.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SHARED = os.path.normpath(os.path.join(HERE, "../shared"))
ROOT = os.path.normpath(os.path.join(HERE, "../../../../../.."))
sys.path[:0] = [HERE, SHARED, os.path.join(ROOT, "sdk/python/src")]

from clients import Direct, app, deploy, wait_ready  # noqa: E402
from imds import FIXTURES  # noqa: E402
from nabedra_container_apps import Cluster  # noqa: E402

PREFIX = os.environ["FIX_PREFIX"]
SUBNET = os.environ["FIX_SUBNET"]
WORK = os.environ.get("FIX_WORK", os.path.expanduser(f"~/nca127/live-{PREFIX}"))
ADDRESS = "169.254.169.254"
MACHINES = ["m1", "m2", "m3", "m4", "m5"]
FLAVOUR = {"m1": "hetzner", "m2": "aws", "m3": "gcp", "m4": "azure", "m5": None}
FIELDS = ("cloud", "zone", "instance_id", "instance_type")
FIXTURE = {m: dict(zip(FIELDS, FIXTURES[f] if f else (None,) * 4)) for m, f in FLAVOUR.items()}
CHECKS = []
OUT = None


def ip(m):
    return f"{SUBNET}.{10 + int(m[1:])}"


def say(text):
    print(time.strftime("%H:%M:%S ", time.gmtime()) + text, flush=True)


def check(ident, ok, detail):
    CHECKS.append({"id": ident, "ok": bool(ok), "detail": detail})
    say(f"CHECK {ident} {'TRUE' if ok else 'FALSE'} {detail}")


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def mx(m, script, stdin="", timeout=180):
    """`script` in bash on machine `m`: (exit code, stdout and stderr)."""
    done = subprocess.run(["docker", "exec", "-i", f"{PREFIX}-{m}", "bash", "-c", script], input=stdin,
                          capture_output=True, text=True, timeout=timeout)
    return done.returncode, (done.stdout + done.stderr).strip()


def redact(text):
    return re.sub(r"(nca_v1\.|ncaj_|ncal_)[A-Za-z0-9_.=-]+", "<credential>", text)


def save(name, value):
    with open(os.path.join(OUT, name), "w") as file:
        if isinstance(value, str):
            file.write(value + "\n")
        else:
            json.dump(value, file, indent=1, sort_keys=True)
            file.write("\n")


def wait_load():
    start = time.monotonic()
    while os.getloadavg()[0] >= 8 and time.monotonic() - start < 1800:
        time.sleep(30)
    return os.getloadavg()[0] < 8


def join(m, token):
    """`nca join` on `m`, timed inside the machine. The token goes over stdin."""
    script = (f"t0=$(date +%s%N); nca join --peer {ip('m1')}:7400 --token-stdin --advertise {ip(m)}:7400; rc=$?; "
              "t1=$(date +%s%N); echo \"JOIN rc=$rc ms=$(( (t1 - t0) / 1000000 ))\"")
    before = uptime()
    _, out = mx(m, script, stdin=token + "\n", timeout=240)
    after = uptime()
    found = re.search(r"JOIN rc=(\d+) ms=(\d+)", out)
    result = {"machine": m, "rc": int(found.group(1)) if found else None,
              "ms": int(found.group(2)) if found else None, "output": redact(out),
              "uptime_before": before, "uptime_after": after}
    say(f"join {m}: rc={result['rc']} {result['ms']} ms; {before}")
    return result


def main():
    global OUT
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["product", "control"], required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    OUT = args.out
    os.makedirs(OUT, exist_ok=True)
    say(f"start mode={args.mode}; {uptime()}")

    # ── the machines before anything of NCA runs ───────────────────────────────────────────────
    firmware = {}
    for m in MACHINES:
        _, firmware[m] = mx(m, "if [ -d /sys/class/dmi/id ]; then for f in sys_vendor product_name "
                               "chassis_asset_tag board_asset_tag; do echo \"$f=$(cat /sys/class/dmi/id/$f "
                               "2>/dev/null)\"; done; else echo 'no /sys/class/dmi/id'; fi")
    save("firmware.json", firmware)
    say(f"firmware: {firmware}")

    # ── nca setup on m1, joins ─────────────────────────────────────────────────────────────────
    say(f"nca setup on m1; {uptime()}")
    done = subprocess.run(["bash", os.path.join(SHARED, "cluster.sh"), "setup", "m1"], capture_output=True, text=True,
                          timeout=300)
    setup_text = redact(done.stdout + done.stderr)
    save("setup-m1.txt", setup_text)
    say(setup_text)
    if done.returncode:
        raise SystemExit("nca setup failed")
    key_file = os.path.join(WORK, "api_key")
    direct = Direct(key_file, [ip("m1")])
    with open(key_file) as file:
        cluster = Cluster(f"https://{ip('m1')}:7400", api_key=file.read().strip())

    spot = cluster.machines.invite(labels={"capacity_type": "spot"}, max_uses=2)
    say(f"invite with labels capacity_type=spot: token id {spot.id}, uses_left {spot.uses_left}")
    joins = [join("m2", spot.value), join("m3", spot.value)]
    joins.append(join("m4", cluster.machines.invite().value))

    # m5: show that nothing answers, then count the daemon's packets to the address.
    _, probe = mx("m5", f"curl -sS -m 5 -o /dev/null -w 'status=%{{http_code}} seconds=%{{time_total}}' "
                        f"http://{ADDRESS}/ 2>&1; echo \" curl_exit=$?\"")
    say(f"m5 before its join, curl to the address: {probe}")
    mx("m5", "nft -f - <<EOF\ntable inet cor305 {\n chain out { type filter hook output priority 0; "
             f"ip daddr {ADDRESS} counter; }}\n}}\nEOF")
    low = wait_load()
    say(f"load below 8 before m5's join: {low}; {uptime()}")
    # Invited after the wait: a token lives 15 min and the wait can take 30.
    fifth = join("m5", cluster.machines.invite().value)
    fifth["load_below_8"] = low
    joins.append(fifth)
    save("joins.json", joins)

    ids = {}
    end = time.monotonic() + 120
    while True:
        items = direct.json("GET", "/v3/machines")["items"]
        ids = {f"m{int(i['address'].split(':')[0].rsplit('.', 1)[1]) - 10}": i["id"] for i in items}
        if len(items) == 5 and all(i["state"] == "active" for i in items):
            break
        if time.monotonic() > end:
            say("not all machines active after 120 s: " + json.dumps([(i["address"], i["state"]) for i in items]))
            break
        time.sleep(2)
    name = {v: k for k, v in ids.items()}
    say(f"machine ids: {ids}")

    # ── machine JSON ───────────────────────────────────────────────────────────────────────────
    wire = {name[i["id"]]: i for i in direct.json("GET", "/v3/machines")["items"]}
    sdk = {name[x.id]: x for x in cluster.machines.list()}
    save("machines-after-join.json", wire)
    for m in MACHINES:
        got = {f: wire[m].get(f, "<absent>") for f in FIELDS}
        by_sdk = {f: getattr(sdk[m], f) for f in FIELDS}
        ident = "C2" if m == "m5" else f"C1-{m}"
        check(ident, got == FIXTURE[m] and by_sdk == FIXTURE[m],
              f"{FLAVOUR[m] or 'no service'}: wire {json.dumps(got)} sdk {json.dumps(by_sdk)}")
    if args.mode == "control":
        check("CONTROL-m2-null", all(wire["m2"][f] is None and getattr(sdk["m2"], f) is None for f in FIELDS),
              "the control build reports null for all four on the AWS machine")
    check("C3", fifth["rc"] == 0 and fifth["ms"] is not None and fifth["ms"] <= 15000 and wire["m5"]["state"] == "active",
          f"m5 join rc={fifth['rc']} {fifth['ms']} ms, state {wire['m5']['state']}, load below 8: {low}")
    _, counter = mx("m5", "nft list table inet cor305")
    sent = re.search(r"counter packets (\d+)", counter)
    check("fixture-m5-asked", sent and int(sent.group(1)) > 0,
          f"packets of m5 to the address during and after its join: {sent.group(1) if sent else None}; probe: {probe}")

    # ── labels of the join token ───────────────────────────────────────────────────────────────
    labels = {m: wire[m]["labels"] for m in MACHINES}
    check("C5", labels["m2"] == labels["m3"] == {"capacity_type": "spot"} and labels["m4"] == labels["m5"] == {},
          f"labels after the joins {json.dumps(labels)}")

    # ── events ─────────────────────────────────────────────────────────────────────────────────
    end = time.monotonic() + 240
    while True:
        events = direct.events()
        idle = {name.get(e["data"].get("machine_id")) for e in events if e.get("type") == "machine.idle"}
        if {"m2", "m3", "m4", "m5"} <= idle or time.monotonic() > end:
            break
        time.sleep(5)
    mine = [e for e in events if str(e.get("type", "")).startswith("machine.")]
    save("machine-events.json", mine)
    say("machine events: " + json.dumps([(e["type"], name.get(e["data"].get("machine_id"))) for e in mine]))
    for ident, kind, fields, wanted in (("E1", "machine.joined", FIELDS, MACHINES),
                                        ("E2", "machine.idle", FIELDS[1:], MACHINES[1:])):
        for m in wanted:
            found = [e["data"] for e in mine if e["type"] == kind and name.get(e["data"].get("machine_id")) == m]
            got = [{f: d.get(f, "<absent>") for f in fields} for d in found]
            want = {f: FIXTURE[m][f] for f in fields}
            ok = bool(found) and all(g == want for g in got)
            if kind == "machine.joined":
                ok = ok and all(d.get("labels") == labels[m] for d in found)
            check(f"{ident}-{m}", ok, f"{kind}: {len(found)} event(s) {json.dumps(got)} "
                                      f"keys {sorted(found[0]) if found else None}")

    # ── labels.list before, placement, label, list after ───────────────────────────────────────
    def listed(wanted):
        return sorted(name[x.id] for x in cluster.machines.list(labels=wanted))

    def lists(stage, cases):
        ok, seen = True, []
        for wanted, expected in cases:
            got = listed(wanted)
            seen.append({"labels": wanted, "got": got, "expected": expected})
            ok = ok and got == expected
        say(f"list {stage}: " + json.dumps(seen))
        return ok, seen

    before_ok, before = lists("before label()", [({"capacity_type": "spot"}, ["m2", "m3"]),
                                                 ({"capacity_type": "ondemand"}, []), ({"tier": "a"}, [])])

    os.environ["NCA_FIXTURE_IMAGE"] = f"{SUBNET}.29:5000/live/busybox:stable"

    def placement():
        pods = direct.json("GET", "/v3/apps/place/pods")["items"]
        return sorted((p["id"], name.get(p.get("machine_id")), p.get("state"), p.get("ready")) for p in pods)

    answer = direct.json("POST", "/v3/deploy", deploy(app("place", scale=5)))
    ready = wait_ready(lambda m, p: direct.request(m, p), answer["id"], timeout=180)
    say(f"app place, 5 pods: deployment {(ready['json'] or {}).get('state')}")
    table_before = placement()

    cluster.machines.label(ids["m2"], {"tier": "a", "capacity_type": None})
    m2 = cluster.machines.get(ids["m2"]).labels
    m3 = cluster.machines.get(ids["m3"]).labels
    check("C6", m2 == {"tier": "a"} and m3 == {"capacity_type": "spot"},
          f"after label(m2, tier=a, capacity_type=None): m2 {json.dumps(m2)}, m3 {json.dumps(m3)}")
    first_ok, first = lists("after label(m2)", [({"capacity_type": "spot"}, ["m3"]), ({"tier": "a"}, ["m2"])])
    cluster.machines.label(ids["m3"], {"tier": "a"})
    second_ok, second = lists("after label(m3)", [({"tier": "a"}, ["m2", "m3"]),
                                                  ({"tier": "a", "capacity_type": "spot"}, ["m3"]),
                                                  (None, MACHINES)])
    check("C7", before_ok and first_ok and second_ok, "list(labels=...) against the expected sets of each stage")
    save("lists.json", {"before": before, "after_m2": first, "after_m3": second})
    time.sleep(10)
    table_after = placement()
    save("placement.json", {"before_label_calls": table_before, "after_label_calls": table_after})
    say(f"placement before {json.dumps(table_before)}")
    say(f"placement after  {json.dumps(table_after)}")
    final = {name[i["id"]]: i for i in direct.json("GET", "/v3/machines")["items"]}
    save("machines-at-end.json", final)
    check("C1-at-end", all({f: final[m][f] for f in FIELDS} == FIXTURE[m] for m in MACHINES),
          "all five machines still report the same four fields at the end")

    # ── the fakes' logs and the daemons' journals ──────────────────────────────────────────────
    logs, journals = {}, {}
    for m in MACHINES:
        _, text = mx(m, "journalctl -u nca -o short-iso --no-pager | grep -i 'metadata' ; true")
        journals[m] = text.splitlines()
        if FLAVOUR[m]:
            _, text = mx(m, "cat /var/lib/nca-live/imds.jsonl")
            logs[m] = [json.loads(line) for line in text.splitlines() if line.startswith("{")]
            save(f"fake-{m}-{FLAVOUR[m]}.jsonl", text)
    save("journal-metadata.json", journals)
    check("fixture-journals", all(any("configured metadata_url" in line for line in journals[m]) for m in MACHINES),
          "every daemon logged that it reads the configured metadata_url")
    check("fixture-fakes", all(any(e["user_agent"].startswith("nca/") for e in logs[m]) for m in logs),
          "requests per fake: " + json.dumps({m: len(v) for m, v in logs.items()}))
    requests = logs["m2"]
    puts = [e for e in requests if e["method"] == "PUT" and e["path"] == "/latest/api/token"]
    reads = [e for e in requests if e not in puts]
    bare = [e for e in reads if e["token"] != "valid"]
    check("C4", puts and len(reads) >= 3 and not bare,
          f"AWS fake: {len(puts)} token PUTs, {len(reads)} other requests, {len(bare)} without a valid token "
          + json.dumps([(e["method"], e["path"], e["token"], e["status"]) for e in bare][:5]))

    # ── beside the control: its v1 read works when the fake accepts it ─────────────────────────
    if args.mode == "control":
        mx("m2", "touch /var/lib/nca-live/imds.jsonl.lenient && systemctl restart nca")
        end = time.monotonic() + 120
        got = {}
        while time.monotonic() < end:
            time.sleep(3)
            try:
                got = {f: direct.json("GET", f"/v3/machines/{ids['m2']}")[f] for f in FIELDS}
            except (OSError, RuntimeError) as error:
                say(f"read of m2: {error}")
                continue
            if got == FIXTURE["m2"]:
                break
        _, text = mx("m2", "cat /var/lib/nca-live/imds.jsonl")
        save("fake-m2-aws-lenient.jsonl", text)
        check("CONTROL-v1-works", got == FIXTURE["m2"],
              f"fake lenient, daemon of m2 restarted: m2 reports {json.dumps(got)}")

    say(f"end; {uptime()}")
    save("results.json", {"mode": args.mode, "checks": CHECKS})
    say(f"{sum(c['ok'] for c in CHECKS)} TRUE, {sum(not c['ok'] for c in CHECKS)} FALSE: "
        + " ".join(c["id"] for c in CHECKS if not c["ok"]))


if __name__ == "__main__":
    main()
