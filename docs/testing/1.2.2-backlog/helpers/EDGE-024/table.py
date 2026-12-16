#!/usr/bin/env python3
"""Print the table of EDGE-024's raw.json: per case and step, the answer and the before/after values.
Usage: table.py RAW_JSON [RAW_JSON ...]"""
import json
import sys

MI = 1 << 20


def sz(n):
    if n is None:
        return "None"
    return f"{n // MI}Mi" if n % MI == 0 and n < (1 << 40) and n // MI < 100000 else str(n)


def line(s):
    vols = " ".join(f"s{k}:{sz(v['size_bytes'])}/{v['state']}/m{int(v['machine_id'])}" for k, v in sorted(s["volumes"].items()))
    cont = " ".join(f"{c['id'][:8]}@{c['started_at'][11:23]}r{c['restarts']}" for c in s["containers"] if c["status"] == "running") or "-"
    data = " ".join(f"s{k}:{d['host'].get('sha', '?')[:8]}" + (f"/pod:{d['pod'].get('sha', '?')[:8]}" if "pod" in d else "") for k, d in sorted(s["data"].items()))
    return (f"    {s['label']:<16} vol[{vols}] app v{s['app']['version']} TAG={s['app']['env'].get('TAG')} size={s['app']['volumes']['/data']['size']} "
            f"rev={s['cluster']['revision']} events={len(s['events'])}(last {s['events'][-1][0]}) cont[{cont}] data[{data}]")


for path in sys.argv[1:]:
    raw = json.load(open(path))
    print(f"== {path} label={raw['label']} loadavg {raw['meta'].get('loadavg_start')} -> {raw['meta'].get('loadavg_end')}")
    for name, case in raw["cases"].items():
        print(f"-- case {name} app {case['app']} scale {case['scale']} homes "
              f"{ {k: (v['machine'], v['volume_id']) for k, v in case['hostdir'].items()} } expected {({k: v['sha'][:8] for k, v in case['expected'].items()})}")
        if case.get("free_read"):
            print(f"   free read: df avail {({k: v.get('avail') for k, v in case['free_read']['df'].items()})} declared {sz(case['free_size'])} ({case['free_size']}); "
                  f"daemon allocatable/allocated disk {({m: (d['allocatable'], d['allocated']) for m, d in case['free_read']['machine_disk'].items()})}")
        for st in case["steps"]:
            d = case["deploys"][st["deploy_index"]]
            ans = "accepted" if d["ok"] else f"REFUSED {d['error'].get('code')} at {d['error'].get('path')}: {d['error'].get('message')}"
            print(f"  step {st['name']} size={sz(st['size'])} tag={st['tag']} via={st['via']}: {ans}")
            for k in ("before", "after", "settled"):
                if st.get(k) is not None:
                    print(line(case["snaps"][st[k]]))
            if "container_replaced" in st:
                print(f"    container replaced: {st['container_replaced']}")
