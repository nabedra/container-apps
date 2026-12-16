#!/usr/bin/env python3
"""SEC-022: reads what run.sh left in WORK/sec022/GROUP and counts. ``analyze.py GROUP`` (env LIVE_WORK,
LIVE_PREFIX). Writes summary.json beside the raw files and, in ASSETS, the redacted files the evidence
note quotes. Redacted means: every value replaced by its label, no environment, no key, only lines that
belong to this run. The raw files (they hold the values, and the environments of every process of the
machine) stay outside the repository."""
import collections
import glob
import json
import os
import re
import statistics
import subprocess
import sys

G = sys.argv[1]
LIVE_WORK = os.environ.get("LIVE_WORK", os.path.expanduser("~/nca123/live-nca-bl-sec022"))
PREFIX = os.environ.get("LIVE_PREFIX", "nca-bl-sec022")
W = os.path.join(LIVE_WORK, "sec022", G)
HERE = os.path.dirname(os.path.abspath(__file__))
ASSETS = os.environ.get("ASSETS", os.path.join(HERE, "..", "..", "evidence", "assets", "SEC-022", G))
os.makedirs(ASSETS, exist_ok=True)

needles = {}
for line in open(os.path.join(W, "needles")):
    label, _, value = line.rstrip("\n").partition(" ")
    if label:
        needles[label] = value
LABELS = list(needles)
PRODUCT = [x for x in LABELS if re.match(r"^(LS|LR|RS|RR|DS|DR)\d$", x)]          # must occur 0 times
MUTSDK = [x for x in LABELS if re.match(r"^(MS|MR)\d$", x)]
CONTROL = ["C1", "C2", "C3", "CJ", "CD"]
REFUSED = [x for x in LABELS if re.match(r"^X\d+$", x)]
HIST = [x for x in LABELS if re.match(r"^H[LR]\d$", x)]


other = {}
for g2 in ("main", "mut"):
    p2 = os.path.join(LIVE_WORK, "sec022", g2, "needles")
    if g2 != G and os.path.exists(p2):
        for line in open(p2):
            label, _, value = line.rstrip("\n").partition(" ")
            if label:
                other[f"{g2}:{label}"] = value


def red(text):
    """The text with every value (this group's, and those of the other group's run) replaced by <label>."""
    for label, value in list(needles.items()) + list(other.items()):
        text = text.replace(value, f"<{label}>")
    return text


def count(blob, labels):
    b = blob if isinstance(blob, bytes) else blob.encode(errors="replace")
    return {x: b.count(needles[x].encode()) for x in labels if b.count(needles[x].encode())}


GUARD = []


def write(name, text):
    """Writes an asset. A value (of any run) in the text is a fault and is listed; container ids are shortened."""
    for label, value in list(needles.items()) + list(other.items()):
        if value in text:
            GUARD.append((name, label))
    text = re.sub(r"[0-9a-f]{64}", lambda m: m.group(0)[:12] + "...", text)
    with open(os.path.join(ASSETS, name), "w") as f:
        f.write(text)


S = {"group": G, "labels": len(LABELS)}
base = open(os.path.join(W, "baseline.txt")).read()
S["baseline"] = red(base)
m = re.search(r"clock real (\d+) (\d+)", base)
real0, mono0 = int(m.group(1)), int(m.group(2))
marks = {}
for line in open(os.path.join(W, "marks")):
    k, v = line.split()
    marks[k] = mono0 + int((float(v) * 1e9) - real0)


def window(a, b):
    return marks[a], marks[b]


# ───────────────────────── sampler ─────────────────────────
def gaps(files, lo=None, hi=None):
    ts = []
    for f in files:
        ts += [int(x) for x in open(f)]
    ts = sorted(t for t in ts if (lo is None or t >= lo) and (hi is None or t <= hi))
    g = [(b - a) / 1e6 for a, b in zip(ts, ts[1:])]
    if not g:
        return None
    g_sorted = sorted(g)
    return {"reads": len(ts), "median_ms": round(statistics.median(g), 2), "p99_ms": round(g_sorted[int(len(g) * 0.99)], 2),
            "longest_ms": round(max(g), 2), "gaps_over_10ms": sum(1 for x in g if x > 10), "gaps": len(g)}


sd = os.path.join(W, "sampler")
hits_text = open(os.path.join(sd, "hits.log")).read()
start_line = hits_text.splitlines()[0]
end_line = [x for x in hits_text.splitlines() if x.startswith("END")][-1]
S["sampler"] = {"start": start_line, "end": end_line, "windows": {}}
wins = {"whole run": ("observers-ready", "observers-stop"), "local socket loop": ("local-start", "local-end"),
        "remote context loop": ("remote-start", "remote-end"), "sdk": ("sdk-start", "sdk-end")}
if "control-start" in marks:
    wins["control"] = ("control-start", "control-end")
    wins["refusals"] = ("refuse-start", "refuse-end")
    wins["history"] = ("history-start", "history-end")
for name, (a, b) in wins.items():
    lo, hi = window(a, b)
    S["sampler"]["windows"][name] = {
        "pass starts": gaps(glob.glob(os.path.join(sd, "passes-*.txt")), lo, hi),
        "reads of one process (3 probes)": [gaps(glob.glob(os.path.join(sd, f"probe{j}-*.txt")), lo, hi) for j in range(3)],
        "seconds": round((hi - lo) / 1e9, 1),
    }
sampler_hits = collections.defaultdict(lambda: {"cmdline": set(), "environ": set()})
hits_by_comm = collections.defaultdict(set)      # (label, comm) -> pids
for line in hits_text.splitlines():
    m = re.match(r"HIT t=(\d+) pid=(\d+) field=(\w+) label=(\w+) comm=(\S*)", line)
    if m:
        sampler_hits[m.group(4)][m.group(3)].add(int(m.group(2)))
        hits_by_comm[(m.group(4), m.group(5))].add(int(m.group(2)))
S["sampler"]["hits"] = {k: {f: len(p) for f, p in v.items() if p} for k, v in sorted(sampler_hits.items())}
S["sampler"]["lines_with_values"] = len(re.findall("HIT ", hits_text))
write("sampler-hits.log", hits_text)
seen_lines = open(os.path.join(sd, "seen.log")).read().splitlines()
ids = {}
for name in ("m1", "m2", "m3", "m4", "client"):
    out = subprocess.run(["docker", "inspect", "-f", "{{.Id}}", f"{PREFIX}-{name}"], capture_output=True, text=True).stdout.strip()
    ids[name] = out
cover = collections.defaultdict(set)
for line in seen_lines:
    m = re.match(r"SEEN t=\d+ pid=(\d+) comm=(\S*) cgroup=(.*?) hash=", line)
    if not m:
        continue
    pid, comm, cg = int(m.group(1)), m.group(2), m.group(3)
    where = next((n for n, i in ids.items() if i and i[:64] in cg), "outside my containers")
    cover[where].add(pid)
S["sampler"]["distinct_processes_seen"] = {k: len(v) for k, v in sorted(cover.items())}
comm_in = collections.defaultdict(collections.Counter)
for line in seen_lines:
    m = re.match(r"SEEN t=\d+ pid=(\d+) comm=(\S*) cgroup=(.*?) hash=", line)
    if m:
        where = next((n for n, i in ids.items() if i and i[:64] in m.group(3)), None)
        if where:
            comm_in[where][m.group(2)] += 1
S["sampler"]["comms_seen_in_machines"] = {k: dict(v.most_common(14)) for k, v in comm_in.items()}
mine_seen = [x for x in seen_lines if "cmd=" in x and ("sec022" in x or " comm=echo " in x)]
write("sampler-seen-mine.log", red("\n".join(mine_seen)) + "\n")
nca_seen = [x for x in mine_seen if re.search(r" comm=(nca\S*|mut-\S*) ", x) and "secret set" in x]
S["sampler"]["cli_processes_seen"] = len(nca_seen)

# ───────────────────────── exec trace ─────────────────────────
groups, cur, exits = [], {}, collections.defaultdict(list)
last_line_kind = None
for raw in open(os.path.join(W, "exec.out"), errors="replace"):
    m = re.match(r"^([XAVTQ]) (\d+) (\d+) (.*)$", raw.rstrip("\n"))
    if not m:
        if cur and last_line_kind and groups:
            pass
        continue
    kind, ns, tgid, rest = m.group(1), int(m.group(2)), int(m.group(3)), m.group(4)
    if kind == "X":
        g = {"ns": ns, "tgid": tgid, "file": rest.split(" ", 1)[1] if " " in rest and rest.split(" ", 1)[0].isdigit() else rest,
             "args": [], "env": [], "cut": []}
        groups.append(g)
        cur[tgid] = g
    elif kind == "A" and tgid in cur:
        cur[tgid]["args"].append(rest.split(" ", 1)[1] if " " in rest else "")
    elif kind == "V" and tgid in cur:
        cur[tgid]["env"].append(rest.split(" ", 1)[1] if " " in rest else "")
    elif kind == "T" and tgid in cur:
        cur[tgid]["cut"].append(rest)
    elif kind == "Q":
        exits[tgid].append(ns)
err = open(os.path.join(W, "exec.err")).read()
lost = re.findall(r"[Ll]ost (\d+)", err)
S["exec_trace"] = {"exec_calls": len(groups), "lost_event_messages": lost, "truncated_lists": sum(1 for g in groups if g["cut"]),
                   "bpftrace_stderr_lines": len(err.splitlines())}
per = collections.defaultdict(lambda: {"argv": 0, "envp": 0})
hit_groups = collections.defaultdict(list)
for g in groups:
    a, e = "\0".join(g["args"]), "\0".join(g["env"])
    for x in LABELS:
        v = needles[x]
        if v in a or v in g["file"]:
            per[x]["argv"] += 1
            hit_groups[x].append(g)
        if v in e:
            per[x]["envp"] += 1
            if g not in hit_groups[x]:
                hit_groups[x].append(g)
S["exec_trace"]["per_value"] = {k: dict(v) for k, v in sorted(per.items())}


def lifetime_us(g):
    later = [t for t in exits.get(g["tgid"], []) if t >= g["ns"]]
    return (min(later) - g["ns"]) / 1e3 if later else None


def life_stats(gs):
    xs = [lifetime_us(g) for g in gs]
    xs = [x for x in xs if x is not None]
    return {"processes": len(gs), "with_exit_event": len(xs), "median_us": round(statistics.median(xs), 1) if xs else None,
            "min_us": round(min(xs), 1) if xs else None, "max_us": round(max(xs), 1) if xs else None}


S["exec_trace"]["lifetimes"] = {}
for x in ("C1", "C2", "C3"):
    if x in hit_groups:
        S["exec_trace"]["lifetimes"][x] = life_stats(hit_groups[x])


def is_cli(g):
    return os.path.basename(g["file"]) in ("nca", "nca-mut", "nca-e7c08286", "mut-SEC-022")


cli_groups = [g for g in groups if is_cli(g) and "secret" in g["args"][:6] and "set" in g["args"][:7]
              and any(a.startswith("sec022-") for a in g["args"])]
S["exec_trace"]["cli_secret_set_processes"] = life_stats(cli_groups)
S["exec_trace"]["cli_secret_set_argv_shapes"] = collections.Counter(red(" ".join(g["args"][1:])) for g in cli_groups).most_common(12)
S["exec_trace"]["cli_secret_set_argv_shapes"] = [[a, b] for a, b in S["exec_trace"]["cli_secret_set_argv_shapes"]]
# Catch rates of the sampler. The kernel's pid in the trace is not the pid of this distro's /proc, so
# processes are matched by what they are: the program (echo, true, nca) and the value or the name it carries.
catch = {}
for x, prog in (("C1", "echo"), ("C2", "echo"), ("C3", "true")):
    traced = [g for g in hit_groups.get(x, []) if os.path.basename(g["file"]) == prog]
    got = hits_by_comm.get((x, prog), set())
    catch[f"{x} ({prog})"] = {"traced": len(traced), "sampler_caught": len(got), "rate": round(len(got) / len(traced), 3) if traced else None,
                              "lifetime_us": life_stats(traced)}
traced_dockers = [g for g in hit_groups.get("C2", []) if os.path.basename(g["file"]) == "docker"]
catch["C2 (the docker client of each exec)"] = {"traced": len(traced_dockers), "sampler_caught": len(hits_by_comm.get(("C2", "docker"), set())),
                                                 "lifetime_us": life_stats(traced_dockers)}
loop_re = re.compile(r"sec022-([lr])([123])")
for part in ("l", "r"):
    gs = [g for g in cli_groups if any(re.fullmatch(f"sec022-{part}[123]", a) for a in g["args"])]
    sp = set()
    for line in nca_seen:
        mm = re.match(r"SEEN t=\d+ pid=(\d+).*cmd=\"(.*)\"", line)
        if mm and re.search(f"secret set sec022-{part}[123] ", mm.group(2)):
            sp.add(int(mm.group(1)))
    catch["nca secret set, " + ("local socket" if part == "l" else "remote context")] = {
        "traced": len(gs), "sampler_caught": len(sp), "rate": round(len(sp) / len(gs), 3) if gs else None, "lifetime_us": life_stats(gs)}
S["catch_rates"] = catch
# sanitised excerpt of the exec trace: calls that carry a value or are a call of this run
keep = []
for g in groups:
    base_name = os.path.basename(g["file"])
    carries = any(g in hit_groups[x] for x in LABELS)
    mine = base_name in ("nca", "docker", "echo", "true", "logger", "nca-mut") and any("sec022" in a for a in g["args"])
    if carries or mine or (base_name in ("echo", "true") and g["tgid"] in {h["tgid"] for x in CONTROL for h in hit_groups[x]}):
        envnames = [e.split("=", 1)[0] for e in g["env"] if any(needles[x] in e for x in LABELS)]
        keep.append(f"{(g['ns'] - marks['observers-ready']) / 1e6:12.3f} ms tgid={g['tgid']} {red(g['file'])} argv={json.dumps([red(a) for a in g['args']])} "
                    f"env_with_value={envnames} life_us={lifetime_us(g)}")
write("exec-trace-calls.txt", "\n".join(keep) + "\n")
S["exec_trace"]["excerpt_lines"] = len(keep)

# ───────────────────────── strace ─────────────────────────
S["strace"] = {}
for part in ("local", "remote"):
    p = os.path.join(W, f"strace-{part}.out")
    data = open(p, errors="replace").read()
    lines = [x for x in data.splitlines() if "execve(" in x or "execveat(" in x]
    ok = [x for x in lines if not x.endswith("ENOENT (No such file or directory)")]
    nca = [x for x in ok if re.search(r'execve\("[^"]*(/nca[^"/]*|/mut-[^"/]*|docker)"', x) and "secret" in x]
    S["strace"][part] = {"execve_lines": len(lines), "successful_or_not_enoent": len(ok), "secret_set_calls": len(nca),
                         "value_occurrences": count(data, LABELS), "bytes": len(data)}
    cut = []
    for x in nca:
        mm = re.match(r"^(\d+)\s+execve\((\"[^\"]*\"), (\[.*?\]), ", x)
        cut.append(red(f"{mm.group(1)} execve({mm.group(2)}, {mm.group(3)}, <env omitted>)") if mm else red(x[:200]))
    write(f"strace-{part}-secret-calls.txt", "\n".join(cut) + "\n")

# ───────────────────────── outputs of the loops, refusals, help ─────────────────────────
S["loop_outputs"] = {}
for f in sorted(glob.glob(os.path.join(W, "out", "local-*.txt")) + glob.glob(os.path.join(W, "out", "remote-*.txt"))):
    t = open(f, errors="replace").read()
    S["loop_outputs"][os.path.basename(f)] = {"value_occurrences": count(t, LABELS), "text": red(t).strip()[:300]}
loops = "\n".join(f"{k}: {v['text']}" for k, v in S["loop_outputs"].items())
write("loop-outputs.txt", loops + "\n")

refuse_rows = []
if G == "main":
    for mode in ("remote", "local"):
        for n in range(1, 11):
            o = os.path.join(W, "out", f"refuse-{mode}-{n}")
            out_t, err_t = open(o + ".out", errors="replace").read(), open(o + ".err", errors="replace").read()
            code = open(o + ".code").read().strip()
            lab = f"X{n}"
            refuse_rows.append({"mode": mode, "case": n, "exit": code, "stdout_bytes": len(out_t), "stderr_bytes": len(err_t),
                                "value_in_stdout": out_t.count(needles[lab]), "value_in_stderr": err_t.count(needles[lab]),
                                "stderr_first_line": red(err_t.splitlines()[0]) if err_t.strip() else ""})
    S["refusals"] = refuse_rows
    write("refusals.json", json.dumps(refuse_rows, indent=1))
    sl = open(os.path.join(W, "out", "secret-list-local.json")).read()
    S["secret_list_names"] = sorted(set(re.findall(r'"name": *"([^"]+)"', sl)))
    full = []
    for mode in ("remote", "local"):
        for n in (1, 3, 6):
            o = os.path.join(W, "out", f"refuse-{mode}-{n}")
            full.append(f"== {mode} case {n} exit {open(o + '.code').read().strip()}\n{red(open(o + '.err', errors='replace').read())}")
    write("refusal-messages.txt", "\n".join(full))
    helps = {}
    for f in sorted(glob.glob(os.path.join(W, "out", "help-secret*.txt"))) + [os.path.join(W, "out", "rotate-attempt.txt")]:
        t = open(f).read()
        helps[os.path.basename(f)] = t
        write(os.path.basename(f), t)
    opts = {}
    for name, t in helps.items():
        o = []
        in_opts = False
        for line in t.splitlines():
            if line.startswith("Options:"):
                in_opts = True
                continue
            if in_opts and line.strip().startswith("-"):
                head = re.split(r"\s{2,}", line.strip())[0]
                o.append({"option": head, "takes_a_value": bool(re.search(r"<[A-Z_]+>", head))})
            elif in_opts and line.strip() == "":
                in_opts = False
        opts[name] = o
    S["help_options"] = opts

# ───────────────────────── SDK ─────────────────────────
try:
    rep = json.load(open(os.path.join(W, "out", "sdk-report.json")))
    hits_line = collections.Counter()
    hits_head = collections.Counter()
    hits_body = collections.Counter()
    for r in rep["requests"]:
        hits_line.update(r["hits"]["line"])
        hits_head.update(r["hits"]["headers"])
        hits_body.update(r["hits"]["body"])
    S["sdk"] = {"python": rep["python"], "sdk_path": rep["sdk_path"], "requests_sent": rep["requests_sent"],
                "requests": [f"{r['method']} {red(r['target'])}  headers={','.join(r['header_names'])}  body_bytes={r['body_bytes']}" for r in rep["requests"]],
                "results": rep["results"], "final_versions": rep["final_versions"],
                "value_occurrences_in_request_lines": sum(hits_line.values()), "in_headers": sum(hits_head.values()),
                "in_bodies": sum(hits_body.values()), "bodies_with_a_value": sum(1 for r in rep["requests"] if r["hits"]["body"]),
                "request_lines_with_a_value": [f"{r['method']} {red(r['target'])}" for r in rep["requests"] if r["hits"]["line"]]}
    write("sdk-requests.txt", "\n".join(S["sdk"]["requests"]) + "\n" + json.dumps({k: v for k, v in S["sdk"].items() if k != "requests"}, indent=1) + "\n")
except FileNotFoundError:
    S["sdk"] = None

# ───────────────────────── shell history ─────────────────────────
if G == "main":
    S["history"] = {}
    for mode in ("remote", "local"):
        j = json.load(open(os.path.join(W, "out", f"history-{mode}.json")))
        S["history"][mode] = j
    write("history.json", json.dumps(S["history"], indent=1))

# ───────────────────────── logs of the machines ─────────────────────────
S["logs"] = {}
audit = collections.Counter()
daemon_lines = []
for f in sorted(glob.glob(os.path.join(W, "logs", "*.txt"))):
    data = open(f, errors="replace").read()
    S["logs"][os.path.basename(f)] = {"bytes": len(data), "lines": data.count("\n"), "value_occurrences": count(data, LABELS)}
    if f.endswith(tuple(f"journal-m{n}.txt" for n in range(1, 5))):
        for line in data.splitlines():
            if "audit action=" in line and "secret" in line:
                audit[re.sub(r'.*audit action="([^"]+)" subject="([^"]+)".*outcome="([^"]+)".*', r"\1 \2 \3", line)] += 1
            if "sec022" in line and "audit action=" not in line:
                daemon_lines.append(os.path.basename(f) + ": " + red(line)[:260])
S["logs"]["audit_secret_lines"] = dict(sorted(audit.items()))
S["logs"]["other_journal_lines_naming_sec022"] = len(daemon_lines)
write("daemon-log-lines.txt", "\n".join(daemon_lines[:60]) + "\n")
write("audit-secret-lines.txt", "\n".join(f"{n:3d}  {k}" for k, n in sorted(audit.items())) + "\n")
S["socket_mode"] = open(os.path.join(W, "out", "socket-mode.txt")).read().strip() if G == "main" else None
S["plain_http"] = open(os.path.join(W, "out", "plain-http.txt")).read().strip() if G == "main" else None

# ───────────────────────── guard: no value in what may be committed ─────────────────────────
stray = list(GUARD)
for f in glob.glob(os.path.join(ASSETS, "*")):
    t = open(f, errors="replace").read()
    stray += [(os.path.basename(f), "64 hex characters left") for x in re.findall(r"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])", t)]
S["asset_guard_values_or_64hex_in_assets"] = stray
# ───────────────────────── verdict lines ─────────────────────────
S["product_values_in_any_process_list_or_exec"] = {"sampler_pids_cmdline_or_environ": sum(len(sampler_hits.get(x, {}).get("cmdline", ())) + len(sampler_hits.get(x, {}).get("environ", ())) for x in PRODUCT),
                                                     "exec_trace_calls": sum(S["exec_trace"]["per_value"].get(x, {}).get("argv", 0) + S["exec_trace"]["per_value"].get(x, {}).get("envp", 0) for x in PRODUCT),
                                                     "strace_occurrences": sum(sum(v for k, v in S["strace"][p]["value_occurrences"].items() if k in PRODUCT) for p in S["strace"])}
with open(os.path.join(W, "summary.json"), "w") as f:
    json.dump(S, f, indent=1, default=lambda o: sorted(o) if isinstance(o, set) else str(o))
write("summary.json", json.dumps(S, indent=1, default=lambda o: sorted(o) if isinstance(o, set) else str(o)))
print(json.dumps(S, indent=1, default=lambda o: sorted(o) if isinstance(o, set) else str(o))[:20000])
