#!/usr/bin/env python3
"""FT-022 negative control: python3 control.py OUTDIR

Runs the same analysis (analyse.py, unchanged) on a doctored copy of OUTDIR/samples.jsonl.gz:
  1. in one sample inside the cut, after the new copies were listed ready, the pods of m1 list one pod twice;
  2. in a later sample inside the cut, the container id of one new copy changes in the ``docker ps`` of its machine.
This tests the check, not a product variant: no daemon is changed and no cluster is used. Prints the CHECK lines of the
doctored run and exits 0 only when the checks ``pods: each pod listed once`` and ``new copies: container id unchanged``
fail, and every other check gives the verdict it gave on the real samples.
"""
import copy
import gzip
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import analyse  # noqa: E402


def main(d):
    d = os.path.abspath(d)
    with open(os.path.join(d, "timeline.json")) as f:
        tl = json.load(f)
    real = analyse.load_samples(os.path.join(d, "samples.jsonl.gz"))
    base = analyse.analyse(real, tl, analyse.load_events(d))
    doctored = copy.deepcopy(real)
    window = [i for i, s in enumerate(doctored) if tl["t_cut_done"] <= s["t"] <= tl["t_lift"]]
    start = window[len(window) * 3 // 4]
    done_dup = done_id = None
    for i in window:
        if i < start:
            continue
        s = doctored[i]
        p = (s["m"]["m1"].get("pods") or {})
        if done_dup is None and p.get("rc") == 0 and p.get("items"):
            p["items"].append(dict(p["items"][0]))
            done_dup = {"sample": i, "t_rel_cut_s": round(s["t"] - tl["t_cut"], 1), "pod": p["items"][0]["id"]}
            continue
        if done_dup is not None and done_id is None:
            for m in ("m1", "m2"):
                ps = (s["m"].get(m) or {}).get("ps") or {}
                for row in ps.get("rows", []):
                    if row[1] in base["new_copy_ids"] and base["new_copy_ids"][row[1]]["machine"] == m:
                        row[0] = row[0][:-1] + ("0" if row[0][-1] != "0" else "1")
                        done_id = {"sample": i, "t_rel_cut_s": round(s["t"] - tl["t_cut"], 1), "name": row[1], "machine": m}
                        break
                if done_id:
                    break
        if done_dup and done_id:
            break
    assert done_dup and done_id, (done_dup, done_id)
    path = os.path.join(d, "samples-doctored.jsonl.gz")
    with gzip.open(path, "wt") as f:
        for s in doctored:
            f.write(json.dumps(s, separators=(",", ":")) + "\n")
    print("DOCTORED " + json.dumps({"pod_listed_twice": done_dup, "new_copy_id_changed": done_id}, sort_keys=True))
    rc = analyse.main(d, path, out="analysis-control.json")
    with open(os.path.join(d, "analysis-control.json")) as f:
        ctl = json.load(f)
    verdict = {c["check"]: c["ok"] for c in ctl["checks"]}
    real_v = {c["check"]: c["ok"] for c in base["checks"]}
    failed = [k for k in verdict if not verdict[k]]
    expect_fail = [k for k in verdict if k.startswith("pods: each pod listed once") or k.startswith("new copies: container id unchanged")]
    others_same = all(verdict[k] == real_v[k] for k in verdict if k not in expect_fail)
    print("CONTROL " + json.dumps({"failed_on_doctored": failed, "expected_to_fail": expect_fail, "real_samples_judged_ok": base["judged_ok"],
                                  "others_unchanged": others_same}, sort_keys=True))
    return 0 if (rc == 1 and sorted(failed) == sorted(expect_fail) and others_same and base["judged_ok"]) else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
