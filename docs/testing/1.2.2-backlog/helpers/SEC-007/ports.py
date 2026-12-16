#!/usr/bin/env python3
"""SEC-007: "No other TCP port serves either API in plaintext".

For each machine: every TCP listener inside the machine (ss -ltnp) is probed with a plain HTTP
request for an admin route (/v3/machines) and a peer route (/peer/v1/ping) on each address it is
reachable at; then a connect scan of TCP 1-65535 on the advertise address from the host.
Expectation, fixed before the run: no listener other than 7400 answers either route with an API
response (a 2xx, or the API's error body with a "code" member); anything that answers is listed and read by hand
(the ingress proxy's local admin endpoint and DNS are not the API); every port reachable from
outside is a listener inside.
"""
import argparse
import asyncio
import os
import re
import subprocess
import sys

SELF = os.path.dirname(os.path.abspath(__file__))


def sh(*cmd, inp=None):
    p = subprocess.run(cmd, input=inp, capture_output=True, text=True, errors="replace", timeout=300)
    return p.stdout + p.stderr


async def scan(ip):
    sem = asyncio.Semaphore(400)
    openp = []

    async def one(port):
        async with sem:
            try:
                r, w = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout=3)
                w.close()
                openp.append(port)
            except Exception:
                pass

    await asyncio.gather(*(one(p) for p in range(1, 65536)))
    return sorted(openp)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prefix", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--target", action="append", required=True, help="name:ip")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    tsv = open(os.path.join(a.out, "results.tsv"), "a")
    rows = []

    def res(name, check, ok, detail):
        line = f"{'PASS' if ok else 'FAIL'}\t{name}\t-\t{check}\t{detail}"
        print(line, flush=True)
        tsv.write(line + "\n")
        tsv.flush()
        rows.append(ok)

    for t in a.target:
        name, ip = t.split(":")
        ctr = f"{a.prefix}-{name}"
        with open(os.path.join(SELF, "listeners.sh")) as script:
            text = sh("docker", "exec", "-i", ctr, "bash", "-s", "--", ip, inp=script.read())
        with open(os.path.join(a.out, f"listeners-{name}.txt"), "w") as f:
            f.write(text)
        listeners = re.findall(r"^LISTEN\s+\d+\s+\d+\s+(\S+):(\d+)\s", text, re.M)
        ports = sorted({int(p) for _, p in listeners})
        probes = re.findall(r"^PROBE (\S+):(\d+) (\S+) bytes=(\d+) first=\[(.*?)\] all=\[(.*)\]$", text, re.M)
        api, answered, silent = [], [], 0
        for host, port, path, n, first, whole in probes:
            if int(n) == 0:
                silent += 1
                continue
            entry = f"{host}:{port}{path} -> {whole}"
            answered.append(entry)
            status = re.match(r"HTTP/\S+ (\d+)", first)
            # An answer of the API is a 2xx, or the API's own error body (it carries a "code").
            if (status and status.group(1).startswith("2")) or '"code"' in whole:
                api.append(entry)
        # whole responses of the ones that answered, for the reader
        res(name, "listeners_probe", not api,
            f"{len(listeners)} listeners on ports {ports}; {len(probes)} probes (2 routes per address), {silent} got no byte; "
            f"answers: {answered or 'none'}; API-looking answers: {api or 'none'}")
        openp = asyncio.run(scan(ip))
        res(name, "external_scan", set(openp) <= set(ports), f"TCP 1-65535 on {ip}: open {openp}; listeners inside {ports}")
    print(f"SUMMARY ports {a.label}: {sum(rows)} pass, {len(rows) - sum(rows)} fail")
    return 0 if all(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
