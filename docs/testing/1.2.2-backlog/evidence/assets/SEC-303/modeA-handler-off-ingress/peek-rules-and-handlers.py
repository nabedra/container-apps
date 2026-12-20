import json, glob, os, collections, datetime
import sys
O = sys.argv[1]
for m in ("m1", "m4"):
    print("==", m)
    for l in open(f"{O}/machines/{m}/watch.log"):
        j = json.loads(l)
        if j["kind"] == "rules":
            t = datetime.datetime.fromtimestamp(j["t"] / 1e9, datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-3]
            print(t, j["tables"], [r[-110:] for r in j["rules"]])
        if j["kind"] == "handlers":
            t = datetime.datetime.fromtimestamp(j["t"] / 1e9, datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-3]
            print(t, "handlers", j["handlers"])
for p in sorted(glob.glob(f"{O}/machines/*/logs/*hand*.log")):
    c = collections.Counter(); ms = []
    for l in open(p, errors="replace"):
        ts, _, b = l.partition(" ")
        try: j = json.loads(b)
        except Exception: continue
        if "tgt" in j and j["tgt"] == "imds":
            c[(j["m"], j["res"], j["st"], j["kind"])] += 1; ms.append(j["ms"])
    print(p.split("/")[-3], os.path.basename(p), dict(c), max(ms) if ms else None)
print(json.load(open(f"{O}/marks.json"))[0].keys())
for m in json.load(open(f"{O}/marks.json")):
    print(m["name"], datetime.datetime.fromtimestamp(m["t"]/1e9, datetime.timezone.utc).strftime("%H:%M:%S"), m.get("load"))
