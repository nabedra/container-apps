#!/usr/bin/env python3
"""PYSEC-001: TLS is verified against the key's CA and the endpoint's name, with no fallback
(Python SDK 1.2.2).

    python3 check.py [--out DIR] [--variants a,b,...] [--skip-plain]     SDK under test: $NCA_SDK_SRC,
                                                                          default sdk/python/src of this clone

Expectations come from the record, not from the SDK source.

check.py makes the certificates and the API key at run time (pki.py, in a temporary directory that is
removed at the end; the key and the private keys are never written to --out), then runs child.py once per
variant, each in a process of its own:

  baseline        SSL_CERT_FILE names a file holding the default-store CA (so the process default store trusts
                  the server's `default_store` certificate; child.py proves it with ssl.create_default_context())
  verify0         the same, with PYTHONHTTPSVERIFY=0
  wrong-ca        SSL_CERT_FILE names another CA (the one that issued the `other_ca` certificate)
  patched         ssl._create_default_https_context (and ssl.create_default_context) replaced by the unverified one
  proxy           HTTPS_PROXY, ALL_PROXY, HTTP_PROXY (and lowercase) name a local recording proxy
  cert-dir        SSL_CERT_DIR names a directory holding the default-store CA (hash-named), SSL_CERT_FILE unset
  baseline-py311  baseline, under Python 3.11 (the SDK sets VERIFY_X509_STRICT from 3.13 only)

Each child serves, in turn, 7 certificates (good, rotated, other_ca, self_signed, expired, wrong_ip,
default_store) and runs the matrix of child.py against an IP endpoint and a host-name endpoint
(`localhost`): for the 5 bad certificates a first call, a call after the server swapped certificates
(an earlier call had succeeded), the reconnect of a watch (sync and `async for`) and a watch that cannot be
opened (sync and async); for the right and the rotated certificate the same places, accepted. Then a server
speaking plain HTTP on the port: the calls raise TransportError, and tcpdump on `lo` (sudo) is read by
this script: a marker request sent in clear must be found (with the key in it), the SDK's own traffic must hold
0 occurrences of the secret in 6 forms and of "Authorization".

Writes to --out: certs.txt (certificate summaries), cases.tsv (one row per case and variant), plain.tsv,
capture.txt, probes.txt, source-scan.txt. Exit 0 when every row of every variant holds.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import inspect
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[4]
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE))
import json  # noqa: E402

import pki  # noqa: E402
from endpoint import _load_keys, use_sdk  # noqa: E402

VARIANTS = ["baseline", "verify0", "wrong-ca", "patched", "proxy", "cert-dir", "baseline-py311"]
PROXY_ENV = ["HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy"]
CLEAR = ["PYTHONHTTPSVERIFY", "SSL_CERT_FILE", "SSL_CERT_DIR", "NO_PROXY", "no_proxy", *PROXY_ENV]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def tree_hash(src: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def tool_version(cmd) -> str:
    done = subprocess.run(cmd, capture_output=True, text=True)
    lines = (done.stdout + done.stderr).splitlines()
    return lines[0] if lines else f"{cmd[0]} (no version output)"


def say(text: str, log) -> None:
    print(text, flush=True)
    log.append(text)


# -- the capture -----------------------------------------------------------------------------------
def start_capture(pcap: Path, ports):
    flt = " or ".join(f"tcp port {p}" for p in ports)
    proc = subprocess.Popen(["sudo", "-n", "tcpdump", "-i", "lo", "-n", "-U", "-s", "0", "-Z", "root", "-w", str(pcap), flt],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.monotonic() + 15
    seen = ""
    while time.monotonic() < deadline:
        line = proc.stderr.readline()
        seen += line
        if "listening on" in line:
            return proc
        if proc.poll() is not None:
            break
    raise RuntimeError(f"tcpdump did not start: {seen.strip()}")


def stop_capture(proc, pcap: Path) -> None:
    time.sleep(1.0)
    subprocess.run(["sudo", "-n", "pkill", "-INT", "-f", f"tcpdump.*{pcap.name}"], capture_output=True)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
    subprocess.run(["sudo", "-n", "chmod", "a+r", str(pcap)], capture_output=True)


def read_pcap(path: Path):
    data = path.read_bytes()
    magic = data[:4]
    if magic in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1"):
        end = "<"
    elif magic in (b"\xa1\xb2\xc3\xd4", b"\xa1\xb2\x3c\x4d"):
        end = ">"
    else:
        raise RuntimeError("not a pcap file")
    link = struct.unpack(end + "I", data[20:24])[0]
    pos = 24
    while pos + 16 <= len(data):
        _s, _u, incl, _orig = struct.unpack(end + "IIII", data[pos:pos + 16])
        yield link, data[pos + 16:pos + 16 + incl]
        pos += 16 + incl


def parse_tcp(link: int, frame: bytes):
    """(src port, dst port, flags, payload) of a TCP segment in an Ethernet or Linux cooked frame, else None."""
    if link == 1:
        ethertype, off = struct.unpack(">H", frame[12:14])[0], 14
    elif link == 113:
        ethertype, off = struct.unpack(">H", frame[14:16])[0], 16
    else:
        return None
    if ethertype == 0x0800:
        ihl = (frame[off] & 0x0F) * 4
        total = struct.unpack(">H", frame[off + 2:off + 4])[0]
        if frame[off + 9] != 6:
            return None
        tcp, end = off + ihl, off + total
    elif ethertype == 0x86DD:
        if frame[off + 6] != 6:
            return None
        tcp = off + 40
        end = tcp + struct.unpack(">H", frame[off + 4:off + 6])[0]
    else:
        return None
    sport, dport = struct.unpack(">HH", frame[tcp:tcp + 4])
    hdr = (frame[tcp + 12] >> 4) * 4
    flags = frame[tcp + 13]
    return sport, dport, flags, frame[tcp + hdr:end]


def analyse(pcap: Path, ports, forms: dict, marker: str):
    per = {p: {"packets": 0, "syn": 0, "c2s": {}, "s2c_bytes": 0} for p in ports}
    for link, frame in read_pcap(pcap):
        tcp = parse_tcp(link, frame)
        if tcp is None:
            continue
        sport, dport, flags, payload = tcp
        if dport in per:           # client to server
            info = per[dport]
            info["packets"] += 1
            if flags & 0x02 and not flags & 0x10:
                info["syn"] += 1
            if payload:
                info["c2s"].setdefault(sport, bytearray()).extend(payload)
        elif sport in per:         # server to client
            info = per[sport]
            info["packets"] += 1
            info["s2c_bytes"] += len(payload)
    out = {}
    for port, info in per.items():
        flows = info["c2s"]
        joined = b"".join(bytes(v) for v in flows.values())
        hello = sum(1 for v in flows.values() if len(v) >= 6 and v[0] == 0x16 and v[5] == 0x01)
        hits = {name: joined.count(form) for name, form in forms.items()}
        hits["authorization"] = joined.lower().count(b"authorization")
        hits["marker"] = joined.count(marker.encode())
        hits["sni:localhost"] = joined.count(b"localhost")
        out[port] = {"packets": info["packets"], "syn": info["syn"], "client_connections_with_data": len(flows),
                     "client_to_server_bytes": len(joined), "server_to_client_bytes": info["s2c_bytes"],
                     "client_hello_connections": hello, "hits": hits}
    return out


# -- the source scan ---------------------------------------------------------------------------------
SCAN = re.compile(r"PYTHONHTTPSVERIFY|SSL_CERT|HTTPS_PROXY|ALL_PROXY|HTTP_PROXY|NO_PROXY|getproxies|ProxyHandler|"
                  r"urllib\.request|http\.client|certifi|load_default_certs|set_default_verify_paths|create_default_context|"
                  r"_create_default_https_context|CERT_NONE|check_hostname|verify_mode|load_verify_locations|os\.environ|getenv|"
                  r"verify_flags|\bssl\.SSLContext|wrap_socket|\bimport requests|\bimport httpx|socks")


def scan_source(src: Path):
    lines = []
    for path in sorted((src / "nabedra_container_apps").glob("*.py")):
        for number, text in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            code = text.split("#", 1)[0]
            if SCAN.search(code):
                lines.append(f"{path.name}:{number}: {text.strip()}")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE.parents[1] / "evidence" / "assets" / "PYSEC-001"))
    parser.add_argument("--variants", default=",".join(VARIANTS))
    parser.add_argument("--skip-plain", action="store_true")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    log: list[str] = []
    nca = use_sdk()
    src = Path(os.environ.get("NCA_SDK_SRC") or ROOT / "sdk" / "python" / "src")
    git = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    say(f"commit {git}; SDK {src} sha256 {tree_hash(src / 'nabedra_container_apps')}; python {sys.version.split()[0]}; "
        f"{subprocess.run(['openssl', 'version'], capture_output=True, text=True).stdout.strip()}; "
        f"{tool_version(['tcpdump', '--version'])}", log)
    say(f"uptime {subprocess.run(['uptime'], capture_output=True, text=True).stdout.strip()}", log)
    say("Cluster signature: " + str(inspect.signature(nca.Cluster.__init__)), log)
    scan = scan_source(src)
    (out / "source-scan.txt").write_text("\n".join(scan) + "\n", encoding="utf-8")
    say(f"source scan: {len(scan)} lines of the SDK mention TLS, proxy, environment or HTTP-client names (source-scan.txt)", log)

    work = Path(tempfile.mkdtemp(prefix="nca-bl-pysec001."))
    os.chmod(work, 0o700)
    try:
        made = pki.generate(work)
        (out / "certs.txt").write_text("\n".join(made["summaries"]) + "\n", encoding="utf-8")
        key = _load_keys().make_key(made["key_ca_pem"])
        (work / "key.txt").write_text(key.text, encoding="ascii")
        os.chmod(work / "key.txt", 0o600)
        forms = {"key": key.text.encode(), "secret_part": key.secret_part.encode()}
        raw = base64.urlsafe_b64decode(key.secret_part + "=" * (-len(key.secret_part) % 4))
        forms.update({"secret_hex": raw.hex().encode(), "secret_b64": base64.b64encode(raw), "secret_raw": raw})
        certdir = work / "certdir"
        certdir.mkdir()
        digest = subprocess.run(["openssl", "x509", "-hash", "-noout", "-in", str(work / "ca-default.pem")],
                                capture_output=True, text=True).stdout.strip()
        shutil.copy(work / "ca-default.pem", certdir / f"{digest}.0")
        say(f"{len(made['summaries'])} certificates made (certs.txt); the key and the private keys stay in {work} and are removed", log)

        rows, plain_rows, probes_txt, capture_txt, ok_all = [], [], [], [], True
        for name in args.variants.split(","):
            env = {k: v for k, v in os.environ.items() if k not in CLEAR}
            python = sys.executable
            proxy_port = 0
            if name in ("baseline", "verify0", "patched", "proxy", "baseline-py311"):
                env["SSL_CERT_FILE"] = str(work / "ca-default.pem")
            if name == "verify0":
                env["PYTHONHTTPSVERIFY"] = "0"
            if name == "wrong-ca":
                env["SSL_CERT_FILE"] = str(work / "ca-other.pem")
            if name == "cert-dir":
                env["SSL_CERT_DIR"] = str(certdir)
            if name == "proxy":
                proxy_port = free_port()
                for var in PROXY_ENV:
                    env[var] = f"http://127.0.0.1:{proxy_port}"
            if name == "baseline-py311":
                python = shutil.which("python3.11") or str(Path.home() / ".local" / "bin" / "python3.11")
            p1, p2 = free_port(), free_port()
            pcap = work / f"{name}.pcap"
            say(f"== variant {name} ==", log)
            cap = None
            if not args.skip_plain:
                cap = start_capture(pcap, (p1, p2))
            cmd = [python, str(HERE / "child.py"), "--variant", name, "--work", str(work), "--plain-ports", f"{p1},{p2}",
                   "--out", str(work / f"{name}.json")]
            if proxy_port:
                cmd += ["--proxy-port", str(proxy_port)]
            if args.skip_plain:
                cmd.append("--skip-plain")
            child = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            for line in child.stdout:
                say(line.rstrip(), log)
            code = child.wait()
            result = json.loads((work / f"{name}.json").read_text(encoding="utf-8"))
            rows += result["rows"]
            ok = code == 0
            probes_txt.append(f"== {name} (python {result['python']}) environment {json.dumps(result['env'])}")
            probes_txt += [f"{k}: {v}" for k, v in result["probes"].items()]
            probes_txt += [f"{'ok  ' if good else 'FAIL'} precondition: {text}" for text, good in result["preconditions"]]
            if cap is not None:
                stop_capture(cap, pcap)
                plain = result["plain"]
                found = analyse(pcap, (p1, p2), forms, plain["marker"])
                ctl, sdk = found[p1], found[p2]
                capture_txt.append(f"== {name}: tcpdump -i lo 'tcp port {p1} or tcp port {p2}' ({pcap.stat().st_size} bytes of pcap, not kept)")
                capture_txt.append(f"control port {p1} (a clear-text request with a marker, `Authorization` and the test key): {json.dumps(ctl)}")
                capture_txt.append(f"SDK port {p2} (plain HTTP server, {len(plain['rows'])} runs of the SDK): {json.dumps(sdk)}")
                problems = []
                if not (ctl["hits"]["marker"] >= 1 and ctl["hits"]["key"] >= 1 and ctl["hits"]["secret_part"] >= 1 and ctl["hits"]["authorization"] >= 1):
                    problems.append("the capture did not find the clear-text marker, the key and Authorization it should")
                if sdk["client_hello_connections"] < 1 or sdk["client_to_server_bytes"] < 1:
                    problems.append("the capture holds no ClientHello of the SDK")
                total = sum(sdk["hits"][k] for k in ("key", "secret_part", "secret_hex", "secret_b64", "secret_raw", "authorization", "marker"))
                if total:
                    problems.append(f"the SDK traffic holds {total} occurrence(s) of the secret or Authorization: {sdk['hits']}")
                seen_hellos = sum(r["conns"] for r in plain["rows"])
                if sdk["client_hello_connections"] != seen_hellos:
                    problems.append(f"the capture holds {sdk['client_hello_connections']} ClientHello connections, the plain server saw {seen_hellos}")
                capture_txt.append(("ok   " if not problems else "FAIL ") + f"capture {name}: " + ("; ".join(problems) or
                                   f"marker found {ctl['hits']['marker']}x, key {ctl['hits']['key']}x, Authorization {ctl['hits']['authorization']}x in the control; "
                                   f"0 secret and 0 Authorization in {sdk['client_to_server_bytes']} bytes the SDK sent in {sdk['client_hello_connections']} connections"))
                for line in capture_txt[-4:]:
                    say(line, log)
                if problems:
                    ok = False
            for row in result["plain"]["rows"] if result["plain"] else []:
                plain_rows.append(row)
            ok_all = ok_all and ok
            say(f"variant {name}: {'ok' if ok else 'FAILED'} (child exit {code})", log)

        columns = ["variant", "endpoint", "cert", "place", "flavour", "expect", "outcome", "conns", "handshakes", "versions", "sni",
                   "app_bytes", "authorization", "secret", "exc_leak", "seconds", "events", "after_error", "ok", "problems", "text"]
        with open(out / "cases.tsv", "w", encoding="utf-8") as fh:
            fh.write("\t".join(columns) + "\n")
            for row in rows:
                fh.write("\t".join(str(row.get(c, "")).replace("\t", " ").replace("\n", " ") for c in columns) + "\n")
        pcols = ["variant", "endpoint", "place", "outcome", "conns", "bytes_received", "secret", "authorization", "exc_leak", "seconds", "ok", "problems", "text"]
        with open(out / "plain.tsv", "w", encoding="utf-8") as fh:
            fh.write("\t".join(pcols) + "\n")
            for row in plain_rows:
                fh.write("\t".join(str(row.get(c, "")).replace("\t", " ") for c in pcols) + "\n")
        (out / "probes.txt").write_text("\n".join(probes_txt) + "\n", encoding="utf-8")
        (out / "capture.txt").write_text("\n".join(capture_txt) + "\n", encoding="utf-8")

        refused = [r for r in rows if r["expect"] == "refused"]
        accepted = [r for r in rows if r["expect"] == "accepted"]
        failing = [r for r in rows if not r["ok"]]
        say(f"rows: {len(rows)} ({len(refused)} expected refused, {len(accepted)} expected accepted); failing {len(failing)}; "
            f"plain-HTTP rows {len(plain_rows)}, failing {sum(1 for r in plain_rows if not r['ok'])}", log)
        say(f"refused rows: {sum(1 for r in refused if r['ok'])} of {len(refused)} refused with TransportError, "
            f"secret received {sum(r['secret'] for r in refused)}, Authorization received {sum(r['authorization'] for r in refused)}, "
            f"application bytes received {sum(r['app_bytes'] for r in refused)}, exception leaks {sum(r['exc_leak'] for r in refused)}", log)
        say(f"accepted rows: {sum(1 for r in accepted if r['ok'])} of {len(accepted)} succeeded", log)
        if failing:
            groups: dict[str, int] = {}
            for r in failing:
                groups[f"{r['cert']}/{r['place']}"] = groups.get(f"{r['cert']}/{r['place']}", 0) + 1
            say(f"failing rows by certificate/place: {json.dumps(groups)}", log)
        say(f"{'PASS' if ok_all and not failing else 'FAIL'}: {len(args.variants.split(','))} variants", log)
        (out / "check.log").write_text("\n".join(log) + "\n", encoding="utf-8")
        return 0 if ok_all and not failing else 1
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
