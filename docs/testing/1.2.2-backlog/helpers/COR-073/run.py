#!/usr/bin/env python3
"""COR-073 on a live cluster: the overlay carries full-size packets.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh). Three apps ``pa``,
``pb`` and ``pc`` of one pod each, ``connects_to`` in a ring (pa -> pb -> pc -> pa, each with TCP and UDP),
so every one of the 3 machine pairs has one sender pod and one receiver pod. Every pod runs ``pod.py serve``
(delivered with ``files``) and is also the sender for its own grant, started with ``docker exec`` in the
pod's container, so its traffic leaves the pod's own network namespace and carries the pod's address.

Per pair, from a cold state (`ip route get` shown before the first send): 100 UDP datagrams of (pod MTU - 28) bytes with IP_PMTUDISC_DO, 1 datagram one byte larger, then
a 256 MiB random TCP stream hashed at both ends. Before that: the MTU of every interface, the offload
settings of the interfaces involved, and the ICMP counters of every machine.

Usage: run.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX; NCA_BIN names the
binary of the cluster). Exit status 1 when a check fails. The admin key is never printed.
"""
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
IMAGE = f"{live.SUBNET}.29:5000/live/py:3.11"
RING = [("pa", "pb"), ("pb", "pc"), ("pc", "pa")]       # sender app -> receiver app
APPS = ["pa", "pb", "pc"]
EXTRA = ("pb", "pa")         # one more direction, TCP only: its destination has never been touched when its stream starts
STREAM_BYTES = 256 * 1024 * 1024
UDP_COUNT = 100
RAW = {"events": []}
CHECKS = []
T0 = time.monotonic()
OFFLOAD_KEYS = ["rx-checksumming", "tx-checksumming", "scatter-gather", "tcp-segmentation-offload",
                "generic-segmentation-offload", "generic-receive-offload", "large-receive-offload",
                "tx-udp-segmentation", "rx-udp-gro-forwarding", "tx-udp_tnl-segmentation"]


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def event(name, **data):
    RAW["events"].append({"t": round(time.monotonic() - T0, 1), "event": name, **data})
    say(f"{name} {json.dumps(data, default=str)[:600]}")


def save():
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        json.dump(RAW, f, indent=1, sort_keys=True, default=str)


def check(name, ok, **data):
    CHECKS.append({"check": name, "ok": bool(ok), **data})
    print("CHECK " + json.dumps(CHECKS[-1], sort_keys=True, default=str), flush=True)


def sh(*cmd, input=None, timeout=300, check_rc=True):
    r = subprocess.run(list(cmd), input=input, capture_output=True, text=True, timeout=timeout)
    if check_rc and r.returncode:
        raise RuntimeError(f"{' '.join(cmd)} exited {r.returncode}: {r.stderr.strip()}")
    return r.stdout


def m_of(mid):
    return "m" + str(int(mid))


def container_of(m, app):
    ids = live.mx(m, "docker", "ps", "-q", "--no-trunc", "--filter", "label=nca.alloc").split()
    for c in json.loads(live.mx(m, "docker", "inspect", *ids)) if ids else []:
        if c["Config"]["Labels"].get("nca.alloc", "").split("/")[0] == app:
            return c["Id"]
    return None


def pod_exec(m, cid, *args, timeout=300):
    out = live.mx(m, "docker", "exec", cid, "python", "-u", "/opt/t/pod.py", *args, timeout=timeout)
    return json.loads(out.strip().splitlines()[-1])


def host_pid_with_netns(inode_text):
    """A process on the WSL host that lives in the network namespace named ``net:[inode]``."""
    script = ('for p in /proc/[0-9]*; do [ "$(readlink $p/ns/net 2>/dev/null)" = "$1" ] && { echo ${p#/proc/}; break; }; done')
    return sh("sudo", "-n", "bash", "-c", script, "x", inode_text.strip()).strip()


def netns_report(pid, ifaces=None):
    """``ethtool -k`` features and ``ip -d link`` of the interfaces in the namespace of host process ``pid``."""
    links = json.loads(sh("sudo", "-n", "nsenter", "-t", pid, "-n", "ip", "-d", "-j", "link", "show"))
    res = {}
    for link in links:
        name = link["ifname"]
        if ifaces and name not in ifaces and not (name.startswith("veth") and "veth*" in ifaces):
            continue
        text = sh("sudo", "-n", "nsenter", "-t", pid, "-n", "ethtool", "-k", name.split("@")[0], check_rc=False)
        feats = {}
        for line in text.splitlines():
            m = re.match(r"^([\w.-]+): (on|off)( \[(.*)\])?", line.strip())
            if m:
                feats[m[1]] = m[2] + (f" [{m[4]}]" if m[4] else "")
        res[name] = {"mtu": link.get("mtu"), "gso_max_size": link.get("gso_max_size"),
                     "gro_max_size": link.get("gro_max_size"), "gso_max_segs": link.get("gso_max_segs"),
                     "tso_max_size": link.get("tso_max_size"),
                     "offload": {k: feats.get(k) for k in OFFLOAD_KEYS}, "ethtool_k": text}
    return res


def icmp_counters(m):
    text = live.mx(m, "cat", "/proc/net/snmp")
    lines = [l for l in text.splitlines() if l.startswith("Icmp:") or l.startswith("Ip:")]
    out = {}
    for head, vals in zip(lines[0::2], lines[1::2]):
        out.update(dict(zip(head.split()[1:], map(int, vals.split()[1:]))))
    return {k: out[k] for k in ("InDestUnrachs", "OutDestUnrachs", "InDestUnreachs", "OutDestUnreachs",
                                "FragCreates", "FragFails", "ForwDatagrams", "OutNoRoutes") if k in out}


def main():
    os.makedirs(OUT, exist_ok=True)
    cluster = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
    RAW["meta"] = {"prefix": live.PREFIX, "subnet": live.SUBNET, "nca_bin": os.environ.get("NCA_BIN", ""),
                   "load": open("/proc/loadavg").read().strip(), "image": IMAGE}
    src = open(os.path.join(HERE, "pod.py")).read()
    peer = dict(RING)
    # The scheduler packs pods onto the first machine, so each app is pinned to its own machine with a machine
    # label and `requires` (the documented placement control). The check after the deploy still asks where
    # the pods really are, and nothing is measured unless they are on 3 different machines.
    home = {"pa": "m1", "pb": "m2", "pc": "m3"}
    ids = {m.address.split(":")[0]: m.id for m in cluster.machines.list()}
    for a, m in home.items():
        cluster.machines.label(ids[live.ip_of(m)], {"cor073": a})
    event("labels", labels={a: [m, ids[live.ip_of(m)]] for a, m in home.items()})
    apps = [App(a, image=IMAGE, command=["python", "-u", "/opt/t/pod.py", "serve"], port=8080, health="/",
                reserved_cpu=0.25, reserved_memory="512Mi", max_memory="1Gi", stop_timeout="1s",
                files={"/opt/t/pod.py": src}, requires={"cor073": a}, connects_to=[peer[a], peer[a] + "/udp"] + ([EXTRA[1]] if a == EXTRA[0] else [])) for a in APPS]
    event("deploy", apps=[(a.id, list(a.connects_to)) for a in apps])
    for a in apps:
        want = sorted([peer[a.id], peer[a.id] + "/udp"] + ([EXTRA[1]] if a.id == EXTRA[0] else []))
        assert sorted(a.connects_to) == want
    cluster.deploy(*apps).wait_ready(timeout="300s")
    live.wait_until("3 ready pods", lambda: all(
        any(p.ready for p in cluster.apps.pods(a)) for a in APPS), 180, every=2)
    time.sleep(5)
    pods = {a: cluster.apps.pods(a)[0] for a in APPS}
    RAW["pods"] = {a: {"id": p.id, "machine_id": p.machine_id, "state": p.state, "ready": p.ready,
                       "addresses": p.addresses, "generation": p.generation} for a, p in pods.items()}
    machine = {a: m_of(p.machine_id) for a, p in pods.items()}
    cid = {a: container_of(machine[a], a) for a in APPS}
    event("placement", pods=RAW["pods"], machine=machine)
    check("the 3 pods are on 3 different machines", len(set(machine.values())) == 3, machine=machine)
    check("every pod ready", all(p.ready and p.state == "ready" for p in pods.values()))
    if len(set(machine.values())) != 3:
        print("PRECONDITION FAILED: pods are not on 3 different machines; nothing measured")
        with open(os.path.join(OUT, "checks.json"), "w") as f:
            json.dump(CHECKS, f, indent=1, sort_keys=True, default=str)
        return 1
    
    # ---- interfaces: MTU and offload
    mtu = {"machines": {}, "pods": {}}
    for m in ["m1", "m2", "m3", "m4"]:
        links = json.loads(live.mx(m, "ip", "-j", "link", "show"))
        mtu["machines"][m] = {l["ifname"].split("@")[0]: l["mtu"] for l in links}
    for a in APPS:
        mtu["pods"][a] = pod_exec(machine[a], cid[a], "mtu")
    RAW["mtu"] = mtu
    event("mtu", **mtu)
    used = sorted(set(machine.values()))
    check("uplink eth0 MTU is 1500 on all 3 machines in use", all(mtu["machines"][m]["eth0"] == 1500 for m in used),
          uplinks={m: mtu["machines"][m]["eth0"] for m in used})
    check("pod interface MTU is at most 1450", all(mtu["pods"][a]["eth0"] <= 1450 for a in APPS),
          pod_mtu={a: mtu["pods"][a]["eth0"] for a in APPS},
          overlay_mtu={m: mtu["machines"][m].get("nca-wg") for m in used})

    off = {"machines": {}, "pods": {}}
    pod_pid = {}
    for m in used:
        pid = sh("docker", "inspect", "-f", "{{.State.Pid}}", live.container(m)).strip()
        off["machines"][m] = netns_report(pid, {"eth0", "nca0", "nca-wg", "veth*"})
    for a in APPS:
        ns = live.mx(machine[a], "docker", "exec", cid[a], "readlink", "/proc/self/ns/net")
        pid = host_pid_with_netns(ns)
        pod_pid[a] = pid
        off["pods"][a] = netns_report(pid, {"eth0"}) if pid else {}
    RAW["offload"] = {k: {n: {i: {kk: vv for kk, vv in d.items() if kk != "ethtool_k"} for i, d in ifs.items()}
                          for n, ifs in v.items()} for k, v in off.items()}
    for k, v in off.items():
        for n, ifs in v.items():
            with open(os.path.join(OUT, f"ethtool-{k}-{n}.txt"), "w") as f:
                for i, d in ifs.items():
                    f.write(f"## {n} {i} mtu={d['mtu']} gso_max_size={d['gso_max_size']} gro_max_size={d['gro_max_size']}\n{d['ethtool_k']}\n")
    event("offload", offload=RAW["offload"])

    if not all(pod_pid.get(a) for a in APPS):
        print("PRECONDITION FAILED: a pod's namespace was not found on the host; nothing measured")
        return 1

    def route_get(a, dest):
        """``ip route get`` for ``dest`` in pod ``a``'s namespace: shows a cached path MTU (``mtu N``) if there is one."""
        return sh("sudo", "-n", "nsenter", "-t", pod_pid[a], "-n", "ip", "route", "get", dest).strip()

    icmp0 = {m: icmp_counters(m) for m in used}
    results = {}
    for sender, recv in RING:
        sm, rm = machine[sender], machine[recv]
        pair = f"{sender}({sm}) -> {recv}({rm})"
        res = {"pair": pair, "sender": sender, "receiver": recv, "sender_machine": sm, "receiver_machine": rm}
        results[pair] = res
        event("pair start", pair=pair, load=open("/proc/loadavg").read().strip())
        dest = RAW["pods"][recv]["addresses"][0]
        res["route_before_first_send"] = route_get(sender, dest)
        event("route before the first send", pair=pair, route=res["route_before_first_send"])
        tag_max, tag_over = f"MAX{sender[-1]}", f"OVR{sender[-1]}"       # 4 bytes each
        res["udp_max"] = pod_exec(sm, cid[sender], "udp", f"{recv}.internal", tag_max, str(UDP_COUNT), "0")
        res["udp_over"] = pod_exec(sm, cid[sender], "udp", f"{recv}.internal", tag_over, "1", "1")
        time.sleep(1)
        res["udp_max_report"] = pod_exec(rm, cid[recv], "report", tag_max)
        res["udp_over_report"] = pod_exec(rm, cid[recv], "report", tag_over)
        event("udp done", pair=pair, udp_max=res["udp_max"], udp_over=res["udp_over"],
              max_received=res["udp_max_report"]["received"], max_ok=res["udp_max_report"]["content_ok"],
              over_received=res["udp_over_report"]["received"])
        res["address_matches_receiver_pod"] = res["udp_max"]["address"] in RAW["pods"][recv]["addresses"]
        res["route_after_udp"] = route_get(sender, dest)
        t = time.monotonic()
        res["tcp"] = pod_exec(sm, cid[sender], "tcp", f"{recv}.internal", f"s-{sender}-{recv}", str(STREAM_BYTES), timeout=400)
        res["tcp_wall_incl_generation"] = round(time.monotonic() - t, 1)
        event("tcp done", pair=pair, tcp=res["tcp"], wall=res["tcp_wall_incl_generation"], load=open("/proc/loadavg").read().strip())
        res["route_after_tcp"] = route_get(sender, dest)
        save()
    # one more direction, TCP only, from a cold state
    s2, r2 = EXTRA
    pair = f"{s2}({machine[s2]}) -> {r2}({machine[r2]}) [extra, TCP only]"
    dest = RAW["pods"][r2]["addresses"][0]
    res = {"pair": pair, "sender": s2, "receiver": r2, "route_before_first_send": route_get(s2, dest)}
    results[pair] = res
    event("route before the first send", pair=pair, route=res["route_before_first_send"])
    res["tcp"] = pod_exec(machine[s2], cid[s2], "tcp", f"{r2}.internal", f"s-{s2}-{r2}", str(STREAM_BYTES), timeout=400)
    res["route_after_tcp"] = route_get(s2, dest)
    event("tcp done", pair=pair, tcp=res["tcp"], load=open("/proc/loadavg").read().strip())
    RAW["results"] = results
    RAW["icmp"] = {"before": icmp0, "after": {m: icmp_counters(m) for m in used}}

    for pair, r in results.items():
        tc = r["tcp"]
        check(f"{pair}: no path MTU cached towards the receiver before the first send", "mtu" not in r["route_before_first_send"],
              route=r["route_before_first_send"])
        check(f"{pair}: 256 MiB TCP stream, SHA-256 equal at both ends", tc["match"],
              sender=tc["sender_sha256"], receiver=tc["receiver_sha256"], bytes=tc["receiver_bytes"], mss=tc["mss"])
        check(f"{pair}: 256 MiB TCP stream completes within 60 s",
              tc["sender_seconds_first_byte_to_receiver_answer"] <= 60 and tc["receiver_seconds"] <= 60,
              sender_s=tc["sender_seconds_first_byte_to_receiver_answer"], receiver_s=tc["receiver_seconds"])
        if "udp_max" not in r:
            continue
        mx_, ov, rp, orp = r["udp_max"], r["udp_over"], r["udp_max_report"], r["udp_over_report"]
        check(f"{pair}: pod MTU - 28 is the payload used", mx_["payload"] == mx_["pod_mtu"] - 28,
              payload=mx_["payload"], pod_mtu=mx_["pod_mtu"])
        check(f"{pair}: destination name resolves to the receiver pod", r["address_matches_receiver_pod"],
              address=mx_["address"], receiver=RAW["pods"][r["receiver"]]["addresses"])
        check(f"{pair}: the very first full-size datagram arrived", 0 in rp["seqs"], first_seq_received=0 in rp["seqs"])
        check(f"{pair}: at least 99 of 100 maximum-size datagrams arrive with the right content",
              rp["content_ok"] >= 99, received=rp["received"], content_ok=rp["content_ok"],
              sender_sent_ok=mx_["sent_ok"], send_errors=mx_["send_errors"], lengths=rp["lengths"])
        check(f"{pair}: one byte larger with DF is refused at the sender with EMSGSIZE and does not arrive",
              ov["sent_ok"] == 0 and list(ov["send_errors"]) == ["EMSGSIZE: Message too long"] and orp["received"] == 0,
              send_errors=ov["send_errors"], sent_ok=ov["sent_ok"], receiver_got=orp["received"], payload=ov["payload"])
    save()
    with open(os.path.join(OUT, "checks.json"), "w") as f:
        json.dump(CHECKS, f, indent=1, sort_keys=True, default=str)
    failed = [c["check"] for c in CHECKS if not c["ok"]]
    print(f"FAILED {len(failed)}: {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    finally:
        save()
    sys.exit(code)
