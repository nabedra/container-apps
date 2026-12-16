#!/usr/bin/env python3
"""COR-005: read the exec trace of one run and report what the nca daemon and the nca commands executed.

    python3 analyze.py main|mut RUN_DIR OUT_DIR

RUN_DIR holds what run.sh wrote (exec.out, exec.err, machines.txt, commands.log, cgroup-procs.txt, ...). OUT_DIR gets
analysis.txt, summary.json, external-programs.txt and trace-my-machines.txt.gz (the execs of the four machines'
PID namespaces, with the tree each belongs to). The expectations are fixed here, before the run:

  main: 0 execs whose file or argv[0] names python in any `nca daemon` tree or `nca` command tree; 0 opens of a path
        containing ".py" by a daemon tree; 0 lost events; every `nca` command the script started is in the trace.
  mut:  the same check must find execs of python3 and an open of a .py path in a daemon tree.

A process is in a daemon tree when it is `nca daemon` (exec of a file named nca with argv[1] "daemon" in a machine's PID
namespace) or a descendant of one by fork (the F lines, resolved by time); in a command tree when it is another `nca`
exec in a machine's PID namespace, or a descendant of one. The machine of a process is its PID namespace.
"""

import bisect
import collections
import gzip
import json
import os
import re
import sys

G, RUN, OUT = sys.argv[1:4]
os.makedirs(OUT, exist_ok=True)


def base(path):
    return path.rsplit("/", 1)[-1]


# ---- inputs --------------------------------------------------------------------------------------------------------
machines = {}  # pidns inode -> machine name
init_pid = {}
for line in open(f"{RUN}/machines.txt"):
    name, pid, ns, cid = line.split()
    machines[int(ns)] = name
    init_pid[name] = int(pid)

execs = []  # dicts: ns tgid tid ppid tree pidns file argv
cur = {}  # tgid -> the exec record the next A lines belong to
forks = collections.defaultdict(list)  # child tgid -> [(ns, parent tgid)]
opens = []  # (ns, tgid, tree, call, path)
maps = {}
b_ns = e_ns = None
bad_lines = 0
with open(f"{RUN}/exec.out", errors="replace") as f:
    for line in f:
        line = line.rstrip("\n")
        k = line[:2]
        try:
            if k == "X ":
                _, ns, tgid, tid, ppid, tree, pidns, file = line.split(" ", 7)
                rec = dict(ns=int(ns), tgid=int(tgid), tid=int(tid), ppid=int(ppid), tree=int(tree), pidns=int(pidns), file=file, argv=[])
                execs.append(rec)
                cur[rec["tgid"]] = rec
            elif k == "A ":
                _, ns, tgid, i, s = line.split(" ", 4)
                r = cur.get(int(tgid))
                if r is not None and int(i) == len(r["argv"]):
                    r["argv"].append(s)
                elif r is not None:
                    r["argv"].append(s)  # out of order within a line burst: keep, order is not used beyond argv[0..1]
            elif k == "F ":
                _, ns, parent, child = line.split(" ")
                forks[int(child)].append((int(ns), int(parent)))
            elif k == "O ":
                _, ns, tgid, tree, call, path = line.split(" ", 5)
                opens.append((int(ns), int(tgid), int(tree), call, path))
            elif k == "B ":
                b_ns = int(line.split()[1])
            elif k == "E ":
                e_ns = int(line.split()[1])
            elif line.startswith("@"):
                m = re.match(r"@(\w+): (\d+)", line)
                if m:
                    maps[m.group(1)] = int(m.group(2))
            elif k == "T ":
                pass
        except ValueError:
            bad_lines += 1

for lst in forks.values():
    lst.sort()
fork_ns = {c: [x[0] for x in lst] for c, lst in forks.items()}
execs.sort(key=lambda r: r["ns"])
err = open(f"{RUN}/exec.err", errors="replace").read()
lost = sum(int(x) for x in re.findall(r"Lost (\d+) events", err))
# fixed expectations of the whole trace
duration_s = (e_ns - b_ns) / 1e9 if b_ns and e_ns else None


def argv_of(r):
    return r["argv"] or [base(r["file"])]


def is_nca(r):
    return base(r["file"]) == "nca" or base(argv_of(r)[0]) == "nca"


def is_daemon_exec(r):
    return is_nca(r) and len(r["argv"]) > 1 and r["argv"][1] == "daemon"


# A program started by name (Command::new("wg")) is tried in each directory of PATH, one execve call each, until one works.
# Consecutive calls of one process with the same argv are one launch; the last call of a launch is the one that was
# answered (the others failed with ENOENT, or the launch failed everywhere).
last_by_tgid = {}
for r in execs:
    prev = last_by_tgid.get(r["tgid"])
    same = prev is not None and prev["argv"] == r["argv"] and base(prev["file"]) == base(r["file"])
    if same:
        lst = forks.get(r["tgid"], [])
        i = bisect.bisect_right(fork_ns.get(r["tgid"], []), r["ns"]) - 1
        if i >= 0 and lst[i][0] > prev["ns"]:
            same = False  # the pid was born again between the two calls
    r["first"] = not same
    if prev is not None and same:
        prev["final"] = False
    r["final"] = True
    last_by_tgid[r["tgid"]] = r

mine = [r for r in execs if r["pidns"] in machines]
droots = collections.defaultdict(list)  # tgid -> [exec ns]
croots = collections.defaultdict(list)
for r in mine:
    if is_nca(r):
        (droots if is_daemon_exec(r) else croots)[r["tgid"]].append(r["ns"])


def tree_of(tgid, t):
    """1 if (tgid at time t) is a `nca daemon` process or its descendant, 2 for a `nca` command, else 0.
    A root counts only if its exec came after the process was born (a pid is reused)."""
    cur_t, cur_p = t, tgid
    for _ in range(300):
        lst = forks.get(cur_p)
        i = bisect.bisect_right(fork_ns[cur_p], cur_t) - 1 if lst else -1
        born = lst[i][0] if i >= 0 else 0
        if any(born <= x <= cur_t for x in droots.get(cur_p, ())):
            return 1
        if any(born <= x <= cur_t for x in croots.get(cur_p, ())):
            return 2
        if i < 0:
            return 0
        cur_t, cur_p = lst[i][0], lst[i][1]
    return 0


for r in mine:
    r["mtree"] = tree_of(r["tgid"], r["ns"])
    r["machine"] = machines[r["pidns"]]


def pythonish(r):
    a0 = argv_of(r)[0]
    return ("python" in r["file"].lower() or "python" in base(a0).lower()
            or any(x.endswith(".py") and "*" not in x for x in r["argv"][1:]) or r["file"].endswith(".py"))


# ---- the trace itself ------------------------------------------------------------------------------------------------
lines = []
say = lines.append
say(f"COR-005 analysis, group {G}")
say(f"trace: {len(execs)} exec calls kernel-wide, {sum(len(v) for v in forks.values())} new processes, {len(opens)} opens of a path with .py by a tree; "
    f"{duration_s:.1f} s from the first to the last line; lost events {lost}; unreadable lines {bad_lines}")
say(f"bpftrace counters at exit: {maps}")
first = min((r["ns"] for r in mine if is_nca(r)), default=None)
last = max((r["ns"] for r in mine if is_nca(r) or r["mtree"]), default=None)
if first and last:
    say(f"first nca exec of the cluster to the last exec in a tree: {(last - first) / 1e9:.1f} s; trace begun {(first - b_ns) / 1e9:.1f} s before the first, ended {(e_ns - last) / 1e9:.1f} s after the last")

# ---- completeness: the commands the script started against the commands traced -------------------------------------------------------
cmd_expected = collections.Counter()
for line in open(f"{RUN}/commands.log"):
    parts = line.rstrip("\n").split(" ")
    cmd_expected[(parts[1], " ".join(parts[2:]))] += 1
cmd_traced = collections.Counter()
cli_execs = [r for r in mine if is_nca(r) and not is_daemon_exec(r)]
for r in cli_execs:
    cmd_traced[(r["machine"], " ".join(r["argv"][1:]))] += 1
missing = cmd_expected - cmd_traced
extra = cmd_traced - cmd_expected
say("")
say(f"completeness: the script started {sum(cmd_expected.values())} `nca` commands in the machines; the trace holds {sum(cmd_traced.values())} nca command execs there "
    f"(missing from the trace {sum(missing.values())}, in the trace but not started by the script {sum(extra.values())})")
for (m, a), n in sorted(missing.items())[:10]:
    say(f"  missing: {m} nca {a} x{n}")
for (m, a), n in sorted(extra.items())[:10]:
    say(f"  extra: {m} nca {a} x{n}")
by_m = collections.Counter(r["machine"] for r in cli_execs)
say("nca commands by machine: " + ", ".join(f"{m} {by_m[m]}" for m in sorted(by_m)))

dr = [r for r in mine if is_daemon_exec(r)]
say("")
say(f"daemons: {len(dr)} exec(s) of `nca daemon`: " + "; ".join(f"{r['machine']} tgid {r['tgid']} file {r['file']} argv {' '.join(r['argv'])}" for r in dr))

# ---- executions in the trees ----------------------------------------------------------------------------------------------
d_ex = [r for r in mine if r["mtree"] == 1 and not is_daemon_exec(r)]
c_ex = [r for r in mine if r["mtree"] == 2 and not is_nca(r)]
say("")
say(f"executions by the daemon trees (children of `nca daemon`, any depth): {len(d_ex)} execve calls, {sum(1 for r in d_ex if r['final'])} launches; by the nca command trees (children of a command): {len(c_ex)} calls, {sum(1 for r in c_ex if r['final'])} launches")
py_d = [r for r in d_ex if pythonish(r)]
py_c = [r for r in c_ex if pythonish(r)]
py_cmd_roots = [r for r in cli_execs if pythonish(r)] + [r for r in dr if pythonish(r)]
say(f"python in a daemon tree: {len(py_d)} execve calls ({sum(1 for r in py_d if r['final'])} launches); in a command tree: {len(py_c)}; nca execs themselves naming python: {len(py_cmd_roots)}")
for r in py_d[:20]:
    say(f"  daemon tree on {r['machine']}: file {r['file']} argv {' '.join(r['argv'])[:200]}")
for r in py_c[:20]:
    say(f"  command tree on {r['machine']}: file {r['file']} argv {' '.join(r['argv'])[:200]}")
py_mine = [r for r in mine if pythonish(r)]
say(f"python anywhere in the four machines' PID namespaces (any process, any parent): {len(py_mine)}")
for r in py_mine[:10]:
    say(f"  {r['machine']}: tree {r['mtree']} file {r['file']}")
py_all = [r for r in execs if pythonish(r)]
byns = collections.Counter("machine" if r["pidns"] in machines else "elsewhere" for r in py_all)
client_ns = int(open(f"{RUN}/client-ns.txt").read().split()[0]) if os.path.exists(f"{RUN}/client-ns.txt") else None
py_client = [r for r in py_all if r["pidns"] == client_ns]
say(f"python execs in the client container's PID namespace (the SDK steps and the receiver run there): {len(py_client)}"
    + (": " + ", ".join(sorted({base(r['file']) for r in py_client})) if py_client else ""))
say(f"python execs kernel-wide (host scripts, the client container, other agents' clusters): {len(py_all)} ({dict(byns)}); the tracer sees python when it runs")
say("every execve call is counted, the failed ones too: the trace is taken at the call, before the kernel answers")

# two ways to tell a process in a tree: the fork log read here, and the flag the tracer kept in the kernel
flag_vs_log = sum(1 for r in mine if r["tree"] != r["mtree"])
outside = [r for r in execs if r["pidns"] not in machines and tree_of(r["tgid"], r["ns"]) in (1, 2)]
say("")
say(f"cross-checks: execs of the four machines where the kernel's flag and the fork log disagree on the tree: {flag_vs_log} of {len(mine)}; "
    f"execs outside the four machines' PID namespaces that the fork log puts in one of their trees: {len(outside)}")

# opens
# an open belongs to my cluster when its process is in a daemon tree of one of my machines (tree_of uses only their roots)
o_d = [o for o in opens if tree_of(o[1], o[0]) == 1]
say("")
say(f"opens of a path containing '.py' by a process in a daemon tree of the four machines: {len(o_d)}")
for o in o_d[:10]:
    say(f"  tgid {o[1]} {o[3]} {o[4]}")
o_c = [o for o in opens if tree_of(o[1], o[0]) == 2]
say(f"opens of a path containing '.py' by a process in a command tree: {len(o_c)}")
say(f"opens by any tree of any cluster in the kernel (the in-kernel flag): {len(opens)}")

# ---- external programs -----------------------------------------------------------------------------------------------------------------
def table(rs, title):
    calls = collections.Counter(base(r["file"]) for r in rs)
    fin = [r for r in rs if r["final"]]
    c = collections.Counter(base(r["file"]) for r in fin)
    t = [f"{title}: {len(fin)} launches ({len(rs)} execve calls), {len(c)} different programs"]
    for name, n in c.most_common():
        sub = collections.Counter()
        for r in fin:
            if base(r["file"]) == name and len(r["argv"]) > 1:
                sub[r["argv"][1] if not r["argv"][1].startswith("-") else " ".join(r["argv"][1:3])] += 1
        t.append(f"  {n:6d} launches {calls[name]:6d} calls  {name}" + ("   first words: " + ", ".join(f"{w} x{n2}" for w, n2 in sub.most_common(6)) if sub else ""))
    return t


ext = table(d_ex, "programs executed by the daemon trees") + [""] + table(c_ex, "programs executed by `nca` commands")
open(f"{OUT}/external-programs.txt", "w").write("\n".join(ext) + "\n")
say("")
lines.extend(ext)

# ---- what systemd says of nca.service at the end (taken after the tracer ended, the cluster idle) ------------------------------------
say("")
svc = open(f"{RUN}/service-end.txt").read() if os.path.exists(f"{RUN}/service-end.txt") else ""
restarts = re.findall(r"NRestarts=(\d+)", svc)
procs = re.findall(r"cgroup of nca.service.*?\n(.*?)mappings of", svc, re.S)
maps_py = re.findall(r"(\d+) of \d+ mappings", svc)
say(f"nca.service at the end: NRestarts {restarts}; processes in its cgroup {[len([x for x in p.splitlines() if x.strip()]) for p in procs]}; "
    f"mappings of the daemon naming python {maps_py}")

# ---- guard: no key or secret in what is written ----------------------------------------------------------------------------------
secrets = []
for p in (f"{RUN}/../../api_key",):
    if os.path.exists(p):
        secrets.append(open(p).read().strip())
for line in lines:
    for s in secrets:
        if s and s in line:
            raise SystemExit("a key is in the report")

# the check, with the expectations fixed in the header: it passes when none of these is non-zero
check = {"python execs in a daemon tree": len(py_d), "python execs in a command tree": len(py_c), "nca execs naming python": len(py_cmd_roots),
         "opens of .py by a daemon tree": len(o_d), "opens of .py by a command tree": len(o_c), "lost events": lost,
         "commands started but not traced": sum(missing.values())}
bad = {k: v for k, v in check.items() if v}
say("")
say("CHECK " + ("PASS" if not bad else "FAIL") + ": " + "; ".join(f"{k} {v}" for k, v in check.items()))
open(f"{OUT}/analysis.txt", "w").write("\n".join(lines) + "\n")
with gzip.open(f"{OUT}/trace-my-machines.txt.gz", "wt") as g:
    for r in mine:
        g.write(f"{r['ns']} {r['machine']} tree{r['mtree']} tgid {r['tgid']} ppid {r['ppid']} {r['file']} | {' '.join(r['argv'])[:400]}\n")
    for o in opens:
        if tree_of(o[1], o[0]) in (1, 2):
            g.write(f"{o[0]} OPEN tgid {o[1]} {o[3]} {o[4]}\n")

summary = dict(
    check_pass=not bad, check=check, group=G, exec_calls=len(execs), new_processes=sum(len(v) for v in forks.values()), duration_s=duration_s, lost_events=lost, bad_lines=bad_lines,
    counters=maps, commands_started=sum(cmd_expected.values()), commands_traced=sum(cmd_traced.values()),
    commands_missing=sum(missing.values()), commands_extra=sum(extra.values()),
    daemon_execs=len(dr), daemon_tree_calls=len(d_ex), daemon_tree_launches=sum(1 for r in d_ex if r["final"]), command_tree_calls=len(c_ex), command_tree_launches=sum(1 for r in c_ex if r["final"]),
    python_in_daemon_tree=len(py_d), python_in_command_tree=len(py_c), python_nca_exec=len(py_cmd_roots),
    flag_vs_log_disagreements=flag_vs_log, execs_in_my_machines=len(mine), tree_execs_outside_machine_ns=len(outside),
    python_in_machines=len(py_mine), python_kernel_wide=len(py_all), python_in_client_container=len(py_client),
    py_opens_daemon_tree=len(o_d), py_opens_command_tree=len(o_c), py_opens_all_trees=len(opens),
    nca_service_nrestarts=restarts,
    first_to_last_s=((last - first) / 1e9) if first and last else None,
    programs_daemon=dict(collections.Counter(base(r["file"]) for r in d_ex if r["final"])),
    programs_commands=dict(collections.Counter(base(r["file"]) for r in c_ex if r["final"])),
    python_daemon_files=sorted({r["file"] for r in py_d}),
)
json.dump(summary, open(f"{OUT}/summary.json", "w"), indent=1)
print("\n".join(lines))
