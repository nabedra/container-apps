#!/usr/bin/env python3
"""The isolated reference setup of SEC-015: two plain containers on a new Docker network, no daemon, no rules.

The listener container binds UDP 7400, 51820 and 40007 with ``listener.py`` (the ports of the real listeners, here
only test sockets). The sender container runs ``pod.py send`` with the same batches the cluster run uses: 5 small
datagrams and one of 3000 bytes per port, each with a marker unique for its port and size. The same capture fixture
(``capture.py``, tcpdump in the network namespace) runs in both containers. The reference passes when, for every
port and size, the listener's own log and the capture in the listener's namespace both show the marker, and the
capture in the sender's namespace shows it leaving.

Usage: reference.py OUT_DIR   (LIVE_PREFIX names the containers and the network; needs sudo for nsenter)
Writes OUT_DIR/reference.json and OUT_DIR/reference.log; exit status 1 when the fixture misses a marker.
"""
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import capture  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
PREFIX = os.environ.get("LIVE_PREFIX", "nca-bl-sec015")
NET = f"{PREFIX}-ref"
LST, SND = f"{PREFIX}-ref-listener", f"{PREFIX}-ref-sender"
PORTS = {"swim": 7400, "wg": 51820, "ctl": 40007}
IMAGE = "python:3.11-alpine"
LINES = []


def say(text):
    LINES.append(text)
    print(text, flush=True)


def sh(*cmd, input=None, check=True):
    r = subprocess.run(list(cmd), input=input, capture_output=True, text=True, timeout=120)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(cmd)}: {r.stderr.strip()[:300]}")
    return r.stdout


def cleanup():
    sh("docker", "rm", "-f", LST, SND, check=False)
    sh("docker", "network", "rm", NET, check=False)


def main():
    os.makedirs(OUT, exist_ok=True)
    work = os.path.join(OUT, "ref")
    os.makedirs(work, exist_ok=True)
    os.chmod(work, 0o777)
    for f in ("pod.py", "listener.py"):
        sh("cp", os.path.join(HERE, f), work)
    cleanup()
    sh("docker", "network", "create", NET)
    subnet = sh("docker", "network", "inspect", "-f", "{{range .IPAM.Config}}{{.Subnet}}{{end}}", NET).strip()
    for name in (LST, SND):
        sh("docker", "run", "-d", "--name", name, "--network", NET, "-v", f"{work}:/t", IMAGE, "sleep", "3600")
    ip = {n: sh("docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", n).strip()
          for n in (LST, SND)}
    pid = {n: int(sh("docker", "inspect", "-f", "{{.State.Pid}}", n).strip()) for n in (LST, SND)}
    say(f"reference network {NET} {subnet}: listener {ip[LST]}, sender {ip[SND]}")
    rules = {n: sh("sudo", "-n", "nsenter", "-t", str(pid[n]), "-n", "nft", "list", "ruleset", check=False).strip()
             for n in (LST, SND)}
    say(f"nft ruleset in the two namespaces: {json.dumps(rules)} (empty means no rules)")
    log = os.path.join(work, "listener.jsonl")
    open(log, "w").close()
    os.chmod(log, 0o666)
    for p in PORTS.values():
        sh("docker", "exec", "-d", LST, "python", "/t/listener.py", str(p), f"/t/l{p}.jsonl")
    time.sleep(1.5)
    caps = {k: capture.Capture(pid[n], os.path.join(OUT, f"ref-cap-{k}.pcap")) for k, n in (("listener", LST), ("sender", SND))}
    for c in caps.values():
        c.start()
    time.sleep(1)
    items = []
    for name, p in PORTS.items():
        items.append({"dst": ip[LST], "port": p, "count": 5, "size": 0, "gap": 0.15, "marker": f"SEC015|ref|S1|D2|host|{p}|std"})
    for name, p in PORTS.items():
        items.append({"dst": ip[LST], "port": p, "count": 1, "size": 3000, "gap": 0.05, "marker": f"SEC015|ref|S1|D2|host|{p}|big"})
    sent = [json.loads(x) for x in sh("docker", "exec", "-i", SND, "python", "/t/pod.py", "send",
                                      input=json.dumps(items)).splitlines() if x.startswith("{")]
    time.sleep(2)
    names = {n: capture.netns_ifnames(pid[n]) for n in (LST, SND)}
    stderr = {k: caps[k].stop() for k, n in (("listener", LST), ("sender", SND))}
    cap = {k: capture.read(caps[k].path, names[n]) for k, n in (("listener", LST), ("sender", SND))}
    results, ok_all = [], True
    for it in items:
        base = it["marker"]
        expect = it["count"]
        port = it["port"]
        got = []
        for line in open(os.path.join(work, f"l{port}.jsonl")):
            if line.strip():
                row = json.loads(line)
                if row["marker"] and row["marker"].rsplit("|", 1)[0] == base:
                    got.append(row)
        seen = {k: [h for h in cap[k]["hits"] if h["marker"].rsplit("|", 1)[0] == base and h["proto"] == 17 and h["off"] == 0]
                for k in cap}
        row = {"marker": base, "port": port, "sent": expect, "listener_received": len(got),
               "listener_capture": len(seen["listener"]),
               "listener_capture_fragments": sum(1 + h["more_fragments"] for h in seen["listener"]),
               "sender_capture": len(seen["sender"]),
               "sender_capture_dir": sorted({f"{h['if']}:{h['dir']}" for h in seen["sender"]}),
               "listener_capture_dir": sorted({f"{h['if']}:{h['dir']}" for h in seen["listener"]})}
        row["ok"] = (row["listener_received"] == expect and row["listener_capture"] >= expect
                     and row["sender_capture"] >= expect)
        ok_all &= row["ok"]
        results.append(row)
        say(f"{base}: sent {expect}, listener log {row['listener_received']}, capture at listener {row['listener_capture']} "
            f"({row['listener_capture_fragments']} packets), capture at sender {row['sender_capture']} "
            f"{'ok' if row['ok'] else 'MISSED'}")
    json.dump({"network": NET, "subnet": subnet, "ip": ip, "nft": rules, "sent": sent, "results": results,
               "tcpdump_stderr": stderr, "packets": {k: cap[k]["packets_total"] for k in cap}, "ok": ok_all},
              open(os.path.join(OUT, "reference.json"), "w"), indent=1, sort_keys=True)
    say(f"REFERENCE {'DETECTS every marker' if ok_all else 'MISSES a marker'}")
    open(os.path.join(OUT, "reference.log"), "w").write("\n".join(LINES) + "\n")
    return 0 if ok_all else 1


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    finally:
        cleanup()
    sys.exit(code)
