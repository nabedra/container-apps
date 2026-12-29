"""How often two machines have no WireGuard session for some seconds when an app starts, on two versions of NCA. No record.

    python3 overlay.py NEW OLD OUT         four blocks, about 28 minutes
    python3 overlay.py NEW OLD OUT --read  only reads a finished OUT again

The versions take turns in blocks, each block on a new cluster of 3 machines, m1 and m2 ingress. For each start nothing
runs and m1 and m2 are no WireGuard peers. Then an app without a rollout is deployed, and from the moment that its
deployment is ready a visitor asks m2 for it, one new request every 0.1 s, until 5 in a row were answered with 200. Then
the app is deleted. Three kinds of starts are mixed evenly in each block:

  one    one pod, which comes to m1, so the answer has to cross the overlay
  four   four pods, on all machines, as where the fault was seen first
  held   one pod, and m1 drops each handshake message for 4.5 s from the deploy on: a gap made by hand, to see what a
         visitor gets in one. It is in no rate.

A start has a gap when the handshake of m1 and m2 was over only more than 1 s after both had sent their first message, by
the messages that m2 saw. A machine sends its first message when it gets the other one as a peer. Since the run of
2026-12-29 it also has one when both answered the other's first message, for then neither has a session, and the app can be
gone before WireGuard tries again. The rule for the comparison, set before the run: a difference is one when Fisher's exact
test, two-sided, gives p < 0.05.

OUT/table.tsv has a line for each start, OUT/requests.tsv one for each request, OUT/blocks.tsv the load.
"""
import argparse
import concurrent.futures
import http.client
import math
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
from harness import Cluster, done, run, say, until, with_parent  # noqa: E402

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("new")
parser.add_argument("old")
parser.add_argument("out", type=Path)
parser.add_argument("--blocks", type=int, default=4)
for kind, number in (("one", 50), ("four", 30), ("held", 2)):
    parser.add_argument(f"--{kind}", type=int, default=number, help="starts of this kind in a block")
parser.add_argument("--read", action="store_true")
options = parser.parse_args()

HOST, ASKED = "m1", "m2"
KIND = {148: "first message", 92: "answer", 64: "cookie"}
STARTS = ("block", "version", "start", "kind", "deployed", "load", "pod on", "ready after s")
DROP = """add table inet overlay_check
add chain inet overlay_check in { type filter hook input priority -10; }
add rule inet overlay_check in udp dport 51820 @th,64,8 < 4 drop"""
REQUESTS = ("block", "version", "start", "s after ready", "took s", "status", "why")


def busy():
    """The load, the compilers and the machine containers of others."""
    names = run("docker", "ps", "--format", "{{.Names}}").stdout.split()
    others = [n for n in names if not n.startswith(("nca-overlay-", "nabedra-", "buildx_"))]
    return os.getloadavg()[0], int(run("pgrep", "-cx", "cargo|rustc").stdout or 0), len(others)


def kinds():
    """The kinds of a block's starts, each spread evenly over it."""
    wanted = {k: getattr(options, k) for k in ("one", "four", "held")}
    return [k for _, k in sorted(((i + 0.5) / n, k) for k, n in wanted.items() for i in range(n))]


def ask(address, host, ready):
    begin = time.time()
    connection = http.client.HTTPConnection(address, 80, timeout=20)
    try:
        connection.request("GET", "/", headers={"Host": host, "Connection": "close"})
        answer = connection.getresponse()
        body = answer.read()
        status, why = answer.status, "" if answer.status == 200 else body[:80].decode(errors="replace").replace("\n", " ")
    except OSError as error:
        status, why = 0, type(error).__name__
    finally:
        connection.close()
    return round(begin - ready, 3), round(time.time() - begin, 3), status, why


def visitor(address, host, ready):
    """A request every 0.1 s, whatever became of the others, until 5 in a row were answered with 200."""
    with concurrent.futures.ThreadPoolExecutor(250) as pool:
        asked = []
        while time.time() - ready < 25:
            asked.append(pool.submit(ask, address, host, ready))
            time.sleep(max(0, ready + len(asked) * 0.1 - time.time()))
            if len(asked) >= 5 and all(a.done() and a.result()[2] == 200 for a in asked[-5:]):
                break
        return [a.result() for a in asked]


def block(number, version, binary, starts, requests):
    load, compilers, others = busy()
    began = time.time()
    say(f"── block {number}, {version}: load {load:.2f}, {compilers} compilers, {others} containers of others")
    with Cluster("overlay", binary, options.out / f"block{number}") as cluster:
        capture = open(options.out / f"block{number}" / "handshakes.txt", "w")
        subprocess.Popen(["docker", "exec", f"{cluster.prefix}-{ASKED}", "tcpdump", "-l", "-tt", "-n", "-i", "eth0",
                          f"host {cluster.ip(HOST)} and udp port 51820 and udp[8] < 4"], stdout=capture,
                         stderr=subprocess.DEVNULL, preexec_fn=with_parent)

        def peers():
            return "".join(r.stdout + r.stderr for r in cluster.each(lambda m: cluster.on(m, "wg", "show", "nca-wg", "peers"), [HOST, ASKED]).values())

        leader, highest = cluster.leader(), load
        for n, kind in enumerate(kinds(), 1):
            if not until("no app and no peers", 60, lambda: not peers() and not cluster.containers(), 0.05):
                raise RuntimeError("m1 and m2 stay peers without an app")
            name, now = f"o{number}x{n}", os.getloadavg()[0]
            highest = max(highest, now)
            if kind == "held":
                done("docker", "exec", "-i", f"{cluster.prefix}-{HOST}", "nft", "-f", "-", input=DROP)
                threading.Timer(4.5, cluster.on, (HOST, "nft", "delete", "table", "inet", "overlay_check")).start()
            deployment = cluster.deploy(name, image="1", host=f"{name}.test", scale=4 if kind == "four" else 1)
            path = f"/v3/deployments/{deployment['id']}"
            state = until(f"{name} is ready", 60, lambda: next((s for s in [cluster.get(path)["state"]] if s in ("ready", "failed")), None), 0.02)
            ready = time.time()
            if state != "ready":
                raise RuntimeError(f"{name} is {state}")
            got = visitor(cluster.ip(ASKED), f"{name}.test", ready)
            on = ",".join(c["machine"] for c in cluster.containers(name))
            cluster.call("DELETE", f"/v3/apps/{name}")
            starts.write("\t".join(map(str, (number, version, n, kind, f"{deployment['at']:.3f}", f"{now:.2f}", on, round(ready - deployment["at"], 2)))) + "\n")
            for one in got:
                requests.write("\t".join(map(str, (number, version, n, *one))) + "\n")
        end = busy()
    with open(options.out / "blocks.tsv", "a") as file:
        file.write(f"{number}\t{version}\t{time.strftime('%H:%M:%S', time.gmtime(began))}\t{time.time() - began:.0f}\t{leader}\t"
                   f"{load:.2f}\t{highest:.2f}\t{compilers}\t{end[1]}\t{others}\t{end[2]}\n")


def rows(name):
    lines = (options.out / name).read_text().rstrip("\n").split("\n")
    return [dict(zip(lines[0].split("\t"), line.split("\t"))) for line in lines[1:]]


def fisher(a, n, b, m):
    """Two-sided p of a of n against b of m."""
    total = math.comb(n + m, a + b)
    chance = [math.comb(n, k) * math.comb(m, a + b - k) / total for k in range(max(0, a + b - m), min(n, a + b) + 1)]
    here = math.comb(n, a) * math.comb(m, b) / total
    return min(1, sum(p for p in chance if p <= here * (1 + 1e-9)))


def interval(a, n):
    """95%, Wilson."""
    z, p = 1.96, a / n
    middle, half = (p + z * z / 2 / n) / (1 + z * z / n), z * math.sqrt(p * (1 - p) / n + z * z / 4 / n / n) / (1 + z * z / n)
    return f"{100 * max(0, middle - half):.1f} to {100 * (middle + half):.1f}%"


def middle(values):
    return sorted(values)[len(values) // 2] if values else None


def read():
    starts, requests, messages = rows("starts.tsv"), rows("requests.tsv"), {}
    for number in {s["block"] for s in starts}:
        found = re.findall(r"^([\d.]+) IP [\d.]+\.1(\d)\.51820 > [\d.]+\.1\d\.51820: UDP, length (\d+)",
                           (options.out / f"block{number}" / "handshakes.txt").read_text(), re.M)
        messages[number] = [(float(t), f"m{who}", KIND.get(int(size), size)) for t, who, size in found]
    asked = {}
    for r in requests:
        asked.setdefault((r["block"], r["start"]), []).append(r)
    lines, crossed, all_of = ["\t".join((*STARTS, "ms between first messages", "session after both s", "requests", "not 200", "200 after s", "slowest s"))], [], {}
    for index, s in enumerate(starts):
        after = [float(x["deployed"]) for x in starts[index + 1:] if x["block"] == s["block"]][:1] or [float("inf")]
        group = [x for x in messages[s["block"]] if float(s["deployed"]) <= x[0] < after[0]]
        first = {m: next((t for t, who, kind in group if who == m and kind == KIND[148]), None) for m in (HOST, ASKED)}
        s["apart"] = abs(first[HOST] - first[ASKED]) * 1000 if all(first.values()) else None
        both = max((t for t in first.values() if t), default=None)
        last = [x for x in group if x[0] > group[-1][0] - 1]  # the last try: answered by both, it is no session either
        over = group and group[-1][2] == KIND[92] and len({who for _, who, kind in last if kind == KIND[92]}) == 1
        s["session"] = max(0, group[-1][0] - both) if over else None
        s["before"] = not group or group[-1][0] - both <= 1  # the app was gone before a second try
        mine = asked[s["block"], s["start"]]
        s["asked"], s["bad"] = mine, [r for r in mine if r["status"] != "200"]
        s["answered"] = min((round(float(r["s after ready"]) + float(r["took s"]), 3) for r in mine if r["status"] == "200"), default=None)
        s["slowest"] = max(float(r["took s"]) for r in mine)
        lines.append("\t".join([*(s[k] for k in STARTS), "-" if s["apart"] is None else f"{s['apart']:.1f}",
                                "-" if s["session"] is None else f"{s['session']:.3f}", str(len(mine)), str(len(s["bad"])),
                                "-" if s["answered"] is None else f"{s['answered']:.2f}", f"{s['slowest']:.2f}"]))
        if s["session"] is None or s["session"] > 1:
            crossed.append(f"block {s['block']}, {s['version']}, start {s['start']}, {s['kind']}: " + ", ".join(
                f"+{(t - group[0][0]) * 1000:.1f} ms {who} {kind}" for t, who, kind in group))
        all_of.setdefault((s["kind"], s["version"]), []).append(s)
    (options.out / "table.tsv").write_text("\n".join(lines) + "\n")
    (options.out / "gaps.txt").write_text("\n".join(crossed) + "\n")
    counts = {}
    for (kind, version), mine in sorted(all_of.items(), key=lambda x: (("one", "four", "held").index(x[0][0]), x[0][1])):
        gaps = [s for s in mine if s["session"] is None or s["session"] > 1]
        fine = [s for s in mine if s not in gaps]
        counts.setdefault(kind, []).append((len(gaps), len(mine)))
        print(f"\n{kind}, {version}: a gap in {len(gaps)} of {len(mine)} starts, {100 * len(gaps) / len(mine):.1f}% (95%: {interval(len(gaps), len(mine))})")
        print(f"  by the rule set before the run, without those whose app was gone before a second try: {sum(not s['before'] for s in gaps)}")
        print("  by block:", {b: f"{sum(s['block'] == b for s in gaps)} of {sum(s['block'] == b for s in mine)}" for b in sorted({s["block"] for s in mine})})
        print("  the pod was on", {m: sum(s["pod on"] == m for s in mine) for m in sorted({s["pod on"] for s in mine})})
        print("  session after s, with a gap:", [round(s["session"], 2) if s["session"] else None for s in gaps], "else at most", max((round(s["session"], 3) for s in fine), default=None))
        spread = [s["apart"] for s in mine if s["apart"] is not None]
        print(f"  ms between the first messages: median {middle(spread):.1f}, below 2 ms {sum(x < 2 for x in spread)} of {len(spread)}, with a gap {[round(s['apart'], 1) for s in gaps if s['apart'] is not None]}")
        for what, some in (("with a gap", gaps), ("without", fine)):
            of = [r for s in some for r in s["asked"]]
            states = {k: sum(r["status"] == k for r in of) for k in sorted({r["status"] for r in of})}
            print(f"  visitors {what}: {len(of)} requests, by status {states}; starts with a failed one {sum(bool(s['bad']) for s in some)} of {len(some)}; "
                  f"first 200 after s: median {middle([s['answered'] for s in some if s['answered'] is not None])}, latest {max((s['answered'] for s in some if s['answered'] is not None), default=None)}; "
                  f"slowest request {max((s['slowest'] for s in some), default=None)} s; {sum(float(r['took s']) > 0.9 for r in of)} over 0.9 s")
            for s in some if what == "with a gap" else []:
                print(f"    block {s['block']} start {s['start']}: ready after {s['ready after s']} s, session {'after %.2f s' % s['session'] if s['session'] else 'not while the app was there'}, {len(s['asked'])} asked, {len(s['bad'])} not 200, {sum(float(r['took s']) > 0.9 for r in s['asked'])} over 0.9 s, first 200 after {s['answered']} s")
    for kind in ("one", "four"):
        if len(counts.get(kind, [])) == 2:
            print(f"\n{kind}: Fisher's exact test, two-sided: p = {fisher(*counts[kind][0], *counts[kind][1]):.3f}")
            near = [(sum(s["apart"] is not None and s["apart"] < 2 for s in mine), len(mine)) for (k, _), mine in sorted(all_of.items()) if k == kind]
            print(f"{kind}: first messages below 2 ms apart, looked at only after the run: {near}, p = {fisher(*near[0], *near[1]):.3f}")


if not options.read:
    options.out.mkdir(parents=True)
    (options.out / "blocks.tsv").write_text("block\tversion\tbegan UTC\tseconds\tleader\tload before\thighest load\tcompilers before\tafter\tcontainers of others before\tafter\n")
    with open(options.out / "starts.tsv", "w", buffering=1) as starts, open(options.out / "requests.tsv", "w", buffering=1) as requests:
        starts.write("\t".join(STARTS) + "\n")
        requests.write("\t".join(REQUESTS) + "\n")
        for number in range(1, options.blocks + 1):
            binary = options.new if number % 2 else options.old
            block(number, run(binary, "--version").stdout.split()[-1], binary, starts, requests)
read()
