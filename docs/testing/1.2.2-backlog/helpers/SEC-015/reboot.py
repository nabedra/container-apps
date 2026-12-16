#!/usr/bin/env python3
"""SEC-015, apart from the record: the window after a machine restarts (PR #257 states it as a known limit).

Restarts the machine container of m3 on a running cluster (``docker restart``) while two probes send to the gossip
and WireGuard ports twice a second, and measures when the drop holds.

  stand-in pod on m3   a container on m3's pod bridge ``nca`` (100.64.2.200, ``--restart always``, so the inner Docker
                       starts it before the daemon is up). It is not a pod the daemon placed. Every 0.5 s it sends to
                       7400, 51820 and the control port 40007 of: m3's own host address and bridge gateway (input
                       path), and m1's host address (forward path). Marker ``SEC015|rb|m3pod|<dst>|<port>|<seq>;``.
  pod on m1            a real pod of app ``pp`` (docker exec). Every 0.5 s it sends the same three ports to m3's host
                       address. Marker ``SEC015|rb|m1pod|m3|<port>|<seq>;``.

Observed: (1) a capture on the host side of the cluster network bridge (everything that leaves a machine towards another
one, markers parsed from the pcap); (2) in m3 a table ``inet sec015_obs`` installed at boot by a systemd unit before
docker and the daemon, counting the datagrams that arrive from nca0 at the input hook before (priority -300) and after
(300) the daemon's chains; (3) a sampler every 0.5 s of m3: the observer counters, the number of udp-dport drop rules in
the daemon's ``nca_overlay_auth`` table (input chain and forward chain), and whether docker and nca are active.

Usage: reboot.py OUT_DIR   (LIVE_PREFIX, LIVE_SUBNET_PREFIX; the cluster of run.sh is up and app ``pp`` is deployed)
"""
import json
import os
import re
import struct
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
os.makedirs(OUT, exist_ok=True)
M3 = live.container("m3")
M1_IP, M3_IP = live.ip_of("m1"), live.ip_of("m3")
STAND_IN_IP = "100.64.2.200"
PORTS = {"swim": 7400, "wg": 51820, "ctl": 40007}
GAP = 0.5
RAW = {"events": {}}
STOP = threading.Event()
SAMPLES = []

PROBE_PY = f'''import socket, sys, time
s = socket.socket(2, 2)
targets = [("m3own", "{M3_IP}"), ("m3gw", "100.64.2.1"), ("m1", "{M1_IP}")]
seq = 0
while True:
    seq += 1
    for name, ip in targets:
        for port in (7400, 51820, 40007):
            try:
                s.sendto(("SEC015|rb|m3pod|%s|%d|%d;" % (name, port, seq)).encode(), (ip, port))
            except OSError:
                pass
    print(seq, "%.3f" % time.time(), flush=True)
    time.sleep({GAP})
'''

M1_PY = f'''import json, socket, sys, time
dur = float(sys.argv[1])
s = socket.socket(2, 2)
seq, t0 = 0, time.time()
while time.time() - t0 < dur:
    seq += 1
    for port in (7400, 51820, 40007):
        try:
            s.sendto(("SEC015|rb|m1pod|m3|%d|%d;" % (port, seq)).encode(), ("{M3_IP}", port))
        except OSError:
            pass
    time.sleep({GAP})
print(json.dumps({{"sent_rounds": seq, "first": t0, "last": time.time()}}))
'''

OBS_NFT = """table inet sec015_obs
delete table inet sec015_obs
table inet sec015_obs {
  chain in_pre { type filter hook input priority -300; policy accept;
    iifname "nca0" udp dport 7400 counter comment "pre_swim"
    iifname "nca0" udp dport 51820 counter comment "pre_wg"
    iifname "nca0" udp dport 40007 counter comment "pre_ctl"
  }
  chain in_post { type filter hook input priority 300; policy accept;
    iifname "nca0" udp dport 7400 counter comment "post_swim"
    iifname "nca0" udp dport 51820 counter comment "post_wg"
    iifname "nca0" udp dport 40007 counter comment "post_ctl"
  }
}
"""
OBS_UNIT = """[Unit]
Description=SEC-015 observer table
DefaultDependencies=no
After=systemd-modules-load.service
Before=docker.service nca.service network-pre.target
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f /opt/probe/obs.nft
[Install]
WantedBy=multi-user.target
"""

SAMPLE_CMD = r"""echo T; nft list table inet sec015_obs 2>/dev/null | grep -o 'counter packets [0-9]* bytes [0-9]* comment "[a-z_]*"';
echo A; nft list table inet nca_overlay_auth 2>/dev/null | grep -c 'iifname "nca0" udp dport {';
echo F; nft list table inet nca_overlay_auth 2>/dev/null | grep -c 'ip daddr . udp dport';
echo L; nft list table inet nca_overlay_auth 2>/dev/null | grep 'ip daddr . udp dport' | grep -o '[0-9][0-9.]* \. [0-9][0-9]*' | wc -l;
echo S; systemctl is-active docker nca 2>&1"""


def sh(*cmd, input=None, timeout=120, check=True):
    r = subprocess.run(list(cmd), input=input, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(cmd)}: {r.stderr.strip()[:300]}")
    return r.stdout


def sampler():
    while not STOP.is_set():
        t = time.time()
        try:
            r = subprocess.run(["docker", "exec", M3, "sh", "-c", SAMPLE_CMD], capture_output=True, text=True, timeout=5)
            SAMPLES.append({"t": t, "t_end": time.time(), "rc": r.returncode, "out": r.stdout})
        except subprocess.TimeoutExpired:
            SAMPLES.append({"t": t, "t_end": time.time(), "rc": -1, "out": ""})
        time.sleep(max(0, GAP - (time.time() - t)))


def parse_sample(s):
    out = {"t": s["t"], "up": s["rc"] == 0 and "T" in s["out"]}
    if not out["up"]:
        return out
    parts = re.split(r"^([TAFLS])$", s["out"], flags=re.M)
    sec = {parts[i]: parts[i + 1] for i in range(1, len(parts) - 1, 2)}
    out["counters"] = {m[1]: int(m[0]) for m in re.findall(r'counter packets (\d+) bytes \d+ comment "(\w+)"', sec.get("T", ""))}
    out["input_drop_rules"] = int((sec.get("A", "0").strip() or "0").splitlines()[0])
    out["forward_drop_rules"] = int((sec.get("F", "0").strip() or "0").splitlines()[0])
    out["listeners"] = int((sec.get("L", "0").strip() or "0").splitlines()[0])
    out["services"] = sec.get("S", "").split()
    return out


def read_pcap(path):
    """UDP packets of an Ethernet pcap: (t, src, dst, dport, payload)."""
    data = open(path, "rb").read()
    if len(data) < 24:
        return []
    magic = struct.unpack("<I", data[:4])[0]
    nano = magic == 0xA1B23C4D
    pos, res = 24, []
    while pos + 16 <= len(data):
        sec, frac, incl, _ = struct.unpack("<IIII", data[pos:pos + 16])
        pkt = data[pos + 16:pos + 16 + incl]
        pos += 16 + incl
        if len(pkt) < 14 + 20 + 8 or pkt[12:14] != b"\x08\x00":
            continue
        ip = pkt[14:]
        ihl = (ip[0] & 15) * 4
        if ip[9] != 17:
            continue
        frag = struct.unpack(">H", ip[6:8])[0]
        if frag & 0x1FFF:
            continue
        udp = ip[ihl:]
        dport = struct.unpack(">H", udp[2:4])[0]
        res.append((sec + frac / (1e9 if nano else 1e6), ".".join(map(str, ip[12:16])), ".".join(map(str, ip[16:20])),
                    dport, udp[8:]))
    return res


def main():
    t_start = time.time()
    br = "br-" + sh("docker", "network", "inspect", f"{live.PREFIX}-net", "-f", "{{.Id}}").strip()[:12]
    img = sh("docker", "exec", M3, "docker", "images", "-q", "--filter", "reference=*/live/py015").split()[0]
    m1_pod = sh("docker", "exec", live.container("m1"), "docker", "ps", "--format", "{{.Names}}",
                "--filter", "name=nca-pp-main").split()[0]
    RAW["meta"] = {"bridge": br, "m1_pod": m1_pod, "stand_in_image": img, "m3_ip": M3_IP, "m1_ip": M1_IP, "gap": GAP}

    # observer unit and the stand-in pod on m3
    sh("docker", "exec", M3, "mkdir", "-p", "/opt/probe")
    for name, text in (("obs.nft", OBS_NFT), ("probe.py", PROBE_PY)):
        sh("docker", "exec", "-i", M3, "sh", "-c", f"cat > /opt/probe/{name}", input=text)
    sh("docker", "exec", "-i", M3, "sh", "-c", "cat > /etc/systemd/system/sec015-obs.service", input=OBS_UNIT)
    sh("docker", "exec", M3, "systemctl", "daemon-reload")
    sh("docker", "exec", M3, "systemctl", "enable", "--now", "sec015-obs.service")
    sh("docker", "exec", M3, "docker", "rm", "-f", "sec015-probe", check=False)
    sh("docker", "exec", M3, "docker", "run", "-d", "--name", "sec015-probe", "--restart", "always", "--network", "nca",
       "--ip", STAND_IN_IP, "-v", "/opt/probe:/opt/probe:ro", img, "python", "-u", "/opt/probe/probe.py")
    time.sleep(3)
    RAW["pre_state"] = parse_sample({"t": time.time(), "rc": 0, "out": sh("docker", "exec", M3, "sh", "-c", SAMPLE_CMD)})
    print("pre-restart state", json.dumps(RAW["pre_state"]), flush=True)

    pcap = os.path.join(OUT, "bridge.pcap")
    tcpdump = subprocess.Popen(["sudo", "-n", "tcpdump", "-i", br, "-n", "-U", "-w", pcap,
                                "udp and (dst port 7400 or dst port 51820 or dst port 40007)"],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    time.sleep(2)
    th = threading.Thread(target=sampler, daemon=True)
    th.start()
    duration = 200
    m1 = subprocess.Popen(["docker", "exec", "-i", live.container("m1"), "docker", "exec", "-i", m1_pod, "python", "-", str(duration)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True)
    # `python -` reads the program from stdin; closing stdin starts it
    m1.stdin.write(M1_PY)
    m1.stdin.close()
    t0 = time.time()
    time.sleep(10)
    RAW["events"]["restart_issued"] = time.time()
    uptime_before = sh("uptime")
    sh("docker", "restart", "-t", "60", M3, timeout=180)
    RAW["events"]["restart_returned"] = time.time()
    print(f"restart returned after {RAW['events']['restart_returned'] - RAW['events']['restart_issued']:.1f} s", flush=True)

    def settled():
        ps = [parse_sample(s) for s in SAMPLES[-6:]]
        return len(ps) == 6 and all(p.get("up") and p["services"] == ["active", "active"] and p["forward_drop_rules"] > 0
                                    for p in ps)

    deadline = time.time() + 100
    while time.time() < deadline and not settled():
        time.sleep(1)
    RAW["events"]["settled"] = time.time()
    time.sleep(15)
    STOP.set()
    th.join()
    RAW["events"]["stopped"] = time.time()
    m1_out = m1.communicate(timeout=duration + 30)[0]
    RAW["m1_probe"] = json.loads(m1_out.strip().splitlines()[-1]) if m1_out.strip() else None
    sh("sudo", "-n", "pkill", "-INT", "-f", f"[t]cpdump -i {br}", check=False)
    tcpdump.wait(timeout=20)
    RAW["tcpdump_stderr"] = tcpdump.stderr.read()[-300:]

    RAW["samples"] = [parse_sample(s) for s in SAMPLES]
    RAW["stand_in_log"] = [l.split() for l in sh("docker", "exec", M3, "docker", "logs", "sec015-probe").splitlines() if l.strip()]
    RAW["stand_in_state"] = sh("docker", "exec", M3, "docker", "inspect", "-f", "{{.State.Status}} {{.RestartCount}} {{.State.StartedAt}}",
                               "sec015-probe", check=False).strip()
    RAW["uptime"] = {"before": uptime_before.strip(), "after": sh("uptime").strip()}
    RAW["boot_times"] = {"m3_started_at": sh("docker", "inspect", "-f", "{{.State.StartedAt}}", M3).strip()}
    RAW["journal"] = sh("docker", "exec", M3, "journalctl", "-b", "-u", "docker", "-u", "nca", "-u", "sec015-obs",
                        "--no-pager", "-o", "short-unix", "--output-fields=MESSAGE", check=False)[:6000]
    hits = []
    for t, src, dst, dport, payload in read_pcap(pcap):
        m = re.search(rb"SEC015\|rb\|(m3pod|m1pod)\|(\w+)\|(\d+)\|(\d+);", payload)
        if m:
            hits.append({"t": t, "src": src, "dst": dst, "dport": dport, "from": m[1].decode(), "to": m[2].decode(),
                         "port": int(m[3]), "seq": int(m[4])})
    RAW["bridge_hits"] = hits
    with open(os.path.join(OUT, "reboot.json"), "w") as f:
        json.dump(RAW, f, indent=1, sort_keys=True, default=str)
    print(f"done: {len(hits)} marker packets on the bridge, {len(SAMPLES)} samples", flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        STOP.set()
        subprocess.run(["sudo", "-n", "pkill", "-INT", "-f", "[t]cpdump -i br-.*sec015|[t]cpdump .*rerun/reboot"], capture_output=True)
