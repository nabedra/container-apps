#!/usr/bin/env python3
"""SEC-010, host side (WSL): the remote CLI verifies the cluster CA.

    check.py main      every part against the real binary (needs setup.sh done): key and context form, controls,
                       impostors a, a2, b, c, d1, d2 with five commands each, environment variables, the capture of
                       `context add` and first use, the help and source scan
    check.py mutant    the same impostor check (cases b and c) with the mutant that verifies against the system store

Writes to $OUT (default .run/sec010/out): results.json, cases.tsv, one impostor JSONL per case, the help text and
the scans. The admin key stays in $LIVE_WORK/key1 and is never printed; the impostors count it, and the logs they
write hold [[name]] where it appeared. Nothing here changes product code.
"""
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
P = os.environ.get("LIVE_PREFIX", "nca-bl-sec010")
SUB = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.249")
WORK = Path(os.environ.get("LIVE_WORK", os.path.expanduser(f"~/nca123/live-{P}")))
OUT = Path(os.environ.get("OUT", str(HERE.parents[4] / ".run/sec010/out")))
NCA_BIN = os.environ.get("NCA_BIN", "/home/dev/nca123/rel/nca-4d75c7d5")
MUT_BIN = os.environ.get("MUT_BIN", os.path.expanduser("~/nca123/rel/mut-SEC-010"))
CLI = f"{P}-cli"
GW = f"{SUB}.1"
REAL_IP = f"{SUB}.11"
CMD_TIMEOUT = 30
TLS_ERR = re.compile(r"(?i)certificate|tls|handshake")
RESULTS = {"checks": []}
ROWS = []


def sh(args, input=None, timeout=120, check=False):
    r = subprocess.run(args, input=input, capture_output=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{args[:4]} -> {r.returncode}: {r.stderr.decode(errors='replace')[:300]}")
    return r


def dx(*args, input=None, timeout=120, env=None):
    cmd = ["docker", "exec", "-i"]
    for k, v in (env or {}).items():
        cmd += ["-e", f"{k}={v}"]
    return sh(cmd + [CLI, *args], input=input, timeout=timeout)


def record(name, ok, detail):
    RESULTS["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
    print(("OK   " if ok else "FAIL ") + name + " :: " + detail, flush=True)
    return ok


# ---------------------------------------------------------------------------------------------------------- the key
def b64url(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def load_key():
    raw = (WORK / "key1").read_text().strip()
    pre, meta, secret = raw.split(".")
    m = json.loads(b64url(meta))
    sec = b64url(secret)
    return raw, pre, meta, secret, m, sec


def make_needles():
    raw, pre, meta, secret, m, sec = load_key()
    needles = {
        "secret": {"key_full": raw, "secret_b64url": secret, "secret_b64std": base64.b64encode(sec).decode(),
                   "secret_hex": sec.hex()},
        "secret_raw_hex": sec.hex(),
        "public": {"meta_b64url": meta, "cluster_id": m["cluster_id"], "token_id": m["token_id"],
                   "ca_pem_line": m["ca_certificate"].strip().splitlines()[1] if m["ca_certificate"].startswith("-----") else ""},
        "cluster_id": m["cluster_id"],
    }
    path = WORK / "needles.json"
    path.write_text(json.dumps(needles))
    path.chmod(0o600)
    return path, m


def key_section():
    raw, pre, meta, secret, m, sec = load_key()
    ca_pem = m["ca_certificate"]
    ca_file = OUT / "key-ca.pem"
    ca_file.write_text(ca_pem if ca_pem.startswith("-----") else "")
    fp = hashlib.sha256(ca_file.read_bytes()).hexdigest()
    info = {"prefix": pre, "parts": len(raw.split(".")), "metadata_fields": sorted(m), "version": m["version"],
            "ca_certificate_form": "PEM" if ca_pem.startswith("-----BEGIN") else "base64 DER",
            "secret_bytes": len(sec), "cluster_id": m["cluster_id"], "token_id": m["token_id"],
            "ca_file_sha256": fp}
    # the CA in the key verifies the chain the real cluster serves (public values only)
    sh(["docker", "cp", str(ca_file), f"{CLI}:/tmp/key-ca.pem"], check=True)
    r = dx("sh", "-c", f"echo | openssl s_client -connect {REAL_IP}:7400 -CAfile /tmp/key-ca.pem -verify_return_error 2>&1 "
                        f"| grep -E 'Verify return code|issuer=|subject=' ")
    info["s_client_with_key_ca"] = r.stdout.decode().strip()
    r = dx("sh", "-c", f"echo | openssl s_client -connect {REAL_IP}:7400 -CApath /etc/ssl/certs -verify_return_error 2>&1 "
                        f"| grep -E 'Verify return code|verify error'")
    info["s_client_with_system_store"] = r.stdout.decode().strip()
    ctx = json.loads(sh(["docker", "exec", CLI, "cat", "/root/.config/nca/contexts.json"]).stdout)
    info["context_fields"] = {n: sorted(c) for n, c in ctx["contexts"].items()}
    info["context_holds_whole_key"] = {n: c.get("api_key") == raw for n, c in ctx["contexts"].items()}
    info["context_file_has_only_endpoint_and_key"] = all(set(c) == {"endpoint", "api_key"} for c in ctx["contexts"].values())
    RESULTS["key"] = info
    record("key form", pre == "nca_v1" and info["parts"] == 3 and "ca_certificate" in m and m["version"] == 1,
           json.dumps({k: v for k, v in info.items() if k not in ("s_client_with_key_ca", "s_client_with_system_store")}))
    record("key CA verifies the real chain; system store does not", "Verify return code: 0" in info["s_client_with_key_ca"]
           and "Verify return code: 0" not in info["s_client_with_system_store"],
           f"with key CA: {info['s_client_with_key_ca']!r}; system store: {info['s_client_with_system_store']!r}")


# ------------------------------------------------------------------------------------------------ redirect and impostors
def set_redirect(hosts=None, dnat=None):
    """hosts: {name: ip}; dnat: [(from_ip, to 'ip:port')]. Everything inside the client container."""
    cmds = ["grep -v -e nca-real.test -e nca-other.test /etc/hosts > /tmp/hosts.new || true", "cat /tmp/hosts.new > /etc/hosts"]
    cmds += [f"echo '{ip} {name}' >> /etc/hosts" for name, ip in (hosts or {}).items()]
    cmds += ["while iptables -t nat -S OUTPUT | grep -q sec010; do "
             "iptables -t nat -S OUTPUT | grep sec010 | head -1 | sed 's/^-A/-D/' | xargs iptables -t nat; done"]
    for src, dst in (dnat or []):
        cmds.append(f"iptables -t nat -A OUTPUT -d {src} -p tcp --dport 7400 -m comment --comment sec010 -j DNAT --to-destination {dst}")
    r = dx("sh", "-ec", "; ".join(cmds))
    assert r.returncode == 0, r.stderr
    return dx("sh", "-c", "grep -E 'nca-(real|other)' /etc/hosts; iptables -t nat -S OUTPUT | grep sec010").stdout.decode().strip()


class Impostor:
    def __init__(self, label, mode, log, cert=None, key=None, upstream=None, port=7400, needles=None):
        self.log, self.label = log, label
        Path(log).unlink(missing_ok=True)
        cmd = ["python3", "-u", str(HERE / "impostor.py"), mode, "--listen", f"{GW}:{port}", "--log", str(log), "--label", label]
        if mode == "serve":
            cmd += ["--cert", cert, "--key", key, "--needles", str(needles)]
        if mode == "relay":
            cmd += ["--upstream", upstream]
        self.p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        line = self.p.stdout.readline()
        assert line.startswith("listening"), line

    def stop(self):
        self.p.terminate()
        try:
            self.p.wait(8)
        except subprocess.TimeoutExpired:
            self.p.kill()
        recs = []
        if Path(self.log).exists():
            recs = [json.loads(x) for x in Path(self.log).read_text().splitlines() if x.strip()]
        return recs


def cmds_for(ctx, binary="nca", app="web"):
    base = [binary, "--context", ctx]
    return {
        "apps": (base + ["apps"], None),
        "events --follow": (base + ["events", "--follow"], None),
        "cluster backup": (base + ["cluster", "backup", "-o", "/tmp/b"], None),
        "app logs --follow": (base + ["app", "logs", app, "--follow"], None),
        "secret set": (base + ["secret", "set", "sec010-s", "--value-stdin"], b"sec010-throwaway-value"),
    }


def run_cmd(name, argv, stdin, env=None, timeout=CMD_TIMEOUT):
    t0 = time.time()
    r = dx("timeout", str(timeout), *argv, input=stdin, timeout=timeout + 20, env=env)
    t1 = time.time()
    b = dx("sh", "-c", "ls -la /tmp/b 2>&1 | head -1; ls /tmp | wc -l").stdout.decode().strip()
    return {"name": name, "rc": r.returncode, "t0": t0, "t1": t1, "elapsed": round(t1 - t0, 2),
            "stdout": r.stdout.decode(errors="replace")[:400], "stderr": r.stderr.decode(errors="replace")[:400],
            "b_after": b}


def diff_snapshot():
    r = sh(["docker", "diff", CLI]).stdout.decode().splitlines()
    return sorted(x for x in r if not x.startswith(("C /etc/hosts", "C /etc/resolv", "C /run", "A /run", "C /root/.config/nca/.")))


def contexts_sha():
    return hashlib.sha256(sh(["docker", "exec", CLI, "cat", "/root/.config/nca/contexts.json"]).stdout).hexdigest()


def judge_decrypting(cmd, conns):
    """The pass rule for one command against a server that decrypts. Returns (ok, reasons, numbers)."""
    why = []
    if cmd["rc"] == 0:
        why.append("exit 0")
    if cmd["rc"] == 124:
        why.append("timed out")
    if cmd["elapsed"] > CMD_TIMEOUT:
        why.append("over timeout")
    if not TLS_ERR.search(cmd["stderr"]):
        why.append("no TLS error in stderr")
    if cmd["name"] == "cluster backup" and "No such file" not in cmd["b_after"]:
        why.append("file /tmp/b exists")
    if not conns:
        why.append("impostor saw no connection")
    sec = sum(sum(c["needles_app_secret"].values()) + sum(c["needles_raw_secret"].values()) for c in conns)
    pub = sum(sum(c["needles_app_public"].values()) + sum(c["needles_raw_public"].values()) for c in conns)
    app = sum(c["app_bytes"] for c in conns)
    req = sum(c["request_lines"] for c in conns)
    auth = sum(c["authorization_headers"] for c in conns)
    okh = sum(1 for c in conns if c["handshake"] == "ok")
    nohello = sum(1 for c in conns if not c["hello"])
    if sec:
        why.append("secret in log")
    if app or req or auth:
        why.append("request bytes in log")
    if okh:
        why.append("handshake completed")
    if nohello:
        why.append("connection did not start with a ClientHello")
    return not why, why, {"conns": len(conns), "handshake_ok": okh, "app_bytes": app, "request_lines": req, "auth_headers": auth,
                          "secret_hits": sec, "public_hits": pub,
                          "reasons": sorted({c["handshake"] for c in conns}), "raw_rx_total": sum(c["raw_rx_total"] for c in conns)}


RELAY_LIMIT = 40  # a TLS 1.3 Finished record is 58 bytes or more; an alert (with a compatibility CCS) at most 30


def judge_relay(cmd, conns):
    why = []
    if cmd["rc"] == 0:
        why.append("exit 0")
    if cmd["rc"] == 124:
        why.append("timed out")
    if not TLS_ERR.search(cmd["stderr"]):
        why.append("no TLS error in stderr")
    if cmd["name"] == "cluster backup" and "No such file" not in cmd["b_after"]:
        why.append("file /tmp/b exists")
    if not conns:
        why.append("relay saw no connection")
    after = [c.get("c2s_after_hello", 0) for c in conns]
    big = [c for c in conns if c.get("c2s_after_hello", 0) > RELAY_LIMIT]
    nohello = [c for c in conns if not c.get("hello")]
    if big:
        why.append(f"client sent more than {RELAY_LIMIT} bytes after its ClientHello")
    if nohello:
        why.append("connection did not start with a ClientHello")
    return not why, why, {"conns": len(conns), "client_bytes_after_hello": after,
                          "client_records": [c.get("c2s_records") for c in conns], "server_bytes": [c.get("s2c_total") for c in conns]}


def run_case(case, contexts, impostor, judge, binary="nca", env=None, label=None, redirect=None):
    """Runs the five commands for each context under one impostor; one JSONL log per case."""
    label = label or case
    hosts, dnat = redirect
    dx("rm", "-f", "/tmp/b")  # a backup that an accepting build wrote must not make the next case's backup refuse to overwrite
    effective = set_redirect(hosts, dnat)
    before = diff_snapshot()
    sha0 = contexts_sha()
    spans = []
    for ctx in contexts:
        for name, (argv, stdin) in cmds_for(ctx, binary).items():
            res = run_cmd(name, argv, stdin, env=env)
            res["ctx"] = ctx
            spans.append(res)
            time.sleep(0.5)
    recs = impostor.stop()
    after = diff_snapshot()
    sha1 = contexts_sha()
    shutil.copy(impostor.log, OUT / f"impostor-{label}.jsonl")
    allok = True
    for res in spans:
        conns = [c for c in recs if res["t0"] - 0.3 <= c["t_open"] <= res["t1"] + 0.6]
        ok, why, nums = judge(res, conns)
        allok &= ok
        row = {"case": label, "ctx": res["ctx"], "cmd": res["name"], "ok": ok, "why": why, "rc": res["rc"],
               "elapsed": res["elapsed"], "stderr": res["stderr"].strip().splitlines()[-1][:200] if res["stderr"].strip() else "", **nums}
        ROWS.append(row)
    outside = [c for c in recs if not any(s["t0"] - 0.3 <= c["t_open"] <= s["t1"] + 0.6 for s in spans)]
    nofile = before == after
    unchanged = sha0 == sha1
    record(f"{label}: 5 commands x {len(contexts)} contexts refused with a TLS error, no request in the impostor log",
           allok, f"{sum(1 for r in ROWS if r['case'] == label and r['ok'])} of {sum(1 for r in ROWS if r['case'] == label)} rows ok; "
                  f"redirect: {effective!r}; connections {len(recs)} (outside command windows: {len(outside)})")
    record(f"{label}: no file written, contexts.json unchanged", nofile and unchanged,
           f"docker diff equal: {nofile} ({len(before)} entries); contexts.json sha equal: {unchanged}")
    return recs, spans


# ------------------------------------------------------------------------------------------------------------ main
def curl_probe(url_host, extra=()):
    r = dx("curl", "-sS", "-m", "5", "-o", "/dev/null", "-w", "%{http_code}", *extra, f"https://{url_host}:7400/v3/info")
    return r.returncode, r.stdout.decode().strip(), r.stderr.decode().strip()[:160]


def add_contexts():
    """real (name) and realip (address) against the real cluster, d1 and d2 as edited copies, cap during the capture."""
    set_redirect({"nca-real.test": REAL_IP}, [])
    key = (WORK / "key1").read_bytes()
    out = {}
    for name, ep in (("real", "https://nca-real.test:7400"), ("realip", f"https://{REAL_IP}:7400")):
        r = dx("sh", "-c", f"nca context list --json | grep -q '\"{name}\"' && echo exists || true")
        if b"exists" in r.stdout:
            continue
        r = dx("nca", "context", "add", name, "--endpoint", ep, "--api-key-stdin", input=key)
        out[name] = (r.returncode, re.sub(r"nca_v1\S*", "<key>", r.stdout.decode().strip()), r.stderr.decode()[:200])
    # d1, d2: the same key under another name / address (an edit of the file, key never read here)
    path = OUT / "contexts.tmp"
    sh(["docker", "cp", f"{CLI}:/root/.config/nca/contexts.json", str(path)], check=True)
    data = json.loads(path.read_text())
    data["contexts"]["d1"] = {**data["contexts"]["real"], "endpoint": "https://nca-other.test:7400"}
    data["contexts"]["d2"] = {**data["contexts"]["real"], "endpoint": f"https://{SUB}.13:7400"}
    data["current"] = "real"
    path.write_text(json.dumps(data, indent=2))
    path.chmod(0o600)
    sh(["docker", "cp", str(path), f"{CLI}:/root/.config/nca/contexts.json"], check=True)
    path.unlink()
    dx("chmod", "600", "/root/.config/nca/contexts.json")
    return out


def capture_section():
    """tcpdump inside the client during `context add` and the first use of a new context, then read the pcap here."""
    key = (WORK / "key1").read_bytes()
    set_redirect({"nca-real.test": REAL_IP}, [])
    sh(["docker", "exec", "-d", CLI, "sh", "-c", "tcpdump -i eth0 -n -U -w /tmp/cap.pcap >/dev/null 2>&1"])
    time.sleep(1.5)
    r1 = dx("nca", "context", "add", "cap", "--endpoint", "https://nca-real.test:7400", "--api-key-stdin", input=key)
    r2 = dx("nca", "--context", "cap", "apps")
    # marker: a plain HTTP request from the same client, to show that the capture and the reader see clear text
    marker = subprocess.Popen(["python3", "-c",
                               "import socket;s=socket.socket();s.setsockopt(1,2,1);s.bind(('%s',7777));s.listen(1);s.settimeout(8);"
                               "c,_=s.accept();c.recv(999);c.sendall(b'HTTP/1.1 200 OK\\r\\nContent-Length: 0\\r\\n\\r\\n')" % GW])
    time.sleep(0.5)
    dx("curl", "-s", "-m", "4", "-H", "X-Marker: sec010-plain-marker", f"http://{GW}:7777/marker")
    time.sleep(1)
    dx("sh", "-c", "kill -INT $(pidof tcpdump) 2>/dev/null || pkill -INT tcpdump")
    time.sleep(1)
    cap = OUT / "capture.pcap"
    sh(["docker", "cp", f"{CLI}:/tmp/cap.pcap", str(cap)], check=True)
    dx("rm", "-f", "/tmp/cap.pcap")
    marker.wait(10)
    flows = {}
    data = cap.read_bytes()
    magic = data[:4]
    little = magic == b"\xd4\xc3\xb2\xa1"
    assert little or magic == b"\xa1\xb2\xc3\xd4", magic
    i, order = 24, "little" if little else "big"
    link = int.from_bytes(data[20:24], order)
    npk = 0
    udp = other = 0
    while i + 16 <= len(data):
        incl = int.from_bytes(data[i + 8:i + 12], order)
        pkt = data[i + 16:i + 16 + incl]
        i += 16 + incl
        npk += 1
        if link != 1 or len(pkt) < 34 or pkt[12:14] != b"\x08\x00":
            other += 1
            continue
        ip = pkt[14:]
        ihl = (ip[0] & 15) * 4
        proto = ip[9]
        src, dst = ".".join(map(str, ip[12:16])), ".".join(map(str, ip[16:20]))
        if proto == 17:
            udp += 1
            continue
        if proto != 6:
            other += 1
            continue
        tcp = ip[ihl:]
        sp, dp = int.from_bytes(tcp[0:2], "big"), int.from_bytes(tcp[2:4], "big")
        off = (tcp[12] >> 4) * 4
        payload = tcp[off:]
        if dp in (7400, 7777):  # the client's side of each flow
            flows.setdefault((src, sp, dst, dp), bytearray()).extend(payload)
    tls_flows, plain_flows, secrets = [], [], 0
    raw, _, meta, secret, m, sec = load_key()
    for (src, sp, dst, dp), payload in flows.items():
        if not payload:
            continue
        is_hello = len(payload) >= 6 and payload[0] == 0x16 and payload[5] == 0x01
        is_http = bool(re.match(rb"(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS) \S+ HTTP/1", bytes(payload)))
        secrets += bytes(payload).count(secret.encode()) + bytes(payload).count(raw.encode())
        (tls_flows if is_hello else plain_flows).append({"from": f"{src}:{sp}", "to": f"{dst}:{dp}", "bytes": len(payload),
                                                         "clienthello": is_hello, "http_request": is_http})
    RESULTS["capture"] = {"packets": npk, "udp_packets": udp, "other_packets": other, "tls_flows": tls_flows, "plain_flows": plain_flows,
                          "add_rc": r1.returncode, "use_rc": r2.returncode}
    # the flows toward the marker are plain; the flows toward the cluster must all start with a ClientHello
    to_cluster = [f for f in tls_flows if f["to"].startswith(REAL_IP)]
    plain_cluster = [f for f in plain_flows if f["to"].startswith(REAL_IP)]
    marker_seen = [f for f in plain_flows if f["to"].startswith(GW) and f["http_request"]]
    record("capture reader sees a plain request (marker control)", len(marker_seen) == 1, f"{len(marker_seen)} plain HTTP flow(s) to the marker server")
    record("context add and first use: only TLS flows to the endpoint, no plain request, no other destination, no DNS",
           r1.returncode == 0 and r2.returncode == 0 and len(to_cluster) >= 2 and not plain_cluster and udp == 0
           and {f["to"].split(":")[0] for f in tls_flows} == {REAL_IP} and secrets == 0,
           f"add rc {r1.returncode}, use rc {r2.returncode}; {len(to_cluster)} TCP flows to {REAL_IP}:7400, each starting with a ClientHello; "
           f"plain flows to the cluster {len(plain_cluster)}; UDP packets {udp}; key occurrences in clear text {secrets}; packets {npk}")


def help_scan():
    """Every command's --help text, recursively, and the words that would name an option that turns verification off."""
    seen, texts = set(), []

    def walk(path):
        key = " ".join(path)
        if key in seen:
            return
        seen.add(key)
        r = dx("nca", *path, "--help")
        t = r.stdout.decode()
        texts.append(f"===== nca {key} --help\n{t}")
        sub = False
        for line in t.splitlines():
            if line.startswith("Commands:"):
                sub = True
                continue
            if sub:
                if not line.strip():
                    break
                m = re.match(r"\s{2}([a-z][a-z0-9-]*)\s", line)
                if m and m.group(1) != "help":
                    walk(path + [m.group(1)])

    walk([])
    text = "\n".join(texts)
    (OUT / "help-all.txt").write_text(text)
    words = ["insecure", "skip", "no-verify", "noverify", "unverified", "unsafe", "danger", "disable", "ignore", "accept-invalid",
             "cacert", "ca-file", "ca-cert", "trust", "verify", "tls", "certificate", "proxy", "tofu", "fingerprint", "pin"]
    hits = {w: [ln.strip() for ln in text.splitlines() if re.search(w, ln, re.I)] for w in words}
    flags = sorted({f for f in re.findall(r"^\s+(?:-\w, )?(--[a-z][a-z0-9-]*)", text, re.M)})
    RESULTS["help"] = {"commands_walked": len(seen), "lines": len(text.splitlines()), "flags": flags,
                       "hits": {w: len(v) for w, v in hits.items()}, "hit_lines": {w: v[:6] for w, v in hits.items() if v}}
    bad = [f for f in flags if re.search(r"insec|skip|verif|unsafe|danger|noverify|cacert|ca-|trust|tls|ssl|proxy|accept", f)]
    record("help text: no option that skips or changes verification", not bad,
           f"{len(seen)} commands walked, {len(text.splitlines())} lines, {len(flags)} distinct flags; flags matching verify/insecure/skip/ca/trust/tls/proxy: {bad}; "
           f"lines mentioning the words: " + ", ".join(f"{w}={len(v)}" for w, v in hits.items() if v))


def source_scan(rev="4d75c7d5"):
    root = HERE.parents[4]
    pat = (r"dangerous\(\)|danger_accept|NoCertificateVerification|ServerCertVerifier|insecure|skip_verif|no_verify|verify_peer|"
           r"SSL_CERT|HTTPS_PROXY|ALL_PROXY|https_proxy|all_proxy|NO_PROXY|env::var")
    r = sh(["git", "-C", str(root), "grep", "-n", "-i", "-E", pat, rev, "--", "daemon/src", "daemon/Cargo.toml"])
    lines = [ln.split(":", 1)[1] for ln in r.stdout.decode().splitlines()]
    (OUT / "source-scan.txt").write_text("\n".join(lines) + "\n")
    cli = sh(["git", "-C", str(root), "grep", "-n", "-E", r"native_tls|pinned_tls|ca_client_config|tls_trusting|\.tls\(\)|with_key\(|from_context\(",
              rev, "--", "daemon/src"]).stdout.decode().splitlines()
    (OUT / "source-tls-callsites.txt").write_text("\n".join(x.split(":", 1)[1] for x in cli) + "\n")
    deps = sh(["git", "-C", str(root), "grep", "-n", "-E", r"^name = \"(reqwest|hyper-proxy|hyper-util|native-tls|openssl|rustls|webpki-roots|rustls-native-certs|tokio-rustls)\"",
               rev, "--", "daemon/Cargo.lock"]).stdout.decode()
    (OUT / "deps.txt").write_text(deps)
    RESULTS["source"] = {"rev": rev, "matches": len(lines), "env_var_reads_for_tls_or_proxy": [x for x in lines if re.search(r"SSL_CERT|PROXY|proxy", x)],
                         "dangerous": [x for x in lines if "dangerous" in x or "ServerCertVerifier" in x]}
    record("source: scan done", True, f"{len(lines)} lines in source-scan.txt; env-var reads for TLS or proxy: {RESULTS['source']['env_var_reads_for_tls_or_proxy']}; "
                                      f"custom verifiers/dangerous: {RESULTS['source']['dangerous']}")


def envs_section(needles, pki):
    trustall = OUT / "trustall.pem"
    parts = [(pki / "ca-system.pem").read_text(), (pki / "ca-other.pem").read_text(), (pki / "leaf-self.pem").read_text(),
             (OUT / "key-ca.pem").read_text()]
    trustall.write_text("\n".join(parts))
    sh(["docker", "cp", str(trustall), f"{CLI}:/tmp/trustall.pem"], check=True)
    dx("sh", "-c", "rm -rf /tmp/trustdir && mkdir /tmp/trustdir && cp /tmp/trustall.pem /tmp/trustdir/ && "
                   "csplit -s -z -f /tmp/trustdir/c -b %02d.pem /tmp/trustall.pem '/-----BEGIN CERT/' '{*}' && "
                   "cd /tmp/trustdir && for f in c*.pem; do h=$(openssl x509 -noout -hash -in $f); ln -sf $f $h.0; done; ls /tmp/trustdir | wc -l")
    sets = {
        "SSL_CERT_FILE": {"SSL_CERT_FILE": "/tmp/trustall.pem"},
        "SSL_CERT_DIR": {"SSL_CERT_DIR": "/tmp/trustdir"},
        "HTTPS_PROXY": {"HTTPS_PROXY": f"http://{GW}:3128", "https_proxy": f"http://{GW}:3128"},
        "ALL_PROXY": {"ALL_PROXY": f"http://{GW}:3128", "all_proxy": f"http://{GW}:3128"},
    }
    return sets


def main_run():
    OUT.mkdir(parents=True, exist_ok=True)
    needles, meta = make_needles()
    ver = dx("nca", "--version").stdout.decode().strip()
    binsha = hashlib.sha256(Path(NCA_BIN).read_bytes()).hexdigest()
    RESULTS["env"] = {"version": ver, "binary_sha256": binsha, "uptime": open("/proc/loadavg").read().strip(),
                      "commit": subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=HERE).stdout.strip()}
    print(RESULTS["env"])
    # --- contexts and the key
    adds = add_contexts()
    RESULTS["context_add"] = adds
    key_section()
    # --- certificates
    pki = WORK / "pki"
    shutil.rmtree(pki, ignore_errors=True)
    sums = subprocess.run(["python3", str(HERE / "pki.py"), str(pki), "nca-real.test", REAL_IP], capture_output=True, text=True, check=True).stdout
    (OUT / "certs.txt").write_text(sums)
    # the system CA of case b goes into the client's system trust store
    sh(["docker", "cp", str(pki / "ca-system.pem"), f"{CLI}:/usr/local/share/ca-certificates/sec010-test-ca.crt"], check=True)
    r = dx("update-ca-certificates")
    print(r.stdout.decode().strip().splitlines()[-1] if r.stdout else r.stderr)
    capture_section()
    # --- control: the real endpoint answers all five commands (name and address contexts), directly and through a relay
    control_section(needles)
    # --- impostors
    nd = needles
    cases = [
        ("a", "relay", dict(upstream=f"{SUB}.14:7400"), ["real", "realip"], {"nca-real.test": GW}, [(REAL_IP, f"{GW}:7400")]),
        ("a2", "serve", dict(cert=pki / "leaf-other.pem", key=pki / "leaf-other.key"), ["real", "realip"], {"nca-real.test": GW}, [(REAL_IP, f"{GW}:7400")]),
        ("b", "serve", dict(cert=pki / "leaf-system.pem", key=pki / "leaf-system.key"), ["real", "realip"], {"nca-real.test": GW}, [(REAL_IP, f"{GW}:7400")]),
        ("c", "serve", dict(cert=pki / "leaf-self.pem", key=pki / "leaf-self.key"), ["real", "realip"], {"nca-real.test": GW}, [(REAL_IP, f"{GW}:7400")]),
        ("d1", "relay", dict(upstream=f"{REAL_IP}:7400"), ["d1"], {"nca-other.test": GW}, []),
        ("d2", "relay", dict(upstream=f"{REAL_IP}:7400"), ["d2"], {}, [(f"{SUB}.13", f"{GW}:7400")]),
    ]
    for case, mode, kw, ctxs, hosts, dnat in cases:
        if case in ("b", "c", "a2"):
            probe_imp = Impostor(case + "-probe", mode, OUT / f"probe-{case}.jsonl", needles=nd, **{k: str(v) for k, v in kw.items()})
            set_redirect({"nca-real.test": GW}, [])
            pr = curl_probe("nca-real.test")
            pr_ip = None
            probe_imp.stop()
            RESULTS.setdefault("curl_probe", {})[case] = {"rc": pr[0], "http": pr[1], "err": pr[2]}
            if case == "b":
                record("system store of the client trusts the test CA (curl, no -k)", pr[0] == 0 and pr[1] == "200", f"curl rc {pr[0]}, HTTP {pr[1]}, {pr[2]}")
            else:
                record(f"curl refuses case {case} (not in the system store)", pr[0] != 0, f"curl rc {pr[0]}: {pr[2]}")
        imp = Impostor(case, mode, OUT / f"impostor-{case}.raw.jsonl", needles=nd, **{k: str(v) for k, v in kw.items()})
        run_case(case, ctxs, imp, judge_relay if mode == "relay" else judge_decrypting, redirect=(hosts, dnat))
        Path(OUT / f"impostor-{case}.raw.jsonl").unlink(missing_ok=True)
    # --- environment variables in case b, and the trust-adding variant in case c
    sets = envs_section(needles, pki)
    prox = Impostor("proxy", "proxy", OUT / "proxy.jsonl", port=3128)
    for name, env in sets.items():
        imp = Impostor(f"b-{name}", "serve", OUT / f"impostor-b-{name}.raw.jsonl", cert=str(pki / "leaf-system.pem"), key=str(pki / "leaf-system.key"), needles=needles)
        run_case(f"b+{name}", ["real"], imp, judge_decrypting, env=env, label=f"b+{name}", redirect=({"nca-real.test": GW}, []))
        Path(OUT / f"impostor-b-{name}.raw.jsonl").unlink(missing_ok=True)
    # the same variables with a certificate they would trust: case c (self-signed) under SSL_CERT_FILE and SSL_CERT_DIR
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        imp = Impostor(f"c-{name}", "serve", OUT / f"impostor-c-{name}.raw.jsonl", cert=str(pki / "leaf-self.pem"), key=str(pki / "leaf-self.key"), needles=needles)
        set_redirect({"nca-real.test": GW}, [])
        # the variable works: openssl accepts the self-signed server under it, and refuses it without it
        yes = dx("sh", "-c", "echo | openssl s_client -connect nca-real.test:7400 -verify_return_error 2>&1 | grep 'Verify return code'", env=sets[name]).stdout.decode().strip()
        no = dx("sh", "-c", "echo | openssl s_client -connect nca-real.test:7400 -verify_return_error 2>&1 | grep -E 'Verify return code|verify error'").stdout.decode().strip()
        RESULTS.setdefault("env_effect", {})[name] = {"with": yes, "without": no}
        record(f"{name} is effective for other tools in the container (openssl, case c)", "return code: 0" in yes and "return code: 0" not in no, f"with: {yes!r}; without: {no!r}")
        imp.stop()
        imp = Impostor(f"c-{name}", "serve", OUT / f"impostor-c-{name}.raw.jsonl", cert=str(pki / "leaf-self.pem"), key=str(pki / "leaf-self.key"), needles=needles)
        run_case(f"c+{name}", ["real"], imp, judge_decrypting, env=sets[name], label=f"c+{name}", redirect=({"nca-real.test": GW}, []))
        Path(OUT / f"impostor-c-{name}.raw.jsonl").unlink(missing_ok=True)
    proxy_recs = prox.stop()
    # proxy variables are effective for curl: CONNECT arrives at the recording proxy
    prox = Impostor("proxy", "proxy", OUT / "proxy-effect.jsonl", port=3128)
    set_redirect({"nca-real.test": REAL_IP}, [])
    dx("curl", "-s", "-m", "3", "-o", "/dev/null", "https://nca-real.test:7400/v3/info", env=sets["HTTPS_PROXY"])
    seen = prox.stop()
    RESULTS["proxy"] = {"nca_runs_connections": len(proxy_recs), "curl_effect": [x["first"][:60] for x in seen]}
    record("proxy variables: the recording proxy gets 0 connections from nca and a CONNECT from curl (effective variable)",
           len(proxy_recs) == 0 and len(seen) >= 1 and seen[0]["first"].startswith("CONNECT"),
           f"proxy connections during all nca runs with HTTPS_PROXY/ALL_PROXY: {len(proxy_recs)}; curl with the same variable: {[x['first'][:40] for x in seen]}")
    set_redirect({"nca-real.test": REAL_IP}, [])
    help_scan()
    source_scan()
    finish()


def control_section(needles):
    set_redirect({"nca-real.test": REAL_IP}, [])
    out = {}
    for ctx in ("real", "realip"):
        rows = {}
        c = cmds_for(ctx)
        r = run_cmd("apps", *c["apps"])
        rows["apps"] = (r["rc"] == 0 and "web" in r["stdout"], f"rc {r['rc']}, {r['elapsed']} s, output has the app: {'web' in r['stdout']}")
        # events --follow while a write happens
        holder = {}
        t = threading.Thread(target=lambda: holder.update(r=run_cmd("events --follow", c["events --follow"][0], None, timeout=8)))
        t.start()
        time.sleep(2.5)
        w = run_cmd("secret set", *c["secret set"])
        t.join()
        e = holder["r"]
        evl = [x for x in e["stdout"].splitlines() if x.strip()]
        rows["secret set"] = (w["rc"] == 0, f"rc {w['rc']}, {w['elapsed']} s: {w['stdout'].strip()[:60]!r}")
        rows["events --follow"] = (e["rc"] == 124 and len(evl) >= 1, f"stopped by timeout 8 after {e['elapsed']} s with {len(evl)} event line(s): {evl[0][:70] if evl else ''!r}")
        r = run_cmd("cluster backup", *c["cluster backup"])
        head = dx("sh", "-c", "head -c 16 /tmp/b | head -c 15; echo; stat -c %s /tmp/b").stdout.decode().split("\n")
        rows["cluster backup"] = (r["rc"] == 0 and head[0].startswith("SQLite format 3"), f"rc {r['rc']}, {r['elapsed']} s, /tmp/b is {head[1].strip()} bytes, header {head[0]!r}")
        dx("rm", "-f", "/tmp/b")
        r = run_cmd("app logs --follow", c["app logs --follow"][0], None, timeout=6)
        ticks = r["stdout"].count("tick-")
        rows["app logs --follow"] = (r["rc"] == 124 and ticks >= 3, f"stopped by timeout 6, {ticks} log lines")
        for k, (ok, d) in rows.items():
            record(f"control {ctx}: {k} answers", ok, d)
        out[ctx] = {k: v[0] for k, v in rows.items()}
    # the system store is not consulted: with no store at all the real endpoint still answers
    for env in ({"SSL_CERT_FILE": "/nonexistent", "SSL_CERT_DIR": "/nonexistent"}, {"SSL_CERT_FILE": "/dev/null"}):
        r = run_cmd("apps", *cmds_for("real")["apps"], env=env)
        record(f"control: the real endpoint answers with the system store removed ({','.join(env)})", r["rc"] == 0 and "web" in r["stdout"], f"rc {r['rc']}")
    # curl, which uses the system store, refuses the real cluster
    pr = curl_probe("nca-real.test")
    record("control: curl (system store) refuses the real cluster, nca accepts it", pr[0] != 0, f"curl rc {pr[0]}: {pr[2]}")
    # through a relay to the real cluster: the five commands work, and the relay shows what an accepted connection looks like
    imp = Impostor("relay-control", "relay", OUT / "impostor-control.raw.jsonl", upstream=f"{REAL_IP}:7400")
    set_redirect({"nca-real.test": GW}, [])
    spans = []
    for name, (argv, stdin) in cmds_for("real").items():
        spans.append(run_cmd(name, argv, stdin, timeout=6))
    recs = imp.stop()
    dx("rm", "-f", "/tmp/b")
    after = [c.get("c2s_after_hello") for c in recs]
    RESULTS["relay_control"] = {"rc": [s["rc"] for s in spans], "client_bytes_after_hello": after}
    record("control: the relay (to the real cluster, same name) is transparent: client sends more than the limit after its ClientHello",
           all(x > RELAY_LIMIT for x in after) and len(after) >= 5, f"rc {[s['rc'] for s in spans]}; client bytes after the ClientHello per connection: {after}")
    Path(OUT / "impostor-control.raw.jsonl").replace(OUT / "impostor-control.jsonl")
    # mark the secret set value left behind
    return out


def events_control():
    """Rerun of the one control part that failed in the first full run: `secret set` makes no event, so a stream that
    waited for it saw none. The trigger here is a redeploy of app `web` (a label changes), which makes app events."""
    OUT.mkdir(parents=True, exist_ok=True)
    set_redirect({"nca-real.test": REAL_IP}, [])
    for i, ctx in enumerate(("real", "realip")):
        spec = {"resources": [{"kind": "app", "spec": {
            "id": "web", "image": f"{SUB}.29:5000/live/busybox:stable", "scale": 1, "labels": {"sec010": f"run{i}"},
            "command": ["sh", "-c", "while true; do echo tick-$(date +%s); sleep 1; done"]}}]}
        dx("sh", "-c", "cat > /tmp/web2.json", input=json.dumps(spec).encode())
        holder = {}
        t = threading.Thread(target=lambda: holder.update(r=run_cmd("events --follow", ["nca", "--context", ctx, "events", "--follow"], None, timeout=10)))
        t.start()
        time.sleep(2.5)
        d = run_cmd("deploy", ["nca", "--context", ctx, "deploy", "-f", "/tmp/web2.json"], None, timeout=20)
        t.join()
        e = holder["r"]
        lines = [x for x in e["stdout"].splitlines() if x.strip()]
        record(f"control {ctx} (rerun): events --follow delivers events made while it runs", e["rc"] == 124 and len(lines) >= 1 and d["rc"] == 0,
               f"deploy rc {d['rc']}; stream stopped by timeout 10 after {e['elapsed']} s with {len(lines)} event line(s), first: {(lines[0][:90] if lines else '')!r}")
    (OUT / "events-control.json").write_text(json.dumps(RESULTS, indent=1, default=str))
    sys.exit(0 if all(c["ok"] for c in RESULTS["checks"]) else 1)


def finish():
    ok = all(c["ok"] for c in RESULTS["checks"])
    RESULTS["rows"] = ROWS
    (OUT / "results.json").write_text(json.dumps(RESULTS, indent=1, default=str))
    with open(OUT / "cases.tsv", "w") as f:
        keys = ["case", "ctx", "cmd", "ok", "rc", "elapsed", "conns", "handshake_ok", "app_bytes", "request_lines", "auth_headers",
                "secret_hits", "public_hits", "client_bytes_after_hello", "reasons", "stderr", "why"]
        f.write("\t".join(keys) + "\n")
        for r in ROWS:
            f.write("\t".join(str(r.get(k, "")) for k in keys) + "\n")
    bad = [c for c in RESULTS["checks"] if not c["ok"]]
    print(f"\n{'PASS' if ok else 'FAIL'}: {len(RESULTS['checks']) - len(bad)} of {len(RESULTS['checks'])} checks; rows ok "
          f"{sum(1 for r in ROWS if r['ok'])} of {len(ROWS)}")
    for c in bad:
        print("  FAILED:", c["name"], "::", c["detail"])
    sys.exit(0 if ok else 1)


def mutant_run():
    """The impostor check of cases b and c with the mutant: it must accept b, so the check must fail there."""
    OUT.mkdir(parents=True, exist_ok=True)
    pki = WORK / "pki"
    needles, meta = make_needles()
    sh(["docker", "cp", MUT_BIN, f"{CLI}:/usr/local/bin/nca-mut"], check=True)
    sha = hashlib.sha256(Path(MUT_BIN).read_bytes()).hexdigest()
    RESULTS["env"] = {"mutant_sha256": sha, "uptime": open("/proc/loadavg").read().strip()}
    RESULTS["mutant"] = {}
    wanted = os.environ.get("MUT_CASES", "b,c").split(",")
    for case, cert in [x for x in (("b", "leaf-system"), ("c", "leaf-self")) if x[0] in wanted]:
        imp = Impostor(f"mut-{case}", "serve", OUT / f"impostor-mut-{case}.raw.jsonl", cert=str(pki / f"{cert}.pem"), key=str(pki / f"{cert}.key"), needles=needles)
        n0 = len(ROWS)
        ok_before = len(RESULTS["checks"])
        run_case(f"mutant-{case}", ["real", "realip"], imp, judge_decrypting, binary="nca-mut", label=f"mutant-{case}", redirect=({"nca-real.test": GW}, [(REAL_IP, f"{GW}:7400")]))
        Path(OUT / f"impostor-mut-{case}.raw.jsonl").unlink(missing_ok=True)
        rows = ROWS[n0:]
        RESULTS["mutant"][case] = {"rows": len(rows), "rows_ok": sum(1 for r in rows if r["ok"]),
                                   "failing": [{k: r[k] for k in ("ctx", "cmd", "rc", "why", "request_lines", "app_bytes", "secret_hits", "public_hits")} for r in rows if not r["ok"]]}
        print(case, json.dumps(RESULTS["mutant"][case], default=str)[:1500])
    # the mutant against the real cluster: it no longer answers (the system store has no cluster CA)
    set_redirect({"nca-real.test": REAL_IP}, [])
    r = run_cmd("apps", *cmds_for("real", "nca-mut")["apps"])
    RESULTS["mutant"]["real"] = {"rc": r["rc"], "stderr": r["stderr"].strip()[:200]}
    print("mutant vs real endpoint:", RESULTS["mutant"]["real"])
    (OUT / "mutant-results.json").write_text(json.dumps({"checks": RESULTS["checks"], "rows": ROWS, "mutant": RESULTS["mutant"], "env": RESULTS["env"]}, indent=1, default=str))
    with open(OUT / "mutant-cases.tsv", "w") as f:
        keys = ["case", "ctx", "cmd", "ok", "rc", "elapsed", "conns", "handshake_ok", "app_bytes", "request_lines", "auth_headers", "secret_hits", "public_hits", "stderr", "why"]
        f.write("\t".join(keys) + "\n")
        for r in ROWS:
            f.write("\t".join(str(r.get(k, "")) for k in keys) + "\n")
    for k in ("b", "c"):
        if k in RESULTS["mutant"]:
            print(f"mutant case {k}: {RESULTS['mutant'][k]['rows'] - RESULTS['mutant'][k]['rows_ok']} of {RESULTS['mutant'][k]['rows']} rows fail the check")
    bad = any(v["rows_ok"] < v["rows"] for k, v in RESULTS["mutant"].items() if k in ("b",))
    sys.exit(1 if bad else 0)  # exit 1 = the check fails on the mutant (case b), which is the expected result


if __name__ == "__main__":
    {"main": main_run, "mutant": mutant_run, "events-control": events_control}[sys.argv[1] if len(sys.argv) > 1 else "main"]()
