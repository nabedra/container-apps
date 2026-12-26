"""VRLT-011 live observations. Credentials and raw command replies stay in memory or private work."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import time
import uuid

from nabedra_container_apps import App, Route
from nabedra_container_apps._key import ApiKey, components

out, work, root = map(Path, sys.argv[1:4])
image = sys.argv[4]
prefix = os.environ["LIVE_PREFIX"]
subnet = os.environ["LIVE_SUBNET_PREFIX"]
common = ["api-one.test", "api-two.test"]
extra = "api-local.test"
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


def configured_dns(m):
    data = checked(mx(m, "cat", "/etc/resolv.conf", "/etc/hosts"), "resolver files")
    return hashlib.sha256(data.encode()).hexdigest()


def ports(m):
    text = checked(mx(m, "ss", "-H", "-lnt"), "listener ports")
    return sorted(set(line.split()[3] for line in text.splitlines() if line.split()[3].rsplit(":", 1)[-1] in ("80", "443", "7400")))


def get_cert(context, m, name, port=7400):
    with socket.create_connection((ip(m), port), timeout=5) as conn:
        with context.wrap_socket(conn, server_hostname=name) as tls:
            return tls.getpeercert(), hashlib.sha256(tls.getpeercert(binary_form=True)).hexdigest()


def cert(m, key, name):
    return get_cert(key.tls_context(), m, name)[0]


def mismatch(context, m, name, port=7400):
    try:
        get_cert(context, m, name, port)
    except ssl.SSLCertVerificationError as exc:
        return exc.verify_code
    return 0


def invite():
    value = reply(1, "machine", "invite", "--role", "controller", "--max-uses", "1", "--expires-in", "5m")["value"]
    secrets.append(value)
    return value


def join(m, invitation, *names):
    return cli(m, "join", "--peer", f"{ip(1)}:7400", "--advertise", f"{ip(m)}:7400", "--token-stdin", *names, stdin=invitation + "\n")


def status(m):
    return reply(m, "status")["local"]


def cluster_size():
    view = reply(1, "cluster", "status")
    return view if len(view["voter_ids"]) == 3 else None


def installer_retry(cluster_id):
    # Exercise the actual installer dispatch against the already-created local cluster.
    # Only the Secrets Manager boundary and local paths of its host are adapted for the test.
    spec = importlib.util.spec_from_file_location("installer", root / "aws-handler/stacks/node.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.RECORD = work / "installation.json"
    module.UNIT = work / "unit-present"
    module.UNIT.touch()
    contexts = work / "contexts.json"
    contexts.write_text(checked(mx(1, "cat", "/root/.config/nca/contexts.json"), "context fixture"))
    module.Path = lambda value: contexts if value == "/root/.config/nca/contexts.json" else Path(value)
    calls = []

    def local_nca(*args, **kwargs):
        calls.append(args[0])
        return reply(1, *args)

    class SecretStore:
        puts = 0
        def put_secret_value(self, **kwargs):
            assert kwargs["SecretString"] == secrets[0]
            self.puts += 1
    store = SecretStore()
    module.nca = local_nca
    module.secrets = lambda _: store
    p = dict(region="test", op="setup", ip=ip(1), name="vrlt011", api=common[0], admin="test-secret", resilient=True, cluster=cluster_id)
    request = {k: v for k, v in p.items() if k != "cluster"}
    record = {"request": request, "context": "vrlt011", "cluster": cluster_id, "machine": status(1)["machine"]}
    module.save(record)
    result = module.dispatch(p)
    observe("installer repeats recorded setup", {"same_cluster": result["cluster"] == cluster_id, "setup_calls": calls.count("setup"), "secret_writes": store.puts}, result["cluster"] == cluster_id and "setup" not in calls and store.puts == 1)
    wrong = str(uuid.uuid4())
    rejected = False
    try:
        module.dispatch(dict(p, cluster=wrong))
    except ValueError:
        rejected = True
    observe("different recorded ID rejected", {"refused": rejected, "same_cluster": status(1)["cluster_id"] == cluster_id, "setup_calls": calls.count("setup")}, rejected and status(1)["cluster_id"] == cluster_id and "setup" not in calls)


def app_tls():
    # Generate a test CA and a separately signed app certificate, independent of the admin CA.
    ca, ca_key = work / "app-ca.pem", work / "app-ca.key"
    leaf, leaf_key, csr = work / "app.pem", work / "app.key", work / "app.csr"
    ext = work / "app.ext"
    ext.write_text("subjectAltName=DNS:app-vrlt011.test\nextendedKeyUsage=serverAuth\nkeyUsage=critical,digitalSignature\n")
    checked(proc("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=VRLT011 test CA", "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", str(ca_key), "-out", str(ca)), "test CA")
    checked(proc("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=app-vrlt011.test", "-keyout", str(leaf_key), "-out", str(csr)), "app CSR")
    checked(proc("openssl", "x509", "-req", "-in", str(csr), "-CA", str(ca), "-CAkey", str(ca_key), "-CAcreateserial", "-days", "1", "-extfile", str(ext), "-out", str(leaf)), "app cert")
    leaf.write_bytes(leaf.read_bytes() + ca.read_bytes())
    for path in (leaf, leaf_key):
        checked(proc("docker", "cp", str(path), f"{machine(1)}:/root/{path.name}"), "app cert fixture")
    checked(cli(1, "cert", "add", "/root/app.pem", "/root/app.key"), "register app cert")
    app = App("web", image=image, port=8080, scale=1, routes=[Route("app-vrlt011.test", https=True)],
              command=["sh", "-c", "echo ok >/tmp/index.html; exec httpd -f -p 8080 -h /tmp"],
              reserved_cpu=0.05, reserved_memory="32Mi", max_memory="64Mi", stop_timeout="1s")
    release = {"resources": [{"kind": "app", "spec": app.to_dict()}]}
    checked(mx(1, "sh", "-c", "cat >/root/app.json", stdin=json.dumps(release)), "app release fixture")
    checked(cli(1, "deploy", "-f", "/root/app.json", "--wait", "3m", timeout=240), "deploy app")
    return ssl.create_default_context(cafile=str(ca))


def main():
    helptext = checked(mx(1, "nca", "setup", "--help"), "setup help")
    observe("help advertises new option only", {"api_name": "--api-name" in helptext, "admin_san": "--admin-san" in helptext}, "--api-name" in helptext and "--admin-san" not in helptext)
    dns_before = {m: configured_dns(m) for m in (1, 2, 3)}
    setup = reply(1, "setup", "--name", "vrlt011", "--advertise", f"{ip(1)}:7400", "--api-name", common[0], "--api-name", common[1])
    key = ApiKey.parse(setup["api_key"])
    secrets.append(setup["api_key"])
    cluster_id = setup["cluster_id"]
    observe("setup identity", {"same_cluster": status(1)["cluster_id"] == cluster_id}, status(1)["cluster_id"] == cluster_id)
    app_context = app_tls()
    app_before = wait_for(lambda: get_cert(app_context, 1, "app-vrlt011.test", 443)[1])
    ports_before = ports(1)
    invite2 = invite()
    checked(join(2, invite2, "--api-name", extra), "join with extra API name")
    checked(join(3, invite(), "--admin-san", common[0]), "join using legacy alias")
    view = wait_for(cluster_size)
    observe("three voters", {"count": len(view["voter_ids"])}, len(view["voter_ids"]) == 3)
    for m in (1, 2, 3):
        certificate = wait_for(lambda: cert(m, key, common[0]))
        sans = sorted(name for kind, name in certificate["subjectAltName"] if kind == "DNS")
        cert(m, key, common[1])
        observe(f"controller {m} API certificate", {"dns_sans": sans}, all(name in sans for name in common) and (extra in sans) == (m == 2))
    cert(2, key, extra)
    mismatch_code = mismatch(key.tls_context(), 1, extra)
    observe("mismatched TLS name refused", {"verification_code": mismatch_code}, mismatch_code == 62)
    reused = join(4, invite2)
    fourth = cli(4, "status")
    if fourth.returncode == 0:
        uninitialised = not json.loads(fourth.stdout)["local"]["initialised"]
    else:
        uninitialised = mx(4, "test", "!", "-e", "/var/lib/nca/local.db").returncode == 0
    observe("reused invitation refused", {"returncode": reused.returncode, "uninitialised": uninitialised}, reused.returncode != 0 and uninitialised)
    repeat = cli(1, "setup")
    observe("plain setup resumes cluster", {"returncode": repeat.returncode, "same_cluster": status(1)["cluster_id"] == cluster_id}, repeat.returncode == 0 and status(1)["cluster_id"] == cluster_id)
    installer_retry(cluster_id)
    state_names = json.loads(checked(mx(1, "sqlite3", "/var/lib/nca/state.db", "SELECT value FROM cluster_config WHERE key='admin_sans'"), "wire-field persistence"))
    observe("admin_sans preserved", state_names, sorted(state_names) == sorted(common))
    dns_after = {m: configured_dns(m) for m in (1, 2, 3)}
    observe("configured DNS files unchanged", {"same_by_controller": [dns_before[m] == dns_after[m] for m in (1, 2, 3)]}, dns_before == dns_after)
    ports_after = ports(1)
    observe("listener addresses and ports unchanged on first controller", {"before": ports_before, "after": ports_after}, ports_before == ports_after)
    app_after = wait_for(lambda: get_cert(app_context, 1, "app-vrlt011.test", 443)[1])
    observe("app TLS unchanged by controller names", {"same_certificate": app_before == app_after}, app_before == app_after)
    # The fourth machine is still uninitialised after the failed reuse; it can now host
    # the intentional legacy setup, separately from the unchanged original cluster.
    legacy = reply(4, "setup", "--name", "legacy-fixture", "--advertise", f"{ip(4)}:7400", "--admin-san", common[0], "--admin-san", common[1])
    secrets.append(legacy["api_key"])
    legacy_key = ApiKey.parse(legacy["api_key"])
    legacy_cert = wait_for(lambda: cert(4, legacy_key, common[0]))
    cert(4, legacy_key, common[1])
    legacy_names = json.loads(checked(mx(4, "sqlite3", "/var/lib/nca/state.db", "SELECT value FROM cluster_config WHERE key='admin_sans'"), "legacy wire-field persistence"))
    observe("legacy setup equivalent", {"dns_sans": sorted(name for kind, name in legacy_cert["subjectAltName"] if kind == "DNS"), "admin_sans": legacy_names}, sorted(legacy_names) == sorted(common))
    observe("original cluster intact", {"same_id": status(1)["cluster_id"] == cluster_id, "voters": len(reply(1, "cluster", "status")["voter_ids"])}, status(1)["cluster_id"] == cluster_id and len(reply(1, "cluster", "status")["voter_ids"]) == 3)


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
