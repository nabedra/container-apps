"""VRLT-007 live observations. Credentials and raw command replies stay in memory or private work."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import time


from nabedra_container_apps import App, Route
from nabedra_container_apps._key import ApiKey, components

out, work, root = map(Path, sys.argv[1:4])
image = sys.argv[4]
prefix = os.environ["LIVE_PREFIX"]
subnet = os.environ["LIVE_SUBNET_PREFIX"]
name = "app-vrlt007.test"

results = []
secrets = []


def observe(name, value, passed):
    row = {"check": name, "observed": value, "pass": bool(passed)}
    results.append(row)
    (out / "observations.json").write_text(json.dumps(results, indent=2) + "\n")
    print("PASS" if passed else "FAIL", name, json.dumps(value), flush=True)


def proc(*args, stdin=None, timeout=180):
    return subprocess.run(args, input=stdin, text=True, capture_output=True, timeout=timeout)


def machine(m):
    return f"{prefix}-m{m}"


def ip(m):
    return f"{subnet}.{10+m}"


def mx(m, *args, stdin=None, timeout=180):
    return proc("docker", "exec", "-i", machine(m), *args, stdin=stdin, timeout=timeout)


def checked(result, operation):
    if result.returncode:
        raise RuntimeError(f"{operation} returned {result.returncode}")
    return result.stdout


def cli(m, *args, stdin=None, timeout=180):
    return mx(m, "nca", "--context", "local", "--json", *args, stdin=stdin, timeout=timeout)


def reply(m, *args, stdin=None, timeout=180):
    return json.loads(checked(cli(m, *args, stdin=stdin, timeout=timeout), args[0]))


def wait_for(operation, timeout=120):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            answer = operation()
            if answer:
                return answer
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            pass
        time.sleep(2)
    raise RuntimeError("deadline waiting for live observation")


def ready(m, method="GET", path="/ready", host=None):
    conn = http.client.HTTPConnection(host or ip(m), 7401, timeout=3)
    try:
        conn.request(method, path)
        response = conn.getresponse()
        return response.status, len(response.read())
    except OSError:
        return -1, 0
    finally:
        conn.close()


def wait_ready(m):
    return wait_for(lambda: ready(m) if ready(m)[0] == 200 else None)


def invite():
    value = reply(1, "machine", "invite", "--role", "worker", "--max-uses", "1", "--expires-in", "5m")["value"]
    secrets.append(value)
    return value


def join(m, invitation, *flags):
    return cli(m, "join", "--peer", f"{ip(1)}:7400", "--advertise", f"{ip(m)}:7400", "--token-stdin", *flags, stdin=invitation + "\n")


def ca():
    cert, key = work / "app-ca.pem", work / "app-ca.key"
    checked(proc("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "4", "-subj", "/CN=VRLT007 test CA", "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", str(key), "-out", str(cert)), "test CA")
    return cert, key, ssl.create_default_context(cafile=str(cert))


def add_cert(ca_cert, ca_key, number):
    leaf, leaf_key, csr = work / "app.pem", work / "app.key", work / "app.csr"
    ext = work / "app.ext"
    ext.write_text(f"subjectAltName=DNS:{name}\nextendedKeyUsage=serverAuth\nkeyUsage=critical,digitalSignature\n")
    checked(proc("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={name}", "-keyout", str(leaf_key), "-out", str(csr)), "app CSR")
    checked(proc("openssl", "x509", "-req", "-in", str(csr), "-CA", str(ca_cert), "-CAkey", str(ca_key), "-set_serial", str(number), "-days", str(number), "-extfile", str(ext), "-out", str(leaf)), "app cert")
    leaf.write_bytes(leaf.read_bytes() + ca_cert.read_bytes())
    for path in (leaf, leaf_key):
        checked(proc("docker", "cp", str(path), f"{machine(1)}:/root/{path.name}"), "app cert fixture")
    checked(cli(1, "cert", "add", "/root/app.pem", "/root/app.key"), "register app cert")


def deploy():
    app = App("web", image=image, port=8080, scale=1, routes=[Route(name, https=True)],
              command=["sh", "-c", "echo ok >/tmp/index.html; exec httpd -f -p 8080 -h /tmp"],
              reserved_cpu=0.05, reserved_memory="32Mi", max_memory="64Mi", stop_timeout="1s")
    release = {"resources": [{"kind": "app", "spec": app.to_dict()}]}
    checked(mx(1, "sh", "-c", "cat >/root/app.json", stdin=json.dumps(release)), "app release fixture")
    checked(cli(1, "deploy", "-f", "/root/app.json", "--wait", "3m", timeout=240), "deploy app")


def https(m, context):
    with socket.create_connection((ip(m), 443), timeout=5) as conn:
        with context.wrap_socket(conn, server_hostname=name) as tls:
            serial = int(tls.getpeercert()["serialNumber"], 16)
            tls.sendall(f"GET / HTTP/1.1\r\nHost: {name}\r\nConnection: close\r\n\r\n".encode())
            response = http.client.HTTPResponse(tls)
            response.begin()
            return [response.status, response.read().strip() == b"ok", serial]


def await_https(m, context, number):
    return wait_for(lambda: value if (value := https(m, context)) == [200, True, number] else None)


def main():
    setup = reply(1, "setup", "--name", "vrlt007", "--advertise", f"{ip(1)}:7400")
    secrets.append(setup["api_key"])
    invitation = invite()
    bad = join(2, invitation, "--ingress", "--ingress-ready", "0.0.0.0:7401")
    observe("wildcard readiness refused", {"returncode": bad.returncode}, bad.returncode != 0)
    bad = join(2, invitation, "--ingress-ready", f"{ip(2)}:7401")
    observe("readiness without ingress refused", {"returncode": bad.returncode}, bad.returncode != 0)
    checked(join(2, invitation, "--ingress", "--ingress-ready", f"{ip(2)}:7401"), "ingress enrolment")
    checked(join(3, invite(), "--ingress", "--ingress-ready", f"{ip(3)}:7401"), "second ingress enrolment")
    checked(join(4, invite()), "non-ingress worker enrolment")
    for m in (2, 3):
        probe = wait_ready(m)
        listeners = checked(mx(m, "ss", "-H", "-lnt"), "listener inspection")
        binds = sorted(line.split()[3] for line in listeners.splitlines() if line.split()[3].endswith(":7401"))
        wrong_method = ready(m, "POST")
        wrong_path = ready(m, path="/")
        observe(f"ingress {m} probe before any app deployment", {"probe": probe, "bindings": binds, "POST": wrong_method, "root": wrong_path}, probe == (200, 0) and binds == [f"{ip(m)}:7401"] and wrong_method[0] == wrong_path[0] == 404)
    other = ready(4)
    observe("ordinary worker has no readiness listener", other, other[0] == -1)
    ca_cert, ca_key, context = ca()
    add_cert(ca_cert, ca_key, 1)
    deploy()
    for m in (1, 2, 3):
        result = await_https(m, context, 1)
        observe(f"HTTPS through ingress {m}", result, result == [200, True, 1])
    # Stop only the local daemon and keep the other ingress live. This is a local
    # interruption observation, not an ELB drain or instance replacement.
    checked(mx(2, "systemctl", "stop", "nca"), "stop ingress daemon")
    absent = ready(2)
    survivor = https(3, context)
    observe("stopped readiness and surviving HTTPS", {"stopped": absent, "survivor": survivor}, absent[0] == -1 and survivor == [200, True, 1])
    add_cert(ca_cert, ca_key, 2)
    survivor = await_https(3, context, 2)
    observe("renewed certificate on surviving ingress", survivor, survivor == [200, True, 2])
    checked(mx(2, "systemctl", "start", "nca"), "restart ingress daemon")
    probe = wait_ready(2)
    for m in (1, 2, 3):
        result = await_https(m, context, 2)
        observe(f"renewed HTTPS through ingress {m}", {"probe_after_restart": probe, "https": result}, probe == (200, 0) and result == [200, True, 2])


def scan_logs():
    needles = [part for secret in secrets for part in [secret, *components(secret)]]
    for m in range(1, 5):
        raw = mx(m, "journalctl", "--no-pager", "-u", "nca", "-u", "nca-ingress*", timeout=60)
        log = raw.stdout + raw.stderr
        leaked = any(needle in log for needle in needles)
        observe(f"retained journal {m}", {"lines": len(log.splitlines()), "credential_found": leaked}, raw.returncode == 0 and not leaked)


try:
    main()
except Exception as exc:
    import traceback
    frame = traceback.extract_tb(exc.__traceback__)[-1]
    print("FAIL check interrupted", type(exc).__name__, Path(frame.filename).name, frame.lineno, flush=True)
    if type(exc) is RuntimeError:
        print("FAIL operation", str(exc), flush=True)
    observe("all scenarios completed", False, False)
finally:
    scan_logs()
sys.exit(0 if results and all(row["pass"] for row in results) else 1)
