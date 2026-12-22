# Which state_meta rows differ between the readings around step 2: the results file holds one
# SHA-256 per row, so the key names of the source and small values are tried until the hash matches.
import hashlib, json, re, subprocess, sys
res = json.load(open(sys.argv[1]))
src = subprocess.run(["git", "grep", "-hE", r'"[a-z_0-9]+"', "5b6b96b6", "--", "daemon/src/state"], capture_output=True, text=True).stdout
names = sorted(set(re.findall(r'"([a-z][a-z_0-9]{2,60})"', src)))
def h(k, v): return hashlib.sha256(json.dumps({"key": k, "value": v}, sort_keys=True).encode()).hexdigest()
b = set(res["snapshots"]["s2-before"]["machines"]["m1"]["state"]["state_meta"])
a = set(res["snapshots"]["s2-after"]["machines"]["m1"]["state"]["state_meta"])
print("rows", len(b), len(a), "only before", len(b - a), "only after", len(a - b))
for label, wanted in (("before", b - a), ("after", a - b)):
    for name in names:
        for v in range(0, 5000):
            if h(name, v) in wanted:
                print(label, name, "=", v)
