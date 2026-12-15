#!/usr/bin/env python3
"""COR-089, judging step: reads OUT_DIR/raw.json written by collect.py, writes checks.json, prints one
line per check and exits 1 if any check fails. The scale-2 cases (default user root) are judged; the
scale-1 non-root cases are reported (what happened) and judged only for the mount path, the hidden file
and the unchanged diff.

Usage: analyze.py OUT_DIR
"""
import hashlib
import json
import os
import sys

OUT = sys.argv[1]
RAW = json.load(open(os.path.join(OUT, "raw.json")))
SIZE = 1048576
CHECKS = []


def sha(b):
    return hashlib.sha256(b).hexdigest()


def expected_f(slot):
    return (b"seed-%d\n" % slot * (SIZE // 7 + 2))[:SIZE]


def check(name, ok, detail=""):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"{'PASS' if ok else 'FAIL'} {name} {detail}")


def outside(lines):
    """docker diff lines whose path is not /data or below it."""
    rest = []
    for line in lines:
        path = line[2:]
        if path != "/data" and not path.startswith("/data/"):
            rest.append(line)
    return rest


def inside(lines):
    return [line for line in lines if line[2:] == "/data" or line[2:].startswith("/data/")]


def host_views(rec, snap):
    return [k[len("host_"):-len("_paths")] for k in snap if k.startswith("host_") and k.endswith("_paths")]


def judged(case):
    kind, user = case["type"], case["user"]
    root = user == "root"
    tag = f"{kind}/{user}"
    if case.get("error") or case.get("deploy_error"):
        check(f"{tag}: deployed and collected", False, case.get("error") or case.get("deploy_error"))
    scale = case["scale"]
    pods = case.get("pods", {})
    check(f"{tag}: {scale} pod(s) found", len(pods) == scale, f"{len(pods)} containers")
    slots_machines = {s: p["machine"] for s, p in pods.items()}
    for slot, rec in sorted(pods.items()):
        slot_i = int(slot)
        t = f"{tag} slot {slot} on {rec['machine']}"
        t1, t2 = rec["t1"], rec["t2"]
        mounts = rec["inspect"]["mounts"]
        check(f"{t}: exactly one mount, at /data, read-write",
              len(mounts) == 1 and mounts[0]["destination"] == "/data" and mounts[0]["rw"],
              json.dumps(mounts))
        check(f"{t}: the image holds /data/image-file", rec["image_file"] == "image content at /data/image-file", rec["image_file"])
        views = host_views(rec, t1)
        check(f"{t}: a host side was read", bool(views) and (kind != "shared" or set(views) == {"machine", "export"}), str(views))
        # hidden
        hidden = (t1["pod_test_image_file_rc"] != 0 and "image-file" not in t1["pod_ls_data"]["names"]
                  and not t1["pod_image_file"]["/data/image-file"]["present"]
                  and all(not t1[f"host_{v}_paths"][f"{rec['host_source'] if v == 'machine' else rec['export_dir']}/image-file"]["present"] for v in views))
        check(f"{t}: /data/image-file is hidden (pod and host side)", hidden,
              f"test -e rc {t1['pod_test_image_file_rc']}, pod ls {t1['pod_ls_data']['names']}")
        # elsewhere untouched
        el = t1["pod_image_file"]["/elsewhere"]
        check(f"{t}: /elsewhere of the image unchanged", el["present"] and el["sha"] == sha(b"image content at /elsewhere\n"), json.dumps(el))
        # listings equal
        for v in views:
            hv = t1[f"host_{v}_ls"]["names"]
            check(f"{t}: pod's /data lists exactly what the host side ({v}) holds", hv == t1["pod_ls_data"]["names"],
                  f"pod {t1['pod_ls_data']['names']}, {v} {hv}")
        # diff
        d1, d2 = t1["diff"]["lines"], t2["diff"]["lines"]
        check(f"{t}: docker diff has nothing at or below /data (before and after the operations)", not inside(d1) and not inside(d2),
              f"before {inside(d1)}, after {inside(d2)}")
        check(f"{t}: docker diff outside /data unchanged by the writes and operations", outside(d1) == outside(d2),
              f"before {outside(d1)}, after {outside(d2)}")
        if not root:
            continue
        f_name = rec["f_name"]
        exp = sha(expected_f(slot_i))
        check(f"{t}: the pod wrote without error", "write-done" in rec["log"] and "write-failed" not in rec["log"], rec["log"].strip())
        check(f"{t}: /data/sub/{f_name} read back in the pod byte for byte", rec["pod_cat_f"]["sha"] == exp and rec["pod_cat_f"]["size"] == SIZE,
              f"{rec['pod_cat_f']['size']} bytes, sha {rec['pod_cat_f']['sha'][:12]}")
        for v in views:
            base = rec["host_source"] if v == "machine" else rec["export_dir"]
            hf = t1[f"host_{v}_paths"][f"{base}/sub/{f_name}"]
            check(f"{t}: sub/{f_name} appears on the host side ({v}) byte for byte", hf["present"] and hf["sha"] == exp and hf["size"] == SIZE,
                  f"{hf.get('size')} bytes, sha {str(hf.get('sha'))[:12]}")
            hr = rec["host_rand"][v][f"{base}/sub/rand-{slot_i}"]
            pr = rec["pod_rand"][f"/data/sub/rand-{slot_i}"]
            check(f"{t}: random file equal in pod and on the host side ({v})", hr["present"] and pr["present"] and hr["sha"] == pr["sha"] and hr["size"] == pr["size"] == SIZE,
                  f"{hr.get('size')} bytes, sha {str(hr.get('sha'))[:12]}")
        # operations
        ops = rec["ops"]
        s = slot_i

        def at(op, rel, view=None):
            if view is None:
                return ops[op]["pod"][f"/data/{rel}"]
            base = rec["host_source"] if view == "machine" else rec["export_dir"]
            return ops[op]["host"][view][f"{base}/{rel}"]

        d = f"ops-{s}"
        want = {
            "create": [(f"{d}/created", sha(b"created\n")), (f"{d}/c2", sha(b"to-rename\n")), (f"{d}/m", sha(b"AAAA"))],
            "modify": [(f"{d}/m", sha(b"BBAA")), (f"{d}/c2", sha(b"rewritten\n"))],
            "append": [(f"sub/{f_name}", sha(expected_f(s) + b"appended\n"))],
            "rename": [(f"{d}/renamed", sha(b"rewritten\n"))],
        }
        for op in ("create", "modify", "append", "delete", "rename", "chmod"):
            ok = ops[op]["rc"] == 0
            detail = f"rc {ops[op]['rc']} {ops[op]['err']}"
            for view in [None, *views]:
                where = view or "pod"
                for rel, h in want.get(op, []):
                    e = at(op, rel, view)
                    good = e["present"] and e["sha"] == h
                    ok = ok and good
                    if not good:
                        detail += f"; {where} {rel}: {e}"
                if op == "delete":
                    e = at(op, f"{d}/created", view)
                    ok = ok and not e["present"]
                    detail += f"; {where} created present={e['present']}"
                if op == "rename":
                    e = at(op, f"{d}/c2", view)
                    ok = ok and not e["present"]
                    detail += f"; {where} old name present={e['present']}"
                if op == "chmod":
                    e1, e2 = at(op, f"{d}/renamed", view), at(op, d, view)
                    good = e1["present"] and e1["mode"] == "640" and e2["present"] and e2["mode"] == "750"
                    ok = ok and good
                    detail += f"; {where} modes {e1.get('mode')}/{e2.get('mode')}"
            if op == "append":
                for view in views:
                    e = at(op, f"sub/{f_name}", view)
                    ok = ok and e.get("size") == SIZE + 9
                    detail += f"; {view} size {e.get('size')}"
            check(f"{t}: {op} succeeds and reaches the host side {views}", ok, detail)
        # cross-pod view
        for other, probes in rec["cross"].items():
            o = pods[other]
            of = o["f_name"]
            fexp = sha(expected_f(int(other)) + b"appended\n")
            seen_f = probes[f"/data/sub/{of}"]
            seen_r = probes[f"/data/ops-{other}/renamed"]
            if kind == "shared":
                check(f"{t}: sees slot {other}'s sub/{of} and ops-{other}/renamed in the same volume",
                      seen_f["present"] and seen_f["sha"] == fexp and seen_r["present"] and seen_r["mode"] == "640",
                      f"f {seen_f.get('sha', '')[:12]} renamed {seen_r}")
            else:
                own = sha(expected_f(slot_i) + b"appended\n")
                check(f"{t}: does not see slot {other}'s files (one volume per pod)",
                      not seen_r["present"] and not probes[f"/data/ops-{other}"]["present"] and seen_f["present"] and seen_f["sha"] == own,
                      f"ops-{other} present {probes[f'/data/ops-{other}']['present']}, sub/{of} is this pod's own file {seen_f.get('sha') == own}")
    if kind in ("local", "ephemeral", "persistent") and scale == 2:
        sources = [p["host_source"] for p in pods.values()]
        check(f"{tag}: the two pods have two different volume directories", len(set((p["machine"], p["host_source"]) for p in pods.values())) == 2, str(sources))
    check(f"{tag}: app removed, containers and volumes gone", case.get("removed", {}).get("containers_gone") and case.get("removed", {}).get("volumes_gone"),
          json.dumps(case.get("removed")))


def report_nonroot(case):
    """What happened for the default user 1000 (not judged)."""
    for slot, rec in sorted(case.get("pods", {}).items()):
        t2 = rec["t2"]
        info = {"id": rec["t1"]["pod_id"], "log": rec["log"].strip(), "user": rec["inspect"]["user"],
                "data_dir_in_pod": rec["t1"]["pod_image_file"].get("/data"),
                "host_dir": rec["t1"].get("host_machine_paths", {}).get(rec["host_source"]) if rec.get("host_source") else None,
                "ops_rc": {k: v["rc"] for k, v in rec["ops"].items()},
                "ops_err": {k: v["err"] for k, v in rec["ops"].items() if v["err"]},
                "host_listing_after": t2.get("host_machine_ls", {}).get("names")}
        print(f"NONROOT {case['type']} slot {slot}: {json.dumps(info)}")
        case.setdefault("nonroot_report", {})[slot] = info


for case in RAW["cases"]:
    judged(case)
    if case["user"] != "root":
        report_nonroot(case)

failed = [c for c in CHECKS if not c["ok"]]
print(f"{len(CHECKS) - len(failed)} of {len(CHECKS)} checks pass; label {RAW['label']}")
json.dump({"checks": CHECKS, "nonroot": {f"{c['type']}": c.get("nonroot_report") for c in RAW["cases"] if c["user"] != "root"}},
          open(os.path.join(OUT, "checks.json"), "w"), indent=1)
sys.exit(1 if failed else 0)
