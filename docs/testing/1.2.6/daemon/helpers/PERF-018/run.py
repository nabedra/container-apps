"""PERF-018: the cluster's ingress against the same proxy image alone on that machine."""
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "shared-older"), str(HERE.parents[3] / "1.2.5/daemon/helpers/shared")]
import lines  # noqa: E402
from clients import Direct, app, deploy, wait_ready  # noqa: E402

PREFIX, SUBNET = os.environ["FIX_PREFIX"], os.environ["FIX_SUBNET"]
OUT, OHA = Path(sys.argv[1]), sys.argv[2]
INGRESS = f"{SUBNET}.11"


def on(machine, *args, check=True, text=None):
    return subprocess.run(["docker", "exec", "-i", f"{PREFIX}-{machine}", *args], input=text or "",
                          capture_output=True, text=True, timeout=300, check=check).stdout


def client(*args, timeout=120):
    return subprocess.run(["docker", "run", "--rm", "--network", f"{PREFIX}-net", "--cpus", "4",
                           "--ulimit", "nofile=65536:65536", "-v", f"{OHA}:/oha:ro", "python:3.11-slim-bookworm", *args],
                          capture_output=True, text=True, timeout=timeout, check=True).stdout


def oha(seconds, *extra):
    return json.loads(client("/oha", "--no-tui", "--output-format", "json", "-z", f"{seconds}s", "-c", "64", "--host", "perf.test", *extra,
                             f"http://{INGRESS}/"))


def pods():
    found = []
    for m in ("m1", "m2", "m3"):
        for row in on(m, "docker", "ps", "--filter", "label=nca.alloc", "--format",
                      '{{.ID}}|{{.Label "nca.alloc"}}|{{.Label "nca.ip"}}').split():
            cid, alloc, ip = row.split("|")
            if alloc.split("/")[0] == "perf":
                found.append((m, cid, ip))
    return found


def sent_bytes(found):
    return [int(on(m, "docker", "exec", cid, "cat", "/sys/class/net/eth0/statistics/tx_bytes")) for m, cid, _ in found]


def mode(name, found):
    result = {"max": [], "fixed": [], "shares": [], "bad": []}
    oha(10)
    for kind, extra in (("max", ()), ("fixed", ("-q", "2000", "--latency-correction"))):
        for n in range(1, 6):
            before = sent_bytes(found)
            run = oha(30, *extra)
            delta = [b - a for a, b in zip(before, sent_bytes(found))]
            share = min(delta) / max(sum(delta), 1)
            (OUT / f"oha-{name}-{kind}-{n}.json").write_text(json.dumps(run))
            codes, errors = run["statusCodeDistribution"], run.get("errorDistribution", {})
            rps, p99 = run["summary"]["requestsPerSec"], run["latencyPercentiles"]["p99"] * 1000
            result[kind].append((rps, p99))
            result["shares"].append(share)
            bad = sum(v for k, v in codes.items() if k != "200") + sum(v for k, v in errors.items() if "deadline" not in k)
            result["bad"].append(bad)
            print(f"{name} {kind} #{n}: {rps:.0f} rps, p99 {p99:.3f} ms, answers {codes}, errors {errors}, "
                  f"smaller share {share:.3f}, load {os.getloadavg()[0]:.1f}", flush=True)
    return result


def middle(rows, index):
    values = [r[index] for r in rows]
    return statistics.median(values), min(values), max(values)


direct = Direct.from_env()
answer = direct.request("POST", "/v3/deploy", deploy(app(
    "perf", scale=2, domain="perf.test", requires={"pods": "yes"}, max_cpu=4, reserved_memory="64Mi",
    max_memory="512Mi",
    command=["sh", "-c", "{ echo ok; head -c 2000 /dev/zero | tr '\\0' x; } | head -c 1024 >/tmp/index.html; "
                         "exec httpd -f -p 8080 -h /tmp"])))
if answer["status"] >= 300:
    lines.line("NOT OBSERVED", "the app", f"deploy answered {answer['status']}")
    lines.end()
wait_ready(direct.request, answer["json"]["id"], 180)
time.sleep(10)
found = pods()
listed = direct.json("GET", "/v3/apps/perf/pods")["items"]
size = int(client("python3", "-c", "import urllib.request as u;"
                  f"print(len(u.urlopen(u.Request('http://{INGRESS}/',headers={{'Host':'perf.test'}}),timeout=10).read()))"))
lines.check(sorted(m for m, _, _ in found) == ["m2", "m3"] and len(listed) == 2 and size == 1024,
            "2 pods of scale=2 on the other two machines serve a 1 KiB body", f"{[m for m, _, _ in found]}, {size} bytes")
cluster = mode("cluster", found)

proxy = on("m1", "docker", "ps", "--filter", "name=^nca-caddy$", "--format", "{{.Image}}").strip()
if not proxy:
    print("NOTE CANDIDATE READING (1.2.6): no proxy image exists; compared with caddy:2.11.3 alone", flush=True)
image = proxy or "caddy:2.11.3"
digest = on("m1", "docker", "image", "inspect", "-f", "{{.Id}}", image).strip()
print(f"proxy image {image} {digest}")
on("m1", "systemctl", "stop", "nca")
on("m1", "sh", "-c", "systemctl stop 'nca-ingress*' 2>/dev/null; docker rm -f nca-caddy nca-caddy-dns 2>/dev/null; true")
config = "{\n\tadmin off\n\tauto_https off\n}\n:80 {\n\treverse_proxy " + " ".join(f"{ip}:8080" for _, _, ip in found) + "\n}\n"
(OUT / "Caddyfile").write_text(config)
on("m1", "sh", "-c", "cat >/root/Caddyfile", text=config)
on("m1", "docker", "run", "-d", "--name", "alone", "--network", "host", "-v", "/root/Caddyfile:/etc/caddy/Caddyfile:ro",
   image, "caddy", "run", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile")
time.sleep(5)
alone = mode("alone", found)

share = min(cluster["shares"] + alone["shares"])
lines.check(share >= 0.4, "precondition: each instance serves 40% or more of every run (by bytes sent)",
            f"smallest share {share:.3f}; answers not 200 and errors: cluster {sum(cluster['bad'])}, alone {sum(alone['bad'])}")
rate, low, high = middle(cluster["max"], 0)
lines.check(rate >= 5000, "at least 5,000 requests per second with 64 connections",
            f"median {rate:.0f} (min {low:.0f}, max {high:.0f})")
p99, low, high = middle(cluster["fixed"], 1)
lines.check(p99 <= 10, "p99 at 2,000 requests per second at most 10 ms", f"median {p99:.3f} ms (min {low:.3f}, max {high:.3f})")
other = middle(alone["max"], 0)[0]
lines.check(rate >= 0.95 * other, "rate at least 0.95 times the proxy alone's",
            f"{rate:.0f} against {other:.0f}, {rate / other:.3f}")
slow = middle(alone["fixed"], 1)[0]
lines.check(p99 <= 1.1 * slow, "p99 at most 1.1 times the proxy alone's", f"{p99:.3f} against {slow:.3f} ms, {p99 / slow:.3f}")
lines.end()
