"""RES-014 self-test of evaluate.py on edited copies of a recorded run (no engine, no product).
Usage: selftest.py RUN_DIR
Copies RUN_DIR twice and edits the snapshot S4 of every machine:
  collected: the daemon-pulled images that no container uses are deleted from the lists, as an image collection would;
             evaluate.py must then find no unused daemon-pulled image, keep the operator image, and still report everything else.
  overreach: as collected, and also the image of one running container is deleted;
             evaluate.py must then report an image missing for a running container.
This shows that the comparison by image id can come out true and can notice an in-use image that is gone.
It says nothing about the product."""
import os
import re
import shutil
import subprocess
import sys

src = sys.argv[1]
here = os.path.dirname(os.path.abspath(__file__))
MACH = ["m1", "m2", "m3"]


def edit(path, overreach):
    lines = open(path).read().split("\n")
    sec, cur = {}, None
    for i, l in enumerate(lines):
        if l.startswith("## "):
            cur = l[3:].split(":")[0].split(" (")[0]
            sec[cur] = []
        elif cur:
            sec[cur].append(i)
    used = set()
    for i in sec["containers"]:
        f = lines[i].split("|")
        if len(f) > 8 and (f[8] or f[9]):
            used.add(f[2])
    drop = set()
    for i in sec["image details"]:
        iid, dg = lines[i].split("|")[:2]
        if re.search(r"/live/(rollapp|job|stopapp|steady)@", dg) and iid not in used:
            drop.add(iid)
    if overreach:
        running = [lines[i].split("|")[2] for i in sec["containers"] if lines[i].split("|")[3] == "running" and lines[i].split("|")[8].startswith("steady/")]
        drop |= set(running[:1])
    out = []
    for i, l in enumerate(lines):
        if any(i in sec[s] for s in ("images", "image details", "dangling images")) and l.split("|")[0] in drop:
            continue
        out.append(l)
    open(path, "w").write("\n".join(out))
    return len(drop)


for name, over in (("collected", False), ("overreach", True)):
    dst = os.path.join(os.path.dirname(os.path.abspath(src)), f"selftest-{name}")
    shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("ps-*.jsonl", "pods.jsonl"))
    n = [edit(os.path.join(dst, f"snap-S4-{m}.txt"), over) for m in MACH]
    print(f"== {name}: images deleted from the S4 lists per machine: {n}")
    r = subprocess.run([sys.executable, os.path.join(here, "evaluate.py"), dst], capture_output=True, text=True)
    for line in r.stdout.splitlines():
        if line.startswith("CHECK") and any(k in line for k in ("no_daemon_pulled", "operator_image", "never_removed")):
            print(line[:700])
    shutil.rmtree(dst, ignore_errors=True)
