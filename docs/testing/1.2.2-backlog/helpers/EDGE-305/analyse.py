#!/usr/bin/env python3
"""EDGE-305: judges the facts of drive.py and the execve trace of up.sh. The expectations below were fixed before the run.

    python3 analyse.py RUN_DIR LOOPS_TSV EXEC_TRACE KNOWN_SHA256_FILE > checks.txt

Definitions fixed in advance:
- An exec is one process image start. The kernel is asked once per directory of PATH, so the trace has up to four lines
  for one start; lines of one pid with the same argv within 50 ms are one exec.
- A trace line is "time ns=<pid namespace> pid=<host pid> <path tried> | <argv[1..6]>"; the command is the basename of the
  path. "mkfs" is an exec whose command is mkfs, mkfs.* or mke2fs. "Other writers" are wipefs, sgdisk, sfdisk, parted,
  blkdiscard, dd, tune2fs, e2label, xfs_admin, resize2fs and mkswap. A command "names" a device when /dev/loopN is a word of
  its argv. The driver's own commands in the machines (findmnt, sh, mknod, ln, rm, mkdir) are not the daemon's and are
  not counted against it (C4).
- Changed after the first run, which is discarded: its tracer printed argv with join() and lines of one burst interleaved
  (the mkfs of dev1 lost its header); the tracer now writes one printf per event. The analysis counted the driver's own
  findmnt and sh as commands naming the unrelated disks; they are now excluded by name.
- dev2's image changes when xfs is mounted (the log is written: calibration on a copy, 3 mount and unmount cycles, each
  514 or 515 differing 4 KiB blocks, first at offset 0, last at 258.04 MiB). "Equal" for dev2 therefore means: same UUID and
  label, known.bin has the known SHA-256 when read through the mount and in the pod, and the image differs from its first
  state in at most 600 blocks, the first below 1 MiB and the last below 260 MiB. For every other image it is byte for byte:
  the SHA-256 of the whole image and of its first 64 MiB.
- Second attempt (product nca-9aa443fe, which answers a disk that cannot be mounted with a pending pod and refuses a disk that
  holds data but no recognized filesystem). Changes to this file, fixed before the run, each from the fixed product's
  documented answer (docs/api/v3.md, "While a disk cannot be mounted ..."): C3d and C6c are new (the pending message of dev3 and of
  the missing device starts with "cannot mount volume "); APART now also requires the pod of dev3b to be pending with a
  message that says the device holds data and is not formatted, and C6b no longer allows a mkfs on dev3b (only dev1 and
  dev5). C3b and C6a already demanded "pending" and are unchanged. Nothing was loosened.
- An app whose disk exists and holds a filesystem must have a ready pod at the end of its settle window, a mount whose
  source is its loop device, and the same file hash; a pod that is not ready says why in its message.
"""
import json
import os
import re
import sys
from collections import defaultdict

RUN, LOOPS, TRACE, KNOWN = sys.argv[1:5]
facts = [json.loads(line) for line in open(os.path.join(RUN, "facts.jsonl"))]
loops = dict(line.split() for line in open(LOOPS))
known = open(KNOWN).read().strip()
LOOP = {k: v for k, v in loops.items()}
APP_DEV = {"ed-blank": "dev1-blank", "ed-xfs": "dev2-xfs", "ed-corrupt": "dev3-corrupt", "ed-nosig": "dev3b-nosig",
           "ed-path": "dev5-path", "ed-nomatch": None}
MKFS = re.compile(r"^(mkfs(\..*)?|mke2fs)$")
OTHER = re.compile(r"^(wipefs|sgdisk|sfdisk|parted|blkdiscard|dd|tune2fs|e2label|xfs_admin|resize2fs|mkswap)$")

# ---------------------------------------------------------------- the trace
execs = []
prev = None
for line in open(TRACE, errors="replace"):
    m = re.match(r"^(\d\d:\d\d:\d\d\.\d+) ns=(\d+) pid=(\d+) (\S+) \| ?(.*)$", line.rstrip("\n"))
    if not m:
        continue
    ts, ns, pid, path, argv = m.groups()
    # bpftrace prints the bytes after the end of a short argv (stale memory): keep printable characters only
    argv = re.sub(r"[^\x20-\x7e]", "", argv).strip()
    secs = sum(float(x) * f for x, f in zip(ts.split(":"), (3600, 60, 1)))
    if prev and prev["pid"] == pid and prev["argv"] == argv and secs - prev["t"] < 0.05:
        prev["t"] = secs
        prev["paths"].append(path)
        continue
    prev = {"t": secs, "ns": ns, "pid": pid, "argv": argv, "paths": [path], "ts": ts}
    execs.append(prev)
for e in execs:
    e["cmd"] = os.path.basename(e["paths"][-1])


def naming(dev):
    return [e for e in execs if re.search(rf"(^| ){re.escape(dev)}( |$)", e["argv"])]


def mkfs_on(dev):
    return [e for e in naming(dev) if MKFS.match(e["cmd"])]


def other_on(dev):
    return [e for e in naming(dev) if OTHER.match(e["cmd"])]


def tod(epoch):
    import time
    lt = time.localtime(epoch)
    return lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec + (epoch % 1)


results = []


def check(cid, sentence, ok, detail):
    results.append((cid, sentence, ok, detail))
    print(f"{cid} {'PASS' if ok else 'FAIL'}: {sentence}\n    {detail}")


by_k = defaultdict(list)
for f in facts:
    by_k[f["k"]].append(f)
obs = defaultdict(list)
for f in by_k["app"]:
    obs[f["app"]].append(f)
imgs = defaultdict(list)
for f in by_k["img"]:
    imgs[f["img"]].append(f)
ref_blkid = {f["img"]: f["blkid"] for f in by_k["img"] if f["round"] == 0}
print(f"run tag {by_k['start'][0]['tag']}; facts {len(facts)}; execs in the trace {len(execs)} (raw lines of the machines' namespaces)")
print(f"load at start {by_k['start'][0]['uptime']}; at end {by_k['end'][0]['uptime'] if by_k['end'] else 'missing'}")
print("loop devices: " + ", ".join(f"{k}={v}" for k, v in sorted(LOOP.items())))
rounds_seen = sorted({f["round"] for f in by_k["app"]})
print(f"app observations per round: {rounds_seen}; restarts: {len(by_k['restart'])}; responder errors: {len(by_k['responder-error'])}")
print()


def ready(f):
    return bool(f["pod"] and f["pod"]["ready"])


def attached(app):
    return [f for f in obs[app] if f["stage"] in ("attached", "attached-after-restart", "moved")]


# C1 dev1: blank, found by its by-id name, formatted exactly once
a = "ed-blank"
dev = LOOP["dev1-blank"]
mk = mkfs_on(dev)
att = attached(a)
uuids = {f["blkid"]["uuid"] for f in att}
shas = {f["mount_file_sha"] for f in att}
check("C1a", f"dev1 ({dev}, blank): mkfs exec'd exactly once over 3 attaches, 3 restarts while attached, 3 while detached, and the move",
      len(mk) == 1, f"mkfs execs naming {dev}: {len(mk)} {[e['argv'] + ' at ' + e['ts'] for e in mk]}")
check("C1b", "dev1: the filesystem UUID is the same at every observation (attach 1, 2, 3, after restarts, after the move)",
      len(att) >= 7 and len(uuids) == 1 and None not in uuids, f"{len(att)} observations, UUIDs {sorted(map(str, uuids))}")
check("C1c", "dev1: the pod is ready at every attach and keeps its data (hash of /data/payload equal everywhere)",
      all(ready(f) for f in att) and len(shas) == 1 and None not in shas,
      f"ready {sum(ready(f) for f in att)} of {len(att)}; payload hashes {sorted(map(str, shas))}")
detached_uuid = {f["blkid"]["uuid"] for f in imgs["dev1-blank"] if f["round"] >= 1 and not f["mounted"]}
check("C1d", "dev1: the UUID read from the detached device equals the UUID read while mounted",
      detached_uuid == uuids, f"detached {sorted(map(str, detached_uuid))}")
moved = [f for f in obs[a] if f["stage"] == "moved"]
check("C1e", "move: dev1 is mounted on the other machine, its UUID and payload hash are the ones of the first attach, no second mkfs",
      bool(moved) and moved[0]["pod"]["machine"] == "0000000000000002" and moved[0]["mounts"] and moved[0]["mounts"][0][0] == "m2"
      and moved[0]["blkid"]["uuid"] in uuids and moved[0]["mount_file_sha"] in shas and len(mk) == 1,
      f"pod {moved[0]['pod'] if moved else None}; mounts {moved[0]['mounts'] if moved else None}")

# C2 dev2: xfs with a known file
a = "ed-xfs"
dev = LOOP["dev2-xfs"]
mk = mkfs_on(dev)
oth = other_on(dev)
att = attached(a)
ref = ref_blkid["dev2-xfs"]
uuids = {f["blkid"]["uuid"] for f in att}
check("C2a", f"dev2 ({dev}, xfs): mkfs is never invoked for it, and no other writer (wipefs, tune2fs, e2label, xfs_admin, dd ...) names it",
      not mk and not oth, f"mkfs execs {len(mk)} {[e['argv'] for e in mk]}; other writers {len(oth)}")
check("C2b", "dev2: UUID and label are the ones of the image before the run, at every observation (attached, restarted, moved, detached)",
      len(att) >= 7 and uuids == {ref["uuid"]} and all(f["blkid"]["label"] == ref["label"] and f["blkid"]["type"] == "xfs" for f in att)
      and all(f["blkid"]["uuid"] == ref["uuid"] for f in imgs["dev2-xfs"] if not f["mounted"]),
      f"reference {ref}; attached UUIDs {sorted(map(str, uuids))}; types {sorted({f['blkid']['type'] for f in att})}")
check("C2c", "dev2: known.bin has the known SHA-256 through the mount and inside the pod at every attach, and every pod is ready",
      all(ready(f) and f.get("mount_file_sha") == known and f.get("pod_file_sha") == known for f in att),
      f"{sum(1 for f in att if f.get('mount_file_sha') == known and f.get('pod_file_sha') == known)} of {len(att)} observations equal {known[:16]}...; ready {sum(ready(f) for f in att)}")
det = [f for f in imgs["dev2-xfs"] if f["round"] >= 1 and not f["mounted"]]
worst = max((f["diff_blocks"] for f in det), default=None)
check("C2d", "dev2: the image differs from its first state in at most 600 blocks (the xfs log), first below 1 MiB, last below 260 MiB, at every detached observation",
      bool(det) and all(f["diff_blocks"] <= 600 and (f["diff_first"] or 0) < (1 << 20) and (f["diff_last"] or 0) < (260 << 20) for f in det),
      f"{len(det)} observations; differing blocks {sorted({f['diff_blocks'] for f in det})}; last offsets MiB {sorted({round((f['diff_last'] or 0) / 1048576, 2) for f in det})}")
moved = [f for f in obs[a] if f["stage"] == "moved"]
check("C2e", "move: dev2 is mounted on the other machine with the same UUID and known.bin hash",
      bool(moved) and moved[0]["pod"]["machine"] == "0000000000000002" and moved[0]["mounts"] and moved[0]["mounts"][0][0] == "m2"
      and moved[0]["blkid"]["uuid"] == ref["uuid"] and moved[0].get("mount_file_sha") == known,
      f"pod {moved[0]['pod'] if moved else None}; mounts {moved[0]['mounts'] if moved else None}")
n_blkid = len([e for e in naming(dev) if e["cmd"] == "blkid"])
check("C2f", "the trace sees the daemon: at least one blkid naming dev2 per attach (4: three attaches and the move)",
      n_blkid >= 4, f"blkid execs naming {dev}: {n_blkid}")

# C3 dev3: corrupt ext4
a = "ed-corrupt"
dev = LOOP["dev3-corrupt"]
mk = mkfs_on(dev)
oth = other_on(dev)
att = attached(a)
check("C3a", f"dev3 ({dev}, ext4 with a destroyed group descriptor): blkid names ext4, the pod never runs and says why",
      all(f["blkid"]["type"] == "ext4" for f in att) and not any(ready(f) for f in att) and all(f["pod"] and f["pod"]["message"] for f in att),
      f"types {sorted({f['blkid']['type'] for f in att})}; messages {sorted({(f['pod'] or {}).get('message') for f in att})}")
check("C3b", "dev3: the pod is pending (not failed) with that message, at every observation",
      att and all(f["pod"] and f["pod"]["state"] == "pending" for f in att),
      f"states {sorted({(f['pod'] or {}).get('state') for f in att})}")
det = [f for f in imgs["dev3-corrupt"] if f["round"] >= 1 and not f["mounted"]]
check("C3c", "dev3: the SHA-256 of the first 64 MiB and of the whole image never changes (after each attach and each restart), no mkfs and no other writer names it",
      bool(det) and all(f["first64"] == f["ref_first64"] and f["sha"] == f["ref_sha"] for f in det) and not mk and not oth,
      f"{len(det)} observations, all equal: {all(f['sha'] == f['ref_sha'] for f in det)}; mkfs {len(mk)}; other writers {len(oth)}")
MSG = "cannot mount volume "
check("C3d", f"dev3: the pending message starts with {MSG!r} at every observation",
      bool(att) and all(f["pod"] and (f["pod"]["message"] or "").startswith(MSG) for f in att),
      f"messages {sorted({(f['pod'] or {}).get('message') for f in att})}")

# C3n dev3b: reported apart
a = "ed-nosig"
dev = LOOP["dev3b-nosig"]
mk = mkfs_on(dev)
det = [f for f in imgs["dev3b-nosig"] if f["round"] >= 1 and not f["mounted"]]
att = attached(a)
check("APART", f"dev3b ({dev}, ext4 with a zeroed signature, holds files, blkid sees nothing): never formatted, byte for byte unchanged, the pod pending with a message that says the device holds data and is not formatted",
      not mk and bool(det) and all(f["sha"] == f["ref_sha"] and f["first64"] == f["ref_first64"] for f in det)
      and bool(att) and all(f["pod"] and f["pod"]["state"] == "pending" and not ready(f)
                            and (f["pod"]["message"] or "").startswith(MSG) and "holds data but no filesystem" in f["pod"]["message"]
                            and "not formatted" in f["pod"]["message"] for f in att),
      f"mkfs execs {len(mk)} {[e['argv'] + ' at ' + e['ts'] for e in mk]}; images equal to the original at {sum(f['sha'] == f['ref_sha'] for f in det)} of {len(det)} detached observations; pod states {sorted({(f['pod'] or {}).get('state') for f in att})}; messages {sorted({(f['pod'] or {}).get('message') for f in att})}")

# C4 bystanders
dev4, dev7 = LOOP["dev4-unrelated"], LOOP["dev7-decoy"]
d4 = [f for f in imgs["dev4-unrelated"] if f["round"] >= 0 and not f["mounted"]]
d7 = [f for f in imgs["dev7-decoy"] if f["round"] >= 0 and not f["mounted"]]
# The driver itself runs findmnt (probe of the mounts) and sh, mknod, ln, rm (expose and release a device) in the machines
# with `docker exec`; the daemon calls none of them (grep of daemon/src). Every other command naming a bystander is the daemon's.
HARNESS = {"findmnt", "sh", "mknod", "ln", "rm", "mkdir"}
named = naming(dev4) + naming(dev7)
touched = [e for e in named if e["cmd"] not in HARNESS]
by_cmd = defaultdict(int)
for e in named:
    by_cmd[e["cmd"]] += 1
check("C4", f"dev4 ({dev4}, unrelated, data) and dev7 ({dev7}, blank, unrelated): image SHA-256 unchanged at every observation, never mounted, no command of the daemon names them",
      len(d4) == len(imgs["dev4-unrelated"]) and len(d7) == len(imgs["dev7-decoy"]) and all(f["sha"] == f["ref_sha"] for f in d4 + d7) and not touched,
      f"{len(d4)}+{len(d7)} observations equal; commands naming them by name {dict(by_cmd)} (findmnt, sh: the driver's own); the daemon's: {len(touched)}; blank decoy still blkid exit {d7[-1]['blkid']['rc'] if d7 else None}")

# C5 device by path
a = "ed-path"
dev = LOOP["dev5-path"]
mk = mkfs_on(dev)
att = attached(a)
uuids = {f["blkid"]["uuid"] for f in att}
shas = {f["mount_file_sha"] for f in att}
exposed = [f for f in by_k["expose"] if f["app"] == a]
check("C5", f"dev5 ({dev}, blank, only the path in the ready answer, no by-id link): found, formatted exactly once, same UUID and payload at every attach, pod ready",
      len(mk) == 1 and len(uuids) == 1 and None not in uuids and len(shas) == 1 and None not in shas and all(ready(f) for f in att)
      and exposed and not any(f["byid"] for f in exposed),
      f"mkfs {len(mk)}; {len(att)} observations; UUIDs {sorted(map(str, uuids))}; ready {sum(ready(f) for f in att)}; by-id links made {sum(f['byid'] for f in exposed)}")

# C6 no matching device
a = "ed-nomatch"
att = attached(a)
pods = [f for f in by_k["pod"] if f["app"] == a]
last_by_round = {}
for f in pods:
    last_by_round[f["round"]] = f
check("C6a", "no matching device: the pod is not ready at any observation, and after the 90 s window of each round its state is pending, with a message",
      bool(att) and not any(ready(f) for f in att) and not any(p["ready"] for p in pods)
      and all(f["pod"] and f["pod"]["state"] == "pending" and f["pod"]["message"] for f in att),
      f"states at the end of the window {sorted({(f['pod'] or {}).get('state') for f in att})}; messages {sorted({(f['pod'] or {}).get('message') for f in att})}")
check("C6c", f"no matching device: the pending message starts with {MSG!r} at every observation",
      bool(att) and all(f["pod"] and (f["pod"]["message"] or "").startswith(MSG) for f in att),
      f"messages {sorted({(f['pod'] or {}).get('message') for f in att})}")
allmk = [e for e in execs if MKFS.match(e["cmd"])]
devs_mkfs = defaultdict(int)
for e in allmk:
    m = re.search(r"/dev/loop\d+", e["argv"])
    devs_mkfs[m.group(0) if m else "?"] += 1
legit = {LOOP["dev1-blank"], LOOP["dev5-path"]}
check("C6b", "no filesystem is created anywhere else: every mkfs of the whole run names dev1 or dev5; none names dev2, dev3, dev3b, dev4, dev7",
      set(devs_mkfs) <= legit, f"mkfs execs by device {dict(devs_mkfs)}")
mk_blank = mkfs_on(LOOP["dev1-blank"]) + mkfs_on(LOOP["dev5-path"])
t_round = {f["round"]: tod(f["t"]) for f in by_k["round"]}
later = [e for e in mk_blank if t_round.get(2) is not None and e["t"] > t_round[2]]
check("C6d", "mkfs on dev1 and dev5 runs only in round 1 (none after round 2 began, none after any daemon restart)",
      not later, f"mkfs of dev1 and dev5 at {[e['ts'] for e in mk_blank]}; round 2 began at {t_round.get(2)}")

# C7 daemon restarts
rs = by_k["restart"]
ok_rs = len(rs) == 12 and all(f["rc"] == 0 for f in rs) and all(f["ok"] for f in by_k["api-after-restart"])
check("C7", "both daemons were restarted 3 times while the disks were attached and 3 times while detached (12 restarts), and the cluster was healthy after each pair",
      ok_rs, f"{len(rs)} machine restarts, api ok after each: {[f['ok'] for f in by_k['api-after-restart']]}")
for rnd in (1, 2, 3):
    pre = {f["app"]: f for f in obs["ed-blank"] if f["round"] == rnd and f["stage"] == "attached"}
    post = {f["app"]: f for f in obs["ed-blank"] if f["round"] == rnd and f["stage"] == "attached-after-restart"}
    same = bool(pre) and bool(post) and all(ready(post[k]) and post[k]["mounts"] and post[k]["mounts"][0][:2] == pre[k]["mounts"][0][:2] for k in pre)
    check(f"C7r{rnd}", f"round {rnd}: dev1's pod is ready and mounted at the same place after both daemons restarted", same,
          f"{ {k: (post[k]['pod']['state'], post[k]['mounts']) for k in post} }")

# C8 never wiped or relabeled
writers = [e for e in execs if OTHER.match(e["cmd"]) and re.search(r"/dev/loop\d+", e["argv"])]
check("C8", "no wipefs, sgdisk, dd, tune2fs, e2label, xfs_admin, resize2fs or mkswap names a loop device in the whole run",
      not writers, f"{len(writers)}: {[e['argv'] for e in writers][:5]}")

anyw = [e for e in execs if OTHER.match(e["cmd"])]
check("C8b", "(added after the runs, stricter than C8: the tracer can fail to read an argv word) no wipefs, sgdisk, dd, tune2fs, e2label, xfs_admin, resize2fs or mkswap is exec'd at all in the two machines, whatever its argv",
      not anyw, f"{len(anyw)} execs: {sorted({e['cmd'] for e in anyw})}")
unread = [e for e in execs if MKFS.match(e["cmd"]) and not re.search(r"/dev/loop\d+", e["argv"])]
check("C8c", "(added after the runs) every mkfs exec of the run has its device in the trace (none with an unread argv)",
      not unread, f"{len(unread)} mkfs execs without a device word")

# C9 leftovers
left = by_k["volumes-left"]
check("C9", "the volumes were disposed of at the end", bool(left) and left[0]["left"] == [], f"{left[0]['left'] if left else None}")
print()
print("Commands of the daemon that touch disks, from the trace (one line per exec):")
for e in execs:
    if e["cmd"] in ("blkid", "mount", "umount", "mkfs.ext4", "mke2fs", "mkfs", "resize2fs") or MKFS.match(e["cmd"]):
        print(f"  {e['ts']} ns={e['ns']} pid={e['pid']} {e['cmd']} {e['argv']}")
bad = [r for r in results if not r[2] and r[0] != "APART"]
print(f"SUMMARY: {sum(1 for r in results if r[2])} of {len(results)} checks pass; failing: {[r[0] for r in results if not r[2]]}")
