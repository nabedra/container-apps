"""VCTL-001. Capture only counts and predicates, never a command transcript."""
import base64
import json
import os
from pathlib import Path
import re
import select
import socketserver
import ssl
import subprocess as sp
import sys
import threading
import time
import traceback


out = Path(sys.argv[1]) / "observations.json"
prefix = os.environ["LIVE_PREFIX"]
subnet = os.environ["LIVE_SUBNET_PREFIX"]
issuer = f"{subnet}.11:7400"
prompt = b"Paste the invitation"
secrets = set()
results = []


def note(case, ok, **values):
    row = dict(case=case, passed=bool(ok), **values)
    results.append(row)
    out.write_text(json.dumps(results, indent=2) + "\n")
    print(json.dumps(row))


def private(data):
    return not any(value in data for value in secrets)


def command(m, *args):
    return ["docker", "exec", "-i", f"{prefix}-m{m}", *args]


def run(m, *args, data=b"", check=True):
    return sp.run(command(m, *args), input=data, capture_output=True, timeout=180, check=check)


def cli(m, *args):
    return json.loads(run(m, "nca", "--context", "local", "--json", *args).stdout)


def issue(m):
    args = ("--role", "worker") if m == 5 else ()
    p = run(1, "nca", "--context", "local", "machine", "invite", *args)
    token = p.stdout.strip()
    payload = json.loads(base64.urlsafe_b64decode(token[5:] + b"==="))
    bearer = payload["bearer"].encode()
    secrets.update([token, bearer, bearer[-43:]])
    single = bool(re.fullmatch(rb"ncaj_[A-Za-z0-9_-]+\n", p.stdout))
    warning = all(word in p.stderr for word in (b"warning", b"controller", b"secrets"))
    peer = issuer in payload["peers"]
    note(f"issue m{m}", single and peer and private(p.stderr) and warning == (m != 5),
         one_line=single, has_peer=peer, stderr_auto_warning=warning, stderr_private=private(p.stderr))
    if m == 5:
        # Keep a real one-use worker grant and its trust pin, omit all peer hints.
        payload["peers"] = []
        raw = json.dumps(payload, separators=(",", ":")).encode()
        token = b"ncaj_" + base64.urlsafe_b64encode(raw).rstrip(b"=")
        secrets.add(token)
    return token + b"\n"


def invitation_file(m, token):
    p = run(m, "sh", "-ec", "umask 077; cat > invitation.txt; stat -c %a invitation.txt", data=token)
    note(f"invitation.txt m{m}", p.stdout.strip() == b"600")


def untouched():
    probe = run(6, "sh", "-ec", """
        test ! -e /etc/systemd/system/nca.service
        test ! -e /etc/nca
        test ! -e /var/lib/nca
        journalctl -q --no-pager -u nca.service
    """, check=False)
    return probe.returncode == 0 and not probe.stdout.strip()


def reject(case, args, data, guidance):
    p = run(6, *args, data=data, check=False)
    log = p.stdout + p.stderr
    clean = untouched()
    safe = private(log)
    hints = all(word in p.stderr for word in guidance)
    note(case, p.returncode in (1, 2) and hints and clean and safe and prompt not in log,
         exit=p.returncode, guidance=hints, before_install=clean, private=safe, prompts=log.count(prompt))


def terminal(m, token, cancel=False):
    script = """
        stty echo
        tty > /tmp/tty
        stty -g > /tmp/before
        nca join
        status=$?
        stty -g > /tmp/after
        exit "$status"
    """
    args = command(m, "script", "-qefc", script, "/dev/null")
    with sp.Popen(args, stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.STDOUT) as proc:
        log = b""
        while b"Your input is hidden." not in log:
            if not select.select([proc.stdout], [], [], 20)[0]:
                raise TimeoutError()
            chunk = os.read(proc.stdout.fileno(), 4096)
            if not chunk:
                raise RuntimeError()
            log += chunk
        flags = run(m, "sh", "-ec", 'stty -a -F "$(cat /tmp/tty)"').stdout.replace(b";", b" ").split()
        hidden = b"-echo" in flags
        log += proc.communicate(token.strip() + (b"\x03" if cancel else b"\n"), timeout=180)[0]
    restored = run(m, "cmp", "-s", "/tmp/before", "/tmp/after", check=False).returncode == 0
    success = (proc.returncode != 0 and b"cancelled" in log and untouched()) if cancel else proc.returncode == 0
    note("cancel" if cancel else "paste and Enter", success and restored and hidden
         and log.count(prompt) == 1 and private(log), exit=proc.returncode,
         restored=restored, echo_off=hidden, prompts=log.count(prompt), private=private(log))


def scripted(m, case, data, *args):
    p = run(m, "nca", "join", *args, data=data, check=False)
    log = p.stdout + p.stderr
    note(case, p.returncode == 0 and prompt not in log and private(log),
         exit=p.returncode, prompts=log.count(prompt), private=private(log))


def untrusted(token):
    gateway = f"{subnet}.1"
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    # Ephemeral test certificate. Keep the key off disk and out of process arguments.
    with os.fdopen(os.memfd_create("fixture"), "wb") as fd:
        pem = f"/proc/self/fd/{fd.fileno()}"
        cert = sp.run(["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-x509",
                       "-subj", "/CN=fixture", "-addext", f"subjectAltName=IP:{gateway}",
                       "-keyout", pem], pass_fds=(fd.fileno(),), capture_output=True, check=True)
        fd.seek(0, os.SEEK_END)
        fd.write(cert.stdout)
        fd.flush()
        ctx.load_cert_chain(pem)

    class Peer(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.settimeout(5)
            try:
                with ctx.wrap_socket(self.request, server_side=True) as channel:
                    self.server.accepted += 1
                    self.server.received += len(channel.recv(65536))
            except ssl.SSLError:
                self.server.rejected += 1
            except OSError:
                self.server.errors += 1

    with socketserver.TCPServer((gateway, 0), Peer) as server:
        server.accepted = server.rejected = server.received = server.errors = 0
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            peer = f"{gateway}:{server.server_address[1]}"
            p = run(6, "nca", "join", "--peer", peer, data=token, check=False)
        finally:
            server.shutdown()
            thread.join()
    log = p.stdout + p.stderr
    refused = p.returncode == 1 and b"certificate from another cluster CA" in log
    note("untrusted peer", refused and private(log) and prompt not in log and server.rejected > 0
         and not (server.accepted or server.received or server.errors), exit=p.returncode,
         pin_refusal=refused, tls_rejections=server.rejected, tls_completed=server.accepted,
         application_bytes=server.received, errors=server.errors, prompts=log.count(prompt), private=private(log))


def registrations():
    deadline = time.monotonic() + 90
    ids, active = set(), 0
    while time.monotonic() < deadline:
        try:
            ids = {cli(m, "status")["local"]["machine"] for m in range(1, 6)}
            active = sum(cli(1, "machine", "get", ident)["state"] == "active" for ident in ids)
            if active == 5:
                break
        except (sp.CalledProcessError, KeyError, ValueError):
            pass
        time.sleep(2)
    note("issuer plus four distinct registrations", len(ids) == active == 5, distinct=len(ids), active=active)


def main():
    cli(1, "setup", "--name", "vctl001", "--advertise", issuer)
    help_text = run(6, "nca", "join", "--help").stdout
    note("join help", b"--token-stdin" not in help_text and b"--invite-file" in help_text)
    invites = {m: issue(m) for m in range(2, 6)}
    token = invites[2]
    malformed = b"broken-" + token
    secrets.add(malformed.strip())
    invitation_file(6, token)
    join = ("nca", "join")
    reject("empty", join, b"", [b"invitation", b"nca machine invite"])
    reject("malformed", join, malformed, [b"invalid invitation", b"nca machine invite"])
    reject("unreadable", (*join, "--invite-file", "/missing/invitation.txt"), token,
           [b"--invite-file", b"cannot read"])
    reject("secret argument", ("sh", "-ec", 'read -r value; exec nca join "$value"'), token,
           [b"--invite-file", b"Never put it on the command line"])
    reject("file with old flag", (*join, "--invite-file", "invitation.txt", "--token-stdin"),
           token, [b"--invite-file", b"alone"])
    terminal(6, token, cancel=True)
    untrusted(token)
    terminal(2, token)
    scripted(3, "pipe", invites[3])
    invitation_file(4, invites[4])
    scripted(4, "file over conflicting stdin", malformed, "--invite-file", "invitation.txt")
    scripted(5, "addressless legacy", invites[5], "--peer", issuer, "--token-stdin")
    registrations()
    for m in range(1, 7):
        run(m, "journalctl", "--sync")
        journal = run(m, "journalctl", "-q", "--no-pager", "-o", "cat").stdout
        note(f"journal m{m}", bool(journal) and private(journal), bytes=len(journal), private=private(journal))


try:
    main()
except Exception as exc:
    # Exceptions and captured subprocess streams can contain credentials.
    frame = traceback.extract_tb(exc.__traceback__)[-1]
    note("interrupted", False, reason=type(exc).__name__, file=Path(frame.filename).name, line=frame.lineno,
         caller=traceback.extract_tb(exc.__traceback__)[1].lineno, exit=getattr(exc, "returncode", None))
sys.exit(0 if results and all(row["passed"] for row in results) else 1)
