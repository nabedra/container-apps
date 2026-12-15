#!/usr/bin/env python3
"""EDGE-018 analysis: judge raw.json written by collect.py against the sentences of the criteria.

Usage: analyze.py OUT_DIR [--swap-markers]
Writes OUT_DIR/checks.json and prints one line per check; exit 1 when a check fails.
``--swap-markers`` is the offline negative control: before judging, the markers recorded for slot 0 and
slot 1 in the "before" stage are exchanged, as if the setup had written them swapped.
"""
import json
import os
import re
import sys

OUT = sys.argv[1]
SWAP = "--swap-markers" in sys.argv[2:]
RAW = json.load(open(os.path.join(OUT, "raw.json")))
CHECKS = []
STG = RAW["stages"]
PER_POD_CPU_MILLI, PER_POD_MEM = 100, 33554432  # reserved_cpu 0.1, reserved_memory 32Mi, per replica


def check(name, ok, detail):
    CHECKS.append({"check": name, "ok": bool(ok), "detail": detail})


def milli(q):
    return round(q["cpu"] * 1000)


def alloc(stage):
    q = stage["resources"]["sdk"]["allocated"]
    cli = stage["resources"]["cli"]["allocated"]
    same = (milli(q), q["memory"], q["disk"]) == (round(cli["cpu"] * 1000), cli["memory"], cli["disk"])
    return {"cpu_milli": milli(q), "memory": q["memory"], "disk": q["disk"], "cli_equals_sdk": same}


def slot_of(pod):
    return pod["slot"]


def markers(stage):
    """slot -> marker text read in the slot's container."""
    out = {}
    for alloc_label, s in stage.get("slots", {}).items():
        out[int(alloc_label.split("/")[-1])] = s["marker"]["text"].strip()
    return out


def boots(stage):
    out = {}
    for alloc_label, s in stage.get("slots", {}).items():
        out[int(alloc_label.split("/")[-1])] = [l for l in s["boots"]["text"].splitlines() if l.strip()]
    return out


def dns_addrs(stage, name, kind="A"):
    for d in stage["dns"]:
        if d["name"] == name and d["type"] == kind:
            return d["addresses"]
    return None


def pod_addr(stage):
    return {slot_of(p): p["addresses"] for p in stage["pods"]}


def vol_by_slot(stage):
    return {v["slot"]: v for v in stage["volumes"]}


def mid_to_m(mid):
    return "m" + str(int(mid))


B, Z, K = STG["before"], STG["zero"], STG["back"]
mk_before = markers(B)
if SWAP:
    mk_before = {0: mk_before[1], 1: mk_before[0]}

# ── precondition ────────────────────────────────────────────────────────────────────────────────
pods_b = B["pods"]
check("pre: two pods, slots 0 and 1, both ready",
      sorted(slot_of(p) for p in pods_b) == [0, 1] and all(p["state"] == "ready" and p["ready"] for p in pods_b)
      and (B["status"]["desired_pods"], B["status"]["ready_pods"], B["status"]["running_pods"], B["status"]["pending_pods"]) == (2, 2, 2, 0),
      {"pods": [(p["id"], p["machine_id"], p["state"], p["ready"]) for p in pods_b],
       "status": {k: B["status"][k] for k in ("desired_pods", "ready_pods", "running_pods", "pending_pods", "state")}})
check("pre: two db containers running, one per slot",
      sorted(r["alloc"] for r in B["containers_db"]["rows"]) == ["db/main/0", "db/main/1"]
      and all(r["state"] == "running" for r in B["containers_db"]["rows"]),
      [(r["machine"], r["alloc"], r["state"]) for r in B["containers_db"]["rows"]])
ok_marker = all(re.fullmatch(rf"marker-slot-{k}-[0-9a-f]{{16}}", mk_before.get(k, "")) for k in (0, 1))
# with --swap-markers the swapped values no longer carry their own slot number: the check below must catch it
check("pre: a marker per slot written on the volume, naming its slot and different from the other",
      ok_marker and mk_before[0] != mk_before[1]
      and all(any(m["destination"] == "/data" and m["type"] == "bind" for m in s["container"]["mounts"]) for s in B["slots"].values())
      and all(s["env_slot"] == a.split("/")[-1] for a, s in B["slots"].items()),
      {"markers": mk_before, "mounts": {a: [m["source"] for m in s["container"]["mounts"]] for a, s in B["slots"].items()},
       "boots_lines": {k: len(v) for k, v in boots(B).items()}})
check("pre: the route answers 200 on every ingress machine",
      all(r["status"] == 200 for r in B["route"]), [(r["ingress"], r["status"]) for r in B["route"]])
check("pre: the calling app declares connects_to db and its traffic reaches each slot and reads that slot's marker",
      B["caller"]["spec"]["connects_to"] == ["db"] and any(s["id"] == "cl" and s["protocol"] == "tcp" for s in B["caller"]["sources_of_db"])
      and B["traffic"][0]["text"] == mk_before[0] and B["traffic"][1]["text"] == mk_before[1] and B["traffic"][2]["text"] in mk_before.values()
      and all(t["rc"] == 0 for t in B["traffic"]),
      {"traffic": [(t["url"], t["rc"], t["text"]) for t in B["traffic"]], "sources_of_db": B["caller"]["sources_of_db"]})
pa = pod_addr(B)
check("pre: DNS from the calling pod returns the pods' addresses",
      sorted(dns_addrs(B, "db.internal")) == sorted(a for v in pa.values() for a in v)
      and dns_addrs(B, "0.db.internal") == pa[0] and dns_addrs(B, "1.db.internal") == pa[1],
      {"db.internal": dns_addrs(B, "db.internal"), "pods": pa})
vb = vol_by_slot(B)
check("pre: one volume per slot, each pod on the machine of its volume",
      sorted(vb) == [0, 1] and all(p["machine_id"] == vb[slot_of(p)]["machine_id"] for p in pods_b)
      and all(vb[k]["state"] == "available" for k in vb),
      {k: (v["id"], v["machine_id"], v["state"]) for k, v in vb.items()})
check("pre: the calling app is ready", B["caller"]["status"]["state"] == "ready" and B["caller"]["status"]["ready_pods"] == 1,
      B["caller"]["status"]["state"])

# ── scale-down ──────────────────────────────────────────────────────────────────────────────────
poll = next(p for p in RAW["poll"] if p["label"] == "scale_down")
gone = poll["gone_at_s"]
check("zero: no container of the app on any machine within 60 s of the request (30 s stop grace plus 30 s)",
      gone is not None and gone <= 60.0 and not Z["containers_all"]["errors"]
      and not [r for r in Z["containers_all"]["rows"] if r["app"] == "db"],
      {"gone_after_s": gone, "deploy_returned_after_s": RAW["scale_down"]["deploy_returned_after_s"],
       "containers_at_zero_snapshot": [(r["machine"], r["alloc"], r["state"]) for r in Z["containers_all"]["rows"]]})
check("zero: the app has no pods and desired 0",
      Z["pods"] == [] and (Z["status"]["desired_pods"], Z["status"]["ready_pods"], Z["status"]["running_pods"], Z["status"]["pending_pods"]) == (0, 0, 0, 0),
      {k: Z["status"][k] for k in ("desired_pods", "ready_pods", "running_pods", "pending_pods", "state", "message")})
ab, az, ak = alloc(B), alloc(Z), alloc(K)
check("zero: cluster resources released the reservation (cpu and memory fall by exactly 2 x the pod reservation)",
      ab["cpu_milli"] - az["cpu_milli"] == 2 * PER_POD_CPU_MILLI and ab["memory"] - az["memory"] == 2 * PER_POD_MEM
      and ab["cli_equals_sdk"] and az["cli_equals_sdk"],
      {"before": ab, "zero": az, "expected_fall": {"cpu_milli": 2 * PER_POD_CPU_MILLI, "memory": 2 * PER_POD_MEM}})
check("zero: the reservation was already released when the containers were gone (poll sample at that moment)",
      gone is not None and any(s["allocated"]["memory"] == az["memory"] and round(s["allocated"]["cpu"] * 1000) == az["cpu_milli"]
                               for s in poll["series"] if s["since_request_s"] >= gone),
      [(s["since_request_s"], s["allocated"]) for s in poll["series"][-5:]])
all_dns = [d for d in Z["dns"]]
check("zero: DNS from the calling pod returns no address for db, 0.db and 1.db, A and AAAA",
      len(all_dns) == 6 and all(d["addresses"] == [] and d["rc"] != 0 for d in all_dns),
      [(d["name"], d["type"], d["rc"], d["stdout"].splitlines()[-1] if d["stdout"] else "") for d in all_dns])
old_addrs = {a for v in pa.values() for a in v}
check("zero: in every sample from the request on, DNS never returned the address of a pod (stopped or stopping)",
      all(s["dns_a"] == [] for s in poll["series"]) and not (old_addrs & {a for s in poll["series"] for a in s["dns_a"]}),
      {"samples": len(poll["series"]), "nonempty_samples": [(s["since_request_s"], s["dns_a"]) for s in poll["series"] if s["dns_a"]]})
check("zero: the route answers 503 on every ingress machine",
      all(r["status"] == 503 for r in Z["route"]),
      [(r["ingress"], r["status"], r["retry_after"], r["body"], r["raw"].splitlines()[0] if r["raw"] else "") for r in Z["route"]])
check("zero: the route answered 503 in every poll sample from the moment the containers were gone",
      gone is not None and all(s["route"] == 503 for s in poll["series"] if s["since_request_s"] >= gone),
      [(s["since_request_s"], s["route"]) for s in poll["series"] if s["since_request_s"] >= (gone or 0)])
check("zero: the connection stays committed: the calling app still declares connects_to db, db still lists it as a source, "
      "and the calling app was not redeployed or restarted",
      Z["caller"]["spec"]["connects_to"] == ["db"] and any(s["id"] == "cl" for s in Z["caller"]["sources_of_db"])
      and Z["caller"]["version"] == B["caller"]["version"] and Z["caller"]["status"]["generation"] == B["caller"]["status"]["generation"]
      and Z["caller"]["container"]["id"] == B["caller"]["container"]["id"]
      and Z["caller"]["container"]["started_at"] == B["caller"]["container"]["started_at"]
      and [p["id"] for p in Z["caller"]["pods"]] == [p["id"] for p in B["caller"]["pods"]],
      {"connects_to": Z["caller"]["spec"]["connects_to"], "sources_of_db": Z["caller"]["sources_of_db"],
       "caller_version": (B["caller"]["version"], Z["caller"]["version"]),
       "caller_container": (B["caller"]["container"]["id"][:12], Z["caller"]["container"]["id"][:12]),
       "started_at": (B["caller"]["container"]["started_at"], Z["caller"]["container"]["started_at"])})
vz = vol_by_slot(Z)
check("zero: the volumes of both slots are kept (same ids, same machines)",
      sorted(vz) == [0, 1] and all(vz[k]["id"] == vb[k]["id"] and vz[k]["machine_id"] == vb[k]["machine_id"] for k in (0, 1)),
      {k: (v["id"], v["machine_id"], v["state"]) for k, v in vz.items()})

# ── back to two ─────────────────────────────────────────────────────────────────────────────────
pods_k = K["pods"]
check("back: redeploy with scale=2 became ready and slots 0 and 1 are running and ready",
      RAW["scale_up"]["wait_ready"] == "ready" and sorted(slot_of(p) for p in pods_k) == [0, 1]
      and all(p["state"] == "ready" and p["ready"] for p in pods_k)
      and (K["status"]["desired_pods"], K["status"]["ready_pods"], K["status"]["running_pods"], K["status"]["pending_pods"]) == (2, 2, 2, 0),
      {"wait_ready": RAW["scale_up"]["wait_ready"], "deploy_to_ready_s": RAW["scale_up"]["deploy_to_ready_s"],
       "pods": [(p["id"], p["machine_id"], p["state"], p["ready"]) for p in pods_k]})
vk = vol_by_slot(K)
check("back: each slot runs on the home machine of its volume (same volume ids and machine ids as before the scale-down)",
      sorted(vk) == [0, 1] and all(vk[k]["id"] == vb[k]["id"] and vk[k]["machine_id"] == vb[k]["machine_id"] for k in (0, 1))
      and all(p["machine_id"] == vb[slot_of(p)]["machine_id"] for p in pods_k)
      and {p["slot"]: p["machine_id"] for p in pods_k} == {p["slot"]: p["machine_id"] for p in pods_b}
      and all(s["machine"] == mid_to_m(vb[int(a.split("/")[-1])]["machine_id"]) for a, s in K["slots"].items()),
      {"volume_machine_before": {k: (vb[k]["id"], mid_to_m(vb[k]["machine_id"])) for k in vb},
       "volume_machine_after": {k: (vk[k]["id"], mid_to_m(vk[k]["machine_id"]), vk[k]["state"]) for k in vk},
       "pod_machine_before": {p["slot"]: mid_to_m(p["machine_id"]) for p in pods_b},
       "pod_machine_after": {p["slot"]: mid_to_m(p["machine_id"]) for p in pods_k},
       "container_machine_after": {a: s["machine"] for a, s in K["slots"].items()}})
mk_after = markers(K)
check("back: slot 0 and slot 1 each read their own marker, exactly the one written before",
      mk_after == mk_before and all(s["marker"]["rc"] == 0 for s in K["slots"].values()),
      {"before": mk_before, "after": mk_after})
bk = boots(K)
bb = boots(B)
check("back: the volume held its data (boots log kept its first line and gained one line: 2 starts per slot)",
      all(len(bk[k]) == 2 and bk[k][0] == bb[k][0] for k in (0, 1)),
      {"before": bb, "after": bk})
check("back: the calling app reads each slot's marker over its connection, with no redeploy of the calling app",
      K["traffic"][0]["text"] == mk_before[0] and K["traffic"][1]["text"] == mk_before[1] and K["traffic"][2]["text"] in mk_before.values()
      and all(t["rc"] == 0 for t in K["traffic"])
      and K["caller"]["version"] == B["caller"]["version"] and K["caller"]["container"]["id"] == B["caller"]["container"]["id"]
      and K["caller"]["container"]["started_at"] == B["caller"]["container"]["started_at"]
      and K["caller"]["spec"]["connects_to"] == ["db"],
      {"traffic": [(t["url"], t["rc"], t["text"]) for t in K["traffic"]],
       "caller_version": (B["caller"]["version"], K["caller"]["version"]),
       "caller_container": (B["caller"]["container"]["id"][:12], K["caller"]["container"]["id"][:12])})
pk = pod_addr(K)
check("back: DNS returns the new pods' addresses and the route answers 200 on every ingress machine",
      sorted(dns_addrs(K, "db.internal")) == sorted(a for v in pk.values() for a in v)
      and dns_addrs(K, "0.db.internal") == pk[0] and dns_addrs(K, "1.db.internal") == pk[1]
      and all(r["status"] == 200 for r in K["route"]),
      {"dns": dns_addrs(K, "db.internal"), "pods": pk, "route": [(r["ingress"], r["status"]) for r in K["route"]]})
check("back: the reservation is held again, equal to before (exact cpu, memory and disk)",
      ak == ab and ak["cli_equals_sdk"], {"before": ab, "zero": az, "back": ak})
check("back: two db containers running, db/main/0 and db/main/1, none other",
      sorted(r["alloc"] for r in K["containers_db"]["rows"]) == ["db/main/0", "db/main/1"]
      and all(r["state"] == "running" for r in K["containers_db"]["rows"]),
      [(r["machine"], r["alloc"], r["state"]) for r in K["containers_db"]["rows"]])

# ── a fresh app with scale=0 ────────────────────────────────────────────────────────────────────
F = RAW["fresh"]
fa = F["resources"]["sdk"]["allocated"]
check("fresh: an app first deployed with scale=0 applies: desired 0, 0 pods, 0 containers, scale 0 in its declaration",
      F["status"]["desired_pods"] == 0 and F["status"]["running_pods"] == 0 and F["pods"] == [] and F["app"]["scale"] == 0
      and F["containers"]["rows"] == [] and not F["containers"]["errors"],
      {"status": {k: F["status"][k] for k in ("desired_pods", "ready_pods", "running_pods", "pending_pods", "state", "message")},
       "scale": F["app"]["scale"], "wait_ready": F["wait_ready"]})
check("fresh: the deployment reaches ready", F["wait_ready"] == "ready", F["wait_ready"])
check("fresh: it holds no reservation (allocated equal to the 2-pod state before it, exact)",
      (milli(fa), fa["memory"], fa["disk"]) == (ak["cpu_milli"], ak["memory"], ak["disk"]),
      {"back": ak, "after_fresh": {"cpu_milli": milli(fa), "memory": fa["memory"], "disk": fa["disk"]}})
check("fresh: DNS returns no address and its route answers 503 on every ingress machine",
      all(d["addresses"] == [] for d in F["dns"]) and all(r["status"] == 503 for r in F["route"]),
      {"dns": [(d["name"], d["type"], d["rc"]) for d in F["dns"]], "route": [(r["ingress"], r["status"]) for r in F["route"]]})

failed = [c for c in CHECKS if not c["ok"]]
summary = {"control": RAW.get("control"), "swap_markers": SWAP, "checks": CHECKS, "failed": [c["check"] for c in failed],
           "meta": RAW.get("meta")}
with open(os.path.join(OUT, "checks.json"), "w") as f:
    json.dump(summary, f, indent=1, default=str)
for c in CHECKS:
    print(("PASS " if c["ok"] else "FAIL ") + c["check"])
    if not c["ok"] or "-v" in sys.argv:
        print("     " + json.dumps(c["detail"], default=str)[:600])
print(f"{len(CHECKS) - len(failed)} of {len(CHECKS)} checks pass; failed: {len(failed)}")
sys.exit(1 if failed else 0)
