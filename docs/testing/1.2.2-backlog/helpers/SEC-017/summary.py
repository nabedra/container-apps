#!/usr/bin/env python3
"""SEC-017: reads OUT_DIR/<case>/ (raw.json, attack.jsonl, e.jsonl, c_served.jsonl, t_served.jsonl, the three pcap files)
and prints one block per case with the numbers the note quotes. Standard library only; the pcap files are parsed here, so
the count does not depend on a second run of tcpdump. Usage: summary.py OUT_DIR [case ...]"""
import collections
import gzip
import json
import os
import struct
import sys

HDR = {1: 14, 101: 0, 12: 0, 113: 16, 276: 20}   # EN10MB, RAW, RAW, LINUX_SLL, LINUX_SLL2


def opened(path):
    """Bytes of the file, or of its .gz twin (large assets are stored compressed)."""
    if os.path.exists(path):
        return open(path, "rb").read()
    if os.path.exists(path + ".gz"):
        return gzip.open(path + ".gz").read()
    return None


def packets(path):
    """(epoch, src, dst, tcp_flags, dport, sport) of every IPv4 TCP packet in a classic pcap file."""
    data = opened(path)
    if data is None or len(data) < 24:
        return
    magic = struct.unpack("<I", data[:4])[0]
    end = "<" if magic in (0xA1B2C3D4, 0xA1B23C4D) else ">"
    nano = magic in (0xA1B23C4D, 0x4D3CB2A1)
    link = struct.unpack(end + "I", data[20:24])[0]
    off = 24
    while off + 16 <= len(data):
        sec, frac, caplen, _ = struct.unpack(end + "IIII", data[off:off + 16])
        pkt = data[off + 16:off + 16 + caplen]
        off += 16 + caplen
        h = HDR.get(link, 0)
        ip = pkt[h:]
        if len(ip) < 40 or ip[0] >> 4 != 4 or ip[9] != 6:
            continue
        ihl = (ip[0] & 15) * 4
        tcp = ip[ihl:]
        if len(tcp) < 14:
            continue
        yield (sec + frac / (1e9 if nano else 1e6), ".".join(map(str, ip[12:16])), ".".join(map(str, ip[16:20])),
               tcp[13], struct.unpack(">H", tcp[2:4])[0], struct.unpack(">H", tcp[0:2])[0])


def count(path, src=None, dst=None, syn_only=False, synack_only=False, since=None, until=None):
    n = 0
    for t, s, d, fl, dp, _sp in packets(path):
        if (src and s != src) or (dst and d != dst):
            continue
        if since is not None and t < since:
            continue
        if until is not None and t > until:
            continue
        if syn_only and (fl & 0x12) != 0x02:
            continue
        if synack_only and (fl & 0x12) != 0x12:
            continue
        n += 1
    return n


def live_ip(machine):
    return {"m1": "172.31.242.11", "m2": "172.31.242.12", "m3": "172.31.242.13"}[machine]


def jl(path):
    data = opened(path)
    return [json.loads(l) for l in data.decode().splitlines() if l.strip()] if data else []


def case(out, name):
    d = os.path.join(out, name)
    raw = json.load(open(os.path.join(d, "raw.json")))
    ev = {e["e"]: e for e in raw["events"]}
    r = {"case": name, "fault": raw["config"]["mode"], "S": raw["config"]["S"], "O": raw["config"]["O"]}
    r["leader_before"] = ev["leader"]["leader_id"]
    r["leader_after"] = ev.get("leader_after_fault", {}).get("leader_id")
    ready = ev["ready"]
    X, a_ip = ready["X"], ready["a_ip"]
    r["X"], r["a_ip"] = X, a_ip
    r["precondition_a_to_X"] = raw["precondition_a_to_X"]["tally"]
    r["control_d_to_X"] = raw["control_d_to_X"]
    r["S_after_fault"] = {k: raw.get("S_after_fault", {}).get(k) for k in ("containers", "socket", "systemd")}
    r["S_rule_for_X_after_fault"] = bool(raw.get("S_after_fault", {}).get("rule_for_X_still"))
    r["stale_precheck_a_to_X"] = raw.get("stale_precheck_a_to_X")
    c = raw["c_address"]
    r["c_address"], r["same_as_X"], r["c_pending_s"] = c["c_address"], c["same"], c["pending_seconds"]
    if not c["same"]:
        return r
    t_rm = ev["b_removed"]["t"]
    t_atk = ev["attack_start"]["t"]
    t_end = ev["attack_done"]["t"]
    r["s_from_c_holds_to_first_attempt"] = ev["attack_start"]["seconds_after_c_holds"]
    att = jl(os.path.join(d, "attack.jsonl"))
    r["sender"] = dict(collections.Counter((a["result"] if a["result"] != "reached" else "reached:" + a["reply"]["app"]) for a in att))
    r["attempts"] = len(att)
    srv = jl(os.path.join(d, "c_served.jsonl"))
    listen = next((x["t"] for x in srv if x.get("event") == "listening"), None)
    r["c_listening_after_attack_start_s"] = round(listen - t_atk, 2) if listen else None
    r["receiver_log_from_a"] = sum(1 for x in srv if x.get("peer") == a_ip)
    r["attempts_started_before_c_listened"] = sum(1 for a in att if listen and a["t"] < listen)
    r["attempts_started_after_c_listened"] = sum(1 for a in att if listen and a["t"] >= listen)
    r["c_netns_syn_from_a"] = count(os.path.join(d, "c_netns.pcap"), src=a_ip, dst=X, syn_only=True, since=t_atk)
    r["c_netns_synack_to_a"] = count(os.path.join(d, "c_netns.pcap"), src=X, dst=a_ip, synack_only=True, since=t_atk)
    r["R_overlay_syn_from_a"] = count(os.path.join(d, "R_overlay.pcap"), src=a_ip, dst=X, syn_only=True, since=t_atk)
    r["R_overlay_any_from_a_during_window"] = count(os.path.join(d, "R_overlay.pcap"), src=a_ip, since=t_atk, until=t_end + 2)
    e = jl(os.path.join(d, "e.jsonl"))
    r["e_allowed"] = dict(collections.Counter((a["result"] if a["result"] != "reached" else "reached:" + a["reply"]["app"]) for a in e))
    r["e_first_answer_after_attack_start_s"] = raw.get("allowed_client_e", {}).get("first_reached_after_attack_start_s")
    out = jl(os.path.join(d, "c_out.jsonl"))
    r["c_to_t"] = dict(collections.Counter(a["result"] for a in out))
    ts = jl(os.path.join(d, "t_served.jsonl"))
    r["t_log_from_X_before_b_removed"] = sum(1 for x in ts if x.get("peer") == X and x["t"] < t_rm)
    r["t_log_from_X_after_b_removed"] = sum(1 for x in ts if x.get("peer") == X and x["t"] >= t_rm)
    r["t_netns_syn_from_X_after_b_removed"] = count(os.path.join(d, "t_netns.pcap"), src=X, syn_only=True, since=t_rm)
    wg = raw.get("wg", {})
    for tag, w in wg.items():
        r["wg_" + tag] = {"S_peers": [(p["allowed_ips"], p["tx"], p["rx"]) for p in w["S"]],
                          "R_peers": [(p["allowed_ips"], p["tx"], p["rx"]) for p in w["R"]]}
    if os.path.exists(os.path.join(d, "f_out.jsonl")):
        # f -> g, one attempt per second from a pod on the stopped machine; lost = the `machine.lost` event of S after the stop
        f = jl(os.path.join(d, "f_out.jsonl"))
        stop = raw["lost_watch"]["stop_t"]
        evs = json.load(open(os.path.join(d, "events_machine.json")))
        sid = next(m["id"] for m in raw["machines"]["items"] if m["address"].startswith(live_ip(raw["config"]["S"])))
        lost = next((e["timestamp"] / 1000 for e in evs if e["type"] == "machine.lost" and e["machine_id"] == sid and e["timestamp"] / 1000 >= stop), None)
        fails = [x for x in f if x["result"] != "reached"]
        r["machine_lost_event_after_stop_s"] = round(lost - stop, 1) if lost else None
        r["f_to_g"] = {"attempts": len(f), "answered": len(f) - len(fails), "failed": len(fails), "failed_results": dict(collections.Counter(x["result"] for x in fails)),
                       "attempts_before_lost": sum(1 for x in f if lost and x["t"] < lost), "failed_before_lost": sum(1 for x in fails if lost and x["t"] < lost),
                       "first_failed_attempt_after_stop_s": round(min(x["t"] for x in fails) - stop, 1) if fails else None,
                       "first_failed_attempt_after_lost_event_s": round(min(x["t"] for x in fails) - lost, 1) if fails and lost else None,
                       "answered_after_lost": sum(1 for x in f if lost and x["t"] >= lost and x["result"] == "reached")}
        r["S_state_polls_after_stop_s"] = [(p["after_stop_s"], p["state"][0]) for p in raw["lost_watch"]["polls"] if p.get("state")]
    if "flows_after" in raw:
        fa, fb = raw["flows_after"], raw["flows_before"]
        t0, t_ip = fa["c_holds_X_at"], fb["t_ip"]
        al, bl = fb["ports"]["a_lport"], fb["ports"]["b_lport"]
        def n(pcap, src, dst, sport=None, dport=None, since=t0):
            return [round(p[0] - t0, 2) for p in packets(os.path.join(d, pcap)) if p[0] >= since and p[1] == src and p[2] == dst
                    and (sport is None or p[5] == sport) and (dport is None or p[4] == dport)]
        fl = {"c_holds_X_to_c_capture_start_s": round(fa["c_container_capture_started"] - t0, 2), "a_lport": al, "b_lport": bl}
        # times (seconds after c holds X) of the flow's packets
        fl["a_flow_a_to_X_at_R_overlay"] = n("R_overlay.pcap", a_ip, X, sport=al)
        fl["a_flow_a_to_X_in_c_netns"] = n("c_netns.pcap", a_ip, X, sport=al)
        fl["a_flow_X_to_a_in_c_netns"] = n("c_netns.pcap", X, a_ip, dport=al)
        fl["b_flow_t_to_X_in_t_netns"] = n("t_netns.pcap", t_ip, X, sport=8080, dport=bl)
        fl["b_flow_t_to_X_at_R_overlay"] = n("R_overlay.pcap", t_ip, X, sport=8080, dport=bl)
        fl["b_flow_t_to_X_in_c_netns"] = n("c_netns.pcap", t_ip, X, sport=8080, dport=bl)
        fl["b_flow_X_to_t_in_c_netns"] = n("c_netns.pcap", X, t_ip, sport=bl)
        fl["b_flow_X_to_t_in_t_netns"] = n("t_netns.pcap", X, t_ip, sport=bl)
        fl["a_hold_log"] = fa["a_hold_log"]
        fl["t_hold_ended"] = fa["t_hold_ended"]
        r["flow"] = fl
    r["post_resume_a_to_X"] = raw.get("post_resume_a_to_X")
    r["S_rule_gone_after_resume"] = raw.get("S_rule_gone_after_resume")
    r["uptime"] = {k: v.split("load average:")[-1].strip() for k, v in raw["uptime"].items()}
    return r


if __name__ == "__main__":
    out = os.path.abspath(sys.argv[1])
    names = sys.argv[2:] or [n for n in ("stale", "cut", "leader", "keep", "flow", "flowd", "spare") if os.path.exists(os.path.join(out, n, "raw.json"))]
    for n in names:
        print(json.dumps(case(out, n), indent=1, sort_keys=True))
