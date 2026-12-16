import json, re, sys
d = sys.argv[1]
for ln in open(d + "/run.log"):
    m = re.match(r"(\S+) (CHECK|ERROR|REPAIR|CUT|CUT_END|DAEMON|TOTALS|END) (.*)", ln)
    if not m:
        continue
    t, tag, rest = m.groups()
    try:
        j = json.loads(rest)
    except Exception:
        print(t, tag, rest[:300])
        continue
    if tag == "CHECK":
        name = j.pop("check")
        ok = j.pop("ok")
        keys = {k: j[k] for k in j if k in ("recovered_after_s", "total_from_fault_s", "failed_probes", "first_failure_s", "back_after_s", "failed", "probes", "waited_s")}
        print(t, "OK " if ok else "BAD", name[:110], keys)
    else:
        print(t, tag, json.dumps(j)[:600])
